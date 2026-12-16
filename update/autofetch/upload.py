#!/usr/bin/env python3
"""
腾讯文档上传 + 整理一体脚本
用法：
    python upload.py                  # 全流程：合并本地 CSV → 上传 → 整理在线表格
    python upload.py --time-range today  # 仅合并今天的 CSV
    python upload.py --check-only     # 仅本地处理（不实际上传）
    python upload.py --upload-only    # 仅上传已有的 combined 文件 → 然后整理
    python upload.py --order-only     # 仅整理在线表格（不处理本地文件）
    python upload.py --dry-run        # 试运行（所有写操作均为预览）
    python upload.py --order-only --file-id <ID> --sheet-id <ID>  # 手动指定表格
"""

import argparse
import copy
import csv
import hashlib
import json
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from importlib import import_module
from pathlib import Path
from typing import Any, List

import json5
import requests
from env import load_dotenv

parse_time_range = import_module("time-range").parse_time_range

# ==================== 1. 加载 .env ====================


load_dotenv()

ACCESS_TOKEN = os.getenv("TENCENT_DOCS_ACCESS_TOKEN")
CLIENT_ID = os.getenv("TENCENT_DOCS_CLIENT_ID")
OPEN_ID = os.getenv("TENCENT_DOCS_OPEN_ID")


# ==================== 2. 配置加载 ====================
def load_upload_config() -> dict:
    config_file = Path("config/upload.jsonc")
    if not config_file.exists():
        print(f"[提示] 配置文件 {config_file} 不存在，将尝试 fallback")
        return {}
    with open(config_file, "r", encoding="utf-8") as f:
        raw = f.read()
    cfg: Any = json5.loads(raw)
    if not isinstance(cfg, dict):
        raise TypeError(f"配置文件顶层应为对象/字典，实际为 {type(cfg).__name__}")
    return cfg


def load_fetcher_config() -> dict:
    config_file = Path("config/fetcher.jsonc")
    if not config_file.exists():
        return {}
    with open(config_file, "r", encoding="utf-8") as f:
        raw = f.read()
    cfg: Any = json5.loads(raw)
    if not isinstance(cfg, dict):
        raise TypeError(
            f"fetcher 配置文件顶层应为对象/字典，实际为 {type(cfg).__name__}"
        )
    return cfg


def get_time_range(cfg_upload: dict) -> str:
    tr = cfg_upload.get("time_range")
    if tr is not None:
        return tr
    fetcher_cfg = load_fetcher_config()
    return fetcher_cfg.get("time_range", "today")


# ==================== 3. 参数解析 ====================
def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="整理并上传 autofetch CSV")
    parser.add_argument(
        "--check-only", "--local-only", dest="check_only", action="store_true"
    )
    parser.add_argument("--upload-only", action="store_true")
    parser.add_argument("--order-only", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--file-id")
    parser.add_argument("--sheet-id")
    parser.add_argument(
        "--time-range",
        type=parse_time_range,
        help="覆盖配置中的时间范围：today、yesterday、all、YYYYMMDD 或最近 N 个自然日",
    )
    return parser.parse_args(argv)


# ==================== 4. 时间范围处理 ====================
def get_target_dates(time_range_str: str):
    if time_range_str in (None, "today"):
        return [datetime.now().strftime("%Y%m%d")]
    if time_range_str == "yesterday":
        return [(datetime.now() - timedelta(days=1)).strftime("%Y%m%d")]
    if time_range_str == "all":
        return []
    if str(time_range_str).isdigit():
        days = int(time_range_str)
        return [
            (datetime.now() - timedelta(days=i)).strftime("%Y%m%d") for i in range(days)
        ]
    if re.match(r"^\d{8}$", str(time_range_str)):
        return [time_range_str]
    print(f"[警告] 无法识别的 time_range '{time_range_str}'，回退到今天")
    return [datetime.now().strftime("%Y%m%d")]


# ==================== 5. CSV 读取 ====================
def is_all_empty(row):
    return all(cell.strip() == "" for cell in row)


def dedup_cell(cell: str) -> str:
    parts = cell.strip().split()
    seen = set()
    unique = []
    for p in parts:
        if p not in seen:
            seen.add(p)
            unique.append(p)
    return " ".join(unique)


def read_csv(path):
    rows = []
    with open(path, "r", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        for row in reader:
            if not row or is_all_empty(row):
                continue
            cleaned = []
            for i, cell in enumerate(row):
                cell = cell.strip()
                if i in (1, 3) and cell:
                    cell = dedup_cell(cell)
                cleaned.append(cell)
            rows.append(cleaned)
    return rows


def trim_empty_first_column(rows):
    if not rows:
        return rows
    if all(len(r) > 0 and r[0].strip() == "" for r in rows):
        print("  [清洗] 检测到空第一列，已自动移除")
        return [r[1:] for r in rows]
    return rows


def deduplicate(rows):
    seen = set()
    unique = []
    for r in rows:
        key = tuple(r)
        if key not in seen:
            seen.add(key)
            unique.append(r)
    return unique


# ==================== 6. 分组、整理与冲突检查 ====================
CHINESE_DIGITS = {char: number for number, char in enumerate("零一二三四五六七八九")}
CHINESE_DIGITS.update({"〇": 0, "两": 2, "兩": 2})
NUMBER_PARTS = re.compile(r"(\d+|[零〇一二两兩三四五六七八九十百千万萬亿億廿卅卌]+)")


def number_value(text: str) -> int:
    """解析阿拉伯数字、中文逐位数字及带十百千万亿单位的数字。"""
    if text.isdecimal():
        return int(text)
    text = text.replace("萬", "万").replace("億", "亿")
    text = text.replace("廿", "二十").replace("卅", "三十").replace("卌", "四十")
    for unit, scale in (("亿", 100000000), ("万", 10000)):
        if unit in text:
            left, _, right = text.rpartition(unit)
            return (number_value(left) if left else 1) * scale + (
                number_value(right) if right else 0
            )
    if not any(char in "十百千" for char in text):
        return int("".join(str(CHINESE_DIGITS[char]) for char in text))
    total = digit = 0
    for char in text:
        if char in CHINESE_DIGITS:
            digit = CHINESE_DIGITS[char]
        else:
            total += (digit or 1) * {"十": 10, "百": 100, "千": 1000}[char]
            digit = 0
    return total + digit


def natural_sort_key(value: str) -> tuple:
    """忽略大小写，中英文数字均按数值比较，其余字符按 Unicode 排序。"""
    return tuple(
        number_value(part) if index % 2 else part
        for index, part in enumerate(NUMBER_PARTS.split(value.strip().casefold()))
    )


def process_rows(rows: List[List[str]]) -> List[List[str]]:
    groups = defaultdict(list)
    for r in rows:
        author = r[0].strip() if r and r[0] else ""
        groups[author].append(r)

    COLLISION_COL = 6

    yt_to_rows = defaultdict(list)
    bili_to_rows = defaultdict(list)
    for r in rows:
        yt_link = r[1].strip() if len(r) > 1 else ""
        bili_link = r[3].strip() if len(r) > 3 else ""
        if yt_link:
            yt_to_rows[yt_link].append(r)
        if bili_link:
            bili_to_rows[bili_link].append(r)

    for yt, rlist in yt_to_rows.items():
        if len(rlist) < 2:
            continue
        bili_set = set(r[3].strip() if len(r) > 3 else "" for r in rlist)
        if len(bili_set) > 1:
            for r in rlist:
                while len(r) <= COLLISION_COL:
                    r.append("")
                note = "同原视频不同B站"
                existing = r[COLLISION_COL]
                r[COLLISION_COL] = existing + "；" + note if existing else note

    for bili, rlist in bili_to_rows.items():
        if len(rlist) < 2:
            continue
        yt_set = set(r[1].strip() if len(r) > 1 else "" for r in rlist)
        if len(yt_set) > 1:
            for r in rlist:
                while len(r) <= COLLISION_COL:
                    r.append("")
                note = "不同原视频相同B站"
                existing = r[COLLISION_COL]
                r[COLLISION_COL] = existing + "；" + note if existing else note

    combined = []
    for author in sorted(groups, key=natural_sort_key):
        groups[author].sort(
            key=lambda row: natural_sort_key(row[2] if len(row) > 2 else "")
        )
        if not author:
            combined.extend(groups[author])
            continue
        if combined:
            combined.append([])
        combined.extend(groups[author])
    return combined


# ==================== 7. 在线表格工具函数（共用） ====================
def _cell_value_to_text(cv) -> str:
    if not cv:
        return ""
    if "text" in cv:
        return cv["text"]
    if "link" in cv:
        return cv["link"].get("text") or cv["link"].get("url", "")
    if "number" in cv:
        return str(cv["number"])
    if "formula" in cv:
        return str(cv["formula"])
    if "location" in cv:
        return cv["location"].get("name", "")
    return ""


def _is_empty_api_row(row) -> bool:
    return all(_cell_value_to_text(cv).strip() == "" for cv in row)


def get_sheet_info(file_id: str, sheet_id: str):
    """读取失败必须抛错，不能将未知状态当作空表。"""
    if not all([ACCESS_TOKEN, CLIENT_ID, OPEN_ID]):
        raise RuntimeError("缺少腾讯文档认证信息")
    headers = {"Access-Token": ACCESS_TOKEN, "Client-Id": CLIENT_ID, "Open-Id": OPEN_ID}
    response = requests.get(
        f"https://docs.qq.com/openapi/spreadsheet/v3/files/{file_id}",
        headers=headers,
        timeout=15,
    )
    response.raise_for_status()
    data = response.json()
    if data.get("code", 0) != 0:
        detail = api_error_detail(data)
        raise RuntimeError(
            f"工作表元数据接口返回错误（{detail}）"
            if detail
            else "工作表元数据接口返回错误"
        )
    matches = [
        p for p in data.get("properties", []) if str(p.get("sheetId")) == str(sheet_id)
    ]
    if len(matches) != 1:
        raise RuntimeError("未找到唯一的目标工作表")
    prop = matches[0]
    row_count, row_total = int(prop["rowCount"]), int(prop["rowTotal"])
    if row_count < 0 or row_total < row_count:
        raise RuntimeError("工作表行数无效")
    print(f"工作表当前行数: {row_count} (总上限: {row_total})")
    return row_count, row_total


def _fetch_all_api_rows(file_id: str, sheet_id: str, total_rows: int) -> list:
    """读取完整快照；任一分页失败或缺行时禁止后续写入。"""
    headers = {"Access-Token": ACCESS_TOKEN, "Client-Id": CLIENT_ID, "Open-Id": OPEN_ID}
    all_rows = []
    for start in range(0, total_rows, 500):
        end = min(start + 500, total_rows)
        response = requests.get(
            f"https://docs.qq.com/openapi/spreadsheet/v3/files/{file_id}/{sheet_id}/A{start+1}:Z{end}",
            headers=headers,
            timeout=20,
        )
        response.raise_for_status()
        data = response.json()
        if data.get("code", 0) != 0:
            detail = api_error_detail(data)
            raise RuntimeError(
                f"工作表分页接口返回错误（{detail}）"
                if detail
                else "工作表分页接口返回错误"
            )
        chunk = data.get("gridData", {}).get("rows")
        if not isinstance(chunk, list) or len(chunk) != end - start:
            raise RuntimeError("工作表分页不完整，取消写入")
        for row in chunk:
            values = row.get("values")
            if not isinstance(values, list):
                raise RuntimeError("工作表行数据无效，取消写入")
            all_rows.append([cell.get("cellValue") for cell in values])
    return all_rows


def find_last_content_row(file_id: str, sheet_id: str, row_count: int) -> int:
    if row_count == 0:
        return -1
    print("→ 正在扫描表格，定位最后有内容行（跳过空白行）...")
    rows = _fetch_all_api_rows(file_id, sheet_id, row_count)
    for i in range(len(rows) - 1, -1, -1):
        if not _is_empty_api_row(rows[i]):
            print(f"  最后有内容行: 第 {i + 1} 行（0-based: {i}）")
            return i
    print("  表格全空")
    return -1


# ==================== 8. 上传功能 ====================
def upload_to_tdocs(
    processed_rows: List[List[str]], config: dict, dry_run=False, start_row=None
):
    file_id = config.get("file_id")
    sheet_id = config.get("sheet_id")
    if not file_id or not sheet_id:
        print("[错误] 配置缺少 file_id 或 sheet_id")
        return False

    if dry_run:
        start_row = 0
        print(f"\n[DRY RUN] 起始行: 第 1 行（0-based: 0）")
    elif start_row is None:
        try:
            row_count, _ = get_sheet_info(file_id, sheet_id)
            if row_count > 0:
                last_content = find_last_content_row(file_id, sheet_id, row_count)
                if last_content >= 0:
                    start_row = last_content + 2
                    print(f"→ 最后有内容行: 第 {last_content + 1} 行")
                    print(
                        f"→ 将从第 {start_row + 1} 行开始追加（第 {last_content + 2} 行为空行）"
                    )
                else:
                    start_row = 0
                    print("→ 表格全空，将从第 1 行开始写入")
            else:
                start_row = 0
                print("→ 表格为空，将从第 1 行开始写入")
        except Exception as error:
            print(
                f"[错误] 无法安全确定追加位置：{format_request_error(error)}，取消上传"
            )
            return False

    if not dry_run:
        if not all([ACCESS_TOKEN, CLIENT_ID, OPEN_ID]):
            print("[错误] 缺少认证信息")
            return False
        headers = {
            "Access-Token": ACCESS_TOKEN,
            "Client-Id": CLIENT_ID,
            "Open-Id": OPEN_ID,
            "Content-Type": "application/json",
        }
    else:
        headers = None

    grid_rows = []
    for row in processed_rows:
        if not row:
            grid_rows.append({"values": []})
        else:
            vals = []
            for i, cell in enumerate(row):
                cell = cell.strip()
                if cell.startswith(("http://", "https://")):
                    vals.append(
                        {
                            "cellValue": {
                                "link": {"url": cell, "text": cell, "overwrite": True}
                            }
                        }
                    )
                elif i == 4 and cell:
                    try:
                        num = float(cell)
                        vals.append({"cellValue": {"number": num}})
                    except ValueError:
                        vals.append({"cellValue": {"text": cell}})
                else:
                    vals.append({"cellValue": {"text": cell}})
            grid_rows.append({"values": vals})

    payload = {
        "requests": [
            {
                "updateRangeRequest": {
                    "sheetId": sheet_id,
                    "gridData": {
                        "startRow": start_row,
                        "startColumn": 0,
                        "rows": grid_rows,
                    },
                }
            }
        ]
    }

    if dry_run:
        print(f"  总行数: {len(grid_rows)}")
        print(
            f"  payload 前 300 字符: {json.dumps(payload, ensure_ascii=False)[:300]}..."
        )
        return True

    url = f"https://docs.qq.com/openapi/spreadsheet/v3/files/{file_id}/batchUpdate"
    print("→ 正在上传...")
    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=30)
        print(f"  响应: HTTP {resp.status_code}")
        if resp.status_code == 200:
            body = resp.json()
            if "responses" in body:
                has_error = False
                for r in body["responses"]:
                    if "error" in r:
                        err = r["error"]
                        print(
                            f"  子请求错误: code={err.get('code')}, msg={err.get('message')}"
                        )
                        has_error = True
                if has_error:
                    print(f"  完整响应: {json.dumps(body, ensure_ascii=False)}")
                    return False
                updated = (
                    body["responses"][0]
                    .get("updateRangeResponse", {})
                    .get("updatedCells", 0)
                )
                new_total = start_row + len(grid_rows)
                print(
                    f"✓ 成功上传 {len(grid_rows)} 行，更新了 {updated} 个单元格（新总行数: {new_total}）"
                )
                return True
            elif "code" in body and body.get("code") != 0:
                print(f"  业务错误: {api_error_detail(body)}")
                return False
            else:
                print(f"  未知响应格式: {json.dumps(body, ensure_ascii=False)}")
                return False
        else:
            print(f"  响应体: {resp.text[:300]}")
            return False
    except Exception as e:
        print(f"  请求异常: {e}")
        return False


# ==================== 9. 整理功能（原 order.py） ====================
# 以下函数全部基于原 order.py 逻辑，但复用公用工具函数
def clean_cell_urls(cv):
    """清理单元格内重复 URL，返回新 cellValue（不修改原对象）。"""
    if not cv:
        return cv
    if "link" in cv:
        link = cv["link"]
        text = link.get("text", "")
        if text and re.search(r"https?://", text):
            cleaned = _normalize_url_text(text)
            if cleaned != text:
                new_cv = copy.deepcopy(cv)
                new_cv["link"]["text"] = cleaned
                return new_cv
        return cv
    if "text" in cv:
        text = cv.get("text", "")
        if text and re.search(r"https?://", text):
            cleaned = _normalize_url_text(text)
            if cleaned != text:
                new_cv = copy.deepcopy(cv)
                new_cv["text"] = cleaned
                return new_cv
        return cv
    return cv


def _normalize_url_text(text: str) -> str:
    """拆分 URL 词条，去重后排序合并。"""
    if not text:
        return text.strip()
    tokens = text.split()
    urls = []
    non_urls = []
    for t in tokens:
        if re.match(r"https?://", t):
            urls.append(t)
        else:
            non_urls.append(t)
    unique_urls = sorted(set(urls))
    seen_non = list(dict.fromkeys(non_urls))
    return " ".join(unique_urls + seen_non)


def clean_row_cells(row):
    return [clean_cell_urls(cv) for cv in row]


def row_to_text_tuple(row) -> tuple:
    return tuple(_cell_value_to_text(cv).strip() for cv in row)


def deduplicate_in_groups(groups: dict, order: list) -> dict:
    deduped = {}
    total_removed = 0
    for author in order:
        rows = groups[author]
        seen = set()
        unique_rows = []
        for r in rows:
            key = row_to_text_tuple(r)
            if key in seen:
                total_removed += 1
                continue
            seen.add(key)
            unique_rows.append(r)
        deduped[author] = unique_rows
    if total_removed > 0:
        print(f"  ✓ 共去除 {total_removed} 行重复")
    else:
        print("  ✓ 未发现重复行")
    return deduped


def reorganize_rows(rows):
    """
    丢弃空行 → 按原作者分组 → 组内去重 → 作者/标题自然排序 → 组间插空行
    返回 (sorted_rows, max_columns)
    """
    groups = defaultdict(list)
    order_of_authors = []
    max_cols = 0
    for r in rows:
        if _is_empty_api_row(r):
            continue
        author = _cell_value_to_text(r[0]).strip() if r else "(空)"
        if author not in groups:
            order_of_authors.append(author)
        groups[author].append(r)
        max_cols = max(max_cols, len(r))

    print(
        f"  共 {len(order_of_authors)} 位作者，"
        f"原始数据行 {sum(len(groups[a]) for a in order_of_authors)} 行"
    )

    order_of_authors.sort(key=natural_sort_key)
    groups = deduplicate_in_groups(groups, order_of_authors)

    result = []
    for author in order_of_authors:
        grp = sorted(
            groups[author],
            key=lambda row: natural_sort_key(
                _cell_value_to_text(row[2]) if len(row) > 2 else ""
            ),
        )
        if not grp:
            continue
        if result:
            result.append(None)  # 占位符 → 分隔空行
        result.extend(grp)

    return result, max_cols


ORDER_STATE_DIR = Path("state/upload-order")


def order_plan_path(file_id, sheet_id):
    identity = json.dumps([file_id, sheet_id]).encode()
    return ORDER_STATE_DIR / (hashlib.sha256(identity).hexdigest() + ".json")


def comparison_cell(row, column):
    value = row[column] if row and column < len(row) else None
    if not value:
        return None
    value = {
        key: item
        for key, item in value.items()
        if not (key in ("text", "formula") and item == "")
    }
    if isinstance(value.get("link"), dict):
        value["link"] = {
            key: item for key, item in value["link"].items() if key != "overwrite"
        }
    return value or None


def replacement_cell(value):
    value = copy.deepcopy(value) or {"text": ""}
    if isinstance(value.get("link"), dict):
        value["link"]["overwrite"] = True
    return value


def resume_order_plan(path, current_rows):
    """保留原始排序目标，避免部分写入后重新分组时丢失被覆盖的记录。"""
    plan = json.loads(path.read_text())
    before, after = plan["before"], plan["after"]
    for index in range(max(len(before), len(after), len(current_rows))):
        old = before[index] if index < len(before) else None
        target = after[index] if index < len(after) else None
        current = current_rows[index] if index < len(current_rows) else None
        for column in range(max(len(old or []), len(target or []), len(current or []))):
            value = comparison_cell(current, column)
            if value != comparison_cell(old, column) and value != comparison_cell(
                target, column
            ):
                raise RuntimeError("未完成整理期间检测到其他修改，请先核对本地整理快照")
    return plan


def build_order_batch_requests(sheet_id, sorted_rows, original_rows):
    """仅写值有变化的连续单元格，并合并相邻行相同列范围。"""
    requests_out = []
    active = {}

    for index in range(max(len(sorted_rows), len(original_rows))):
        before = original_rows[index] if index < len(original_rows) else None
        after = sorted_rows[index] if index < len(sorted_rows) else None
        width = max(len(before or []), len(after or []))
        changed = [
            column
            for column in range(width)
            if comparison_cell(before, column) != comparison_cell(after, column)
        ]
        spans = []
        for column in changed:
            if spans and column == spans[-1][1]:
                spans[-1] = (spans[-1][0], column + 1)
            else:
                spans.append((column, column + 1))
        next_active = {}
        for left, right in spans:
            values = [
                {"cellValue": replacement_cell(comparison_cell(after, column))}
                for column in range(left, right)
            ]
            if (left, right) in active:
                grid = active[(left, right)]
            else:
                grid = {"startRow": index, "startColumn": left, "rows": []}
                requests_out.append(
                    {"updateRangeRequest": {"sheetId": sheet_id, "gridData": grid}}
                )
            grid["rows"].append({"values": values})
            next_active[(left, right)] = grid
        active = next_active
    return requests_out


def safe_api_message(value):
    """仅展示错误摘要，避免接口回显认证信息或整段响应。"""
    if not isinstance(value, (str, int, float)):
        return "(无错误说明)"
    message = str(value)
    for secret in (ACCESS_TOKEN, CLIENT_ID, OPEN_ID):
        if secret:
            message = message.replace(secret, "[REDACTED]")
    message = re.sub(
        r"(?i)(bearer\s+|(?:access[_-]?token|authorization|cookie|password)\s*[:=]\s*)[^\s,;]+",
        r"\1[REDACTED]",
        message,
    )
    return " ".join(message.split())[:300]


def api_error_detail(body) -> str:
    """格式化接口业务错误摘要并脱敏凭据。"""
    if not isinstance(body, dict):
        return ""
    code = body.get("code")
    msg = body.get("message", body.get("msg"))
    if code is None and msg is None:
        return ""
    return f"code={safe_api_message(code)}, message={safe_api_message(msg)}"


def format_request_error(error) -> str:
    """格式化请求与业务异常摘要并脱敏凭据。"""
    if isinstance(error, requests.HTTPError):
        response = error.response
        detail = f"HTTP {response.status_code}" if response is not None else "HTTP 错误"
        if response is not None:
            try:
                api_detail = api_error_detail(response.json())
                if api_detail:
                    detail += f", {api_detail}"
            except ValueError:
                pass
        return detail
    if isinstance(error, requests.RequestException):
        return type(error).__name__
    return safe_api_message(str(error))


def validate_order_response(body, requests_sent, offset=0):
    """逐项检查写入结果，保留错误码和对应位置，不输出原始响应。"""
    if not isinstance(body, dict):
        raise RuntimeError("接口响应应为对象")
    if body.get("code", 0) != 0:
        raise RuntimeError(
            f"接口业务错误 code={safe_api_message(body.get('code'))}, "
            f"message={safe_api_message(body.get('message', body.get('msg')))}"
        )
    results = body.get("responses")
    if not isinstance(results, list):
        raise RuntimeError("接口响应缺少 responses 列表")
    errors = []
    for index, result in enumerate(results[: len(requests_sent)]):
        grid = requests_sent[index]["updateRangeRequest"]["gridData"]
        location = (
            f"子请求 {offset + index + 1} "
            f"(起始行 {grid['startRow'] + 1}, 列 {grid['startColumn'] + 1})"
        )
        if not isinstance(result, dict):
            errors.append(f"{location}: 返回项应为对象")
        elif "error" in result:
            error = result["error"]
            error = error if isinstance(error, dict) else {}
            errors.append(
                f"{location}: code={safe_api_message(error.get('code'))}, "
                f"message={safe_api_message(error.get('message', error.get('msg')))}"
            )
        elif not isinstance(result.get("updateRangeResponse"), dict):
            errors.append(f"{location}: 缺少 updateRangeResponse 对象")
    if len(results) != len(requests_sent):
        errors.append(
            f"返回结果数量不符：预期 {len(requests_sent)}，实际 {len(results)}"
        )
    if errors:
        raise RuntimeError("；".join(errors))
    return results


def order_sheet(file_id, sheet_id, dry_run=False):
    """
    整理在线表格：完整下载 → 清理 URL → 去重/排序/分隔 → 差异写入
    """
    if not all([ACCESS_TOKEN, CLIENT_ID, OPEN_ID]):
        print("[错误] 缺少认证信息，无法整理")
        return False

    try:
        row_count, row_total = get_sheet_info(file_id, sheet_id)
        print("→ 正在下载完整数据 ...")
        original_rows = _fetch_all_api_rows(file_id, sheet_id, row_count)
        if len(original_rows) != row_count:
            raise RuntimeError("工作表数据不完整")
    except Exception as error:
        print(f"[错误] 读取失败：{format_request_error(error)}，取消整理，未写入")
        return False
    plan_path = order_plan_path(file_id, sheet_id)
    try:
        if plan_path.exists():
            plan = resume_order_plan(plan_path, original_rows)
            sorted_rows = plan["after"]
            print("→ 继续未完成的整理计划")
        else:
            rows = [clean_row_cells(row) for row in original_rows]
            sorted_rows, _ = reorganize_rows(rows)
            plan = {"before": original_rows, "after": sorted_rows}
    except Exception as error:
        print(f"[错误] 无法安全恢复整理（{type(error).__name__}），请核对 {plan_path}")
        return False

    data_rows = sum(1 for r in sorted_rows if r is not None)
    sep_rows = sum(1 for r in sorted_rows if r is None)
    print(
        f"  整理后: {len(sorted_rows)} 行"
        f"（数据 {data_rows} 行 + 分隔空行 {sep_rows} 行）"
    )

    # 5. 比较原始快照，不重写未变化的单元格或空白区域。
    batch_reqs = build_order_batch_requests(sheet_id, sorted_rows, original_rows)
    if not batch_reqs:
        print("✓ 数据已整理，无需写入")
        if not dry_run and plan_path.exists():
            plan_path.unlink()
        return True
    changed_cells = sum(
        len(row["values"])
        for request in batch_reqs
        for row in request["updateRangeRequest"]["gridData"]["rows"]
    )
    print(f"→ 仅更新 {changed_cells} 个变化单元格（{len(batch_reqs)} 个范围）")

    if dry_run:
        print(f"\n[DRY RUN] 整理后 {len(sorted_rows)} 行（原 {row_count} 行）")
        print("  预览：")
        for i, r in enumerate(sorted_rows):
            if r is None:
                print(f"    {i+1}: (空行)")
            else:
                author = _cell_value_to_text(r[0])[:20]
                urls_raw = _cell_value_to_text(r[1]) if len(r) > 1 else ""
                urls_disp = urls_raw[:60] + ("..." if len(urls_raw) > 60 else "")
                print(f"    {i+1}: {author} | {urls_disp}")
            if i >= 9 and len(sorted_rows) > 10:
                print(f"    ... 共 {len(sorted_rows)} 行")
                break
        return True

    headers = {
        "Access-Token": ACCESS_TOKEN,
        "Client-Id": CLIENT_ID,
        "Open-Id": OPEN_ID,
        "Content-Type": "application/json",
    }
    url = f"https://docs.qq.com/openapi/spreadsheet/v3/files/{file_id}/batchUpdate"
    try:
        if not plan_path.exists():
            plan_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = plan_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(plan, ensure_ascii=False))
            temporary.chmod(0o600)
            os.replace(temporary, plan_path)
        updated = 0
        # 腾讯文档可能拒绝同一批次的多个 updateRangeRequest（BatchSize）。
        # 每次提交一个范围；快照保证中途失败后可继续完成剩余差异。
        for start in range(len(batch_reqs)):
            chunk = batch_reqs[start : start + 1]
            response = requests.post(
                url, json={"requests": chunk}, headers=headers, timeout=120
            )
            response.raise_for_status()
            body = response.json()
            results = validate_order_response(body, chunk, start)
            updated += sum(
                result["updateRangeResponse"].get("updatedCells", 0)
                for result in results
            )
        row_count, _ = get_sheet_info(file_id, sheet_id)
        actual_rows = _fetch_all_api_rows(file_id, sheet_id, row_count)
        if build_order_batch_requests(sheet_id, sorted_rows, actual_rows):
            raise RuntimeError(
                "写入后回读与目标不符，保留快照；请核对链接、标题及其他单元格"
            )
        plan_path.unlink()
        print(f"✓ 整理完成，更新了 {updated} 个单元格")
        return True
    except Exception as error:
        detail = format_request_error(error)
        print(f"[错误] 整理写入失败：{detail}")
        print(f"  已停止后续请求；恢复快照保留在 {plan_path}，核对后可继续重试")
        return False


# ==================== 10. 主流程 ====================
def main(argv=None):
    args = parse_args(argv)
    check_only = args.check_only
    upload_only = args.upload_only
    order_only = args.order_only
    dry_run = args.dry_run
    file_id_override = args.file_id
    sheet_id_override = args.sheet_id

    # 如果指定了 file_id/sheet_id 且运行 order_only，则用指定的覆盖配置
    if order_only:
        if file_id_override and sheet_id_override:
            file_id = file_id_override
            sheet_id = sheet_id_override
        else:
            cfg = load_upload_config()
            file_id = cfg.get("file_id")
            sheet_id = cfg.get("sheet_id")
        if not file_id or not sheet_id:
            print("[错误] 缺少 file_id 或 sheet_id")
            sys.exit(1)

        print("→ 模式：仅整理在线表格")
        success = order_sheet(file_id, sheet_id, dry_run)
        if success and not dry_run:
            print("\n✅ 整理完成")
        elif dry_run:
            print("\n[试运行结束，未实际修改表格]")
        else:
            print("\n❌ 整理失败")
            sys.exit(1)
        return

    # 以下是原 upload 模式的流程（含 check-only / upload-only）
    if upload_only:
        print("→ 模式：仅上传已有的 combined CSV")
        upload_cfg = load_upload_config()
        csv_dir = upload_cfg.get("csv_dir", "output")
        today_str = datetime.now().strftime("%Y%m%d")
        combined_path = Path(csv_dir) / f"combined-{today_str}.csv"
        if not combined_path.exists():
            print(f"[错误] 未找到 {combined_path}，请先运行本地处理")
            sys.exit(1)
        rows = read_csv(combined_path)
        rows = trim_empty_first_column(rows)
        print(f"→ 读取到 {len(rows)} 行（含空行）")
        ok = upload_to_tdocs(rows, upload_cfg, dry_run=dry_run)
        if ok and not dry_run:
            print("\n[上传成功]")
            # 上传后自动整理
            print("\n→ 正在自动整理表格 ...")
            fid = upload_cfg.get("file_id")
            sid = upload_cfg.get("sheet_id")
            if fid and sid:
                if not order_sheet(fid, sid, dry_run=False):
                    print("\n❌ 整理失败")
                    sys.exit(1)
            else:
                print("[警告] 缺少 file_id/sheet_id，无法自动整理")
        elif dry_run:
            print("\n[试运行结束]")
        else:
            print("\n[上传失败]")
            sys.exit(1)
        return

    print("→ 模式：本地整理" + (" (仅本地)" if check_only else " + 上传"))
    upload_cfg = load_upload_config()
    time_range_str = (
        args.time_range if args.time_range is not None else get_time_range(upload_cfg)
    )
    csv_dir_name = upload_cfg.get("csv_dir", "output")
    csv_dir_path = Path(csv_dir_name)

    if not csv_dir_path.exists():
        print(f"[错误] CSV 目录不存在: {csv_dir_path}")
        sys.exit(1)

    target_dates = get_target_dates(time_range_str)
    print(
        f"→ 时间范围: {time_range_str} → {target_dates if target_dates else '全部文件'}"
    )

    all_csv = [
        f for f in csv_dir_path.glob("*.csv") if not f.name.startswith("combined-")
    ]
    if not all_csv:
        print(f"[错误] 目录 {csv_dir_path} 下没有 CSV 文件")
        sys.exit(1)

    selected_files = []
    if target_dates:
        for f in all_csv:
            if any(d in f.name for d in target_dates):
                selected_files.append(f)
        if not selected_files:
            print(f"[错误] 未找到包含日期 {target_dates} 的 CSV 文件")
            sys.exit(1)
    else:
        selected_files = all_csv

    print(f"→ 匹配到 {len(selected_files)} 个文件:")
    for f in selected_files:
        print(f"  {f.name}")

    all_rows = []
    for f in selected_files:
        raw = read_csv(f)
        clean = trim_empty_first_column(raw)
        print(f"  {f.name}: {len(raw)} 行 → 清洗后 {len(clean)} 行")
        all_rows.extend(clean)

    if not all_rows:
        print("[提示] 没有有效数据，退出")
        return
    print(f"→ 共读取清洗后数据 {len(all_rows)} 行")

    unique_rows = deduplicate(all_rows)
    print(f"→ 去除了 {len(all_rows) - len(unique_rows)} 个完全相同的行")

    processed = process_rows(unique_rows)
    print(f"→ 整理后得到 {len(processed)} 行（含分隔空行）")

    today_str = datetime.now().strftime("%Y%m%d")
    out_dir = csv_dir_path
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"combined-{today_str}.csv"
    with open(out_file, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        for row in processed:
            writer.writerow(row if row else [])
    print(f"→ 整理后的 CSV 已保存: {out_file}")

    if check_only:
        print("\n[仅本地处理，不上传]")
        return

    print("\n→ 开始上传...")
    ok = upload_to_tdocs(processed, upload_cfg, dry_run=dry_run)
    if ok and not dry_run:
        print("\n[上传成功]")
        # 上传后自动整理
        print("\n→ 正在自动整理表格 ...")
        fid = upload_cfg.get("file_id")
        sid = upload_cfg.get("sheet_id")
        if fid and sid:
            if not order_sheet(fid, sid, dry_run=False):
                print("\n❌ 整理失败")
                sys.exit(1)
        else:
            print("[警告] 缺少 file_id/sheet_id，无法自动整理")
    elif dry_run:
        print("\n[试运行结束]")
    else:
        print("\n[上传失败]")
        sys.exit(1)


if __name__ == "__main__":
    main()
