#!/usr/bin/env python3
"""
从 RSSHub 获取 B 站用户视频信息，筛选时间范围内的视频并输出 CSV。

配置文件：config/fetcher.jsonc
CSV 输出：output/author-YYYYMMDD.csv
CSV 格式：空, 空, title, link, 翻译状态
"""

import argparse
import csv
import json
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from importlib import import_module
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus
from xml.etree import ElementTree as ET

import requests
from env import load_dotenv
from requests.adapters import HTTPAdapter

parse_time_range = import_module("time-range").parse_time_range
from urllib3.util.retry import Retry

# ==================== JSONC 解析 ====================


def load_jsonc(filepath: str) -> dict:
    """
    加载 JSONC 配置文件（支持 // 和 /* */ 注释）。
    使用状态机识别字符串边界，避免误删字符串内的 //。
    """
    with open(filepath, "r", encoding="utf-8") as f:
        content = f.read()

    # 1. 移除多行注释 /* ... */
    content = re.sub(r"/\*.*?\*/", "", content, flags=re.DOTALL)

    # 2. 逐行处理单行注释 //
    lines = content.split("\n")
    cleaned_lines = []
    for line in lines:
        in_double = False
        in_single = False
        comment_idx = -1
        i = 0
        while i < len(line) - 1:
            c = line[i]
            if in_double:
                if c == "\\":
                    i += 2
                    continue
                if c == '"':
                    in_double = False
            elif in_single:
                if c == "\\":
                    i += 2
                    continue
                if c == "'":
                    in_single = False
            else:
                if c == '"':
                    in_double = True
                elif c == "'":
                    in_single = True
                elif c == "/" and line[i + 1] == "/":
                    comment_idx = i
                    break
            i += 1
        if comment_idx >= 0:
            line = line[:comment_idx]
        cleaned_lines.append(line)

    return json.loads("\n".join(cleaned_lines))


# ==================== 用户配置归一化 ====================


def normalize_user_config(raw_entry, defaults: dict) -> dict:
    """
    将 users 列表中的每一个条目统一为内部格式：
    {
        "id": str,
        "translation_status": int | "auto",
        "keyword_map": dict[str, int],
        "fallback": int | None,
        "tag_keywords": list[str]
    }
    """
    if isinstance(raw_entry, str):
        entry = {"id": raw_entry}
    elif isinstance(raw_entry, dict):
        entry = raw_entry.copy()
    else:
        raise TypeError(f"users 条目必须是字符串或对象，得到: {type(raw_entry)}")

    uid = str(entry.get("id", "")).strip()
    if not uid:
        raise ValueError(f"用户条目缺少 id: {entry}")

    return {
        "id": uid,
        "translation_status": entry.get(
            "translation_status", defaults["translation_status"]
        ),
        "keyword_map": entry.get("keyword_map", defaults["keyword_map"]),
        "fallback": entry.get("fallback", defaults["fallback"]),
        "tag_keywords": entry.get("tag_keywords", []),
    }


# ==================== 日期工具 ====================

TZ_BEIJING = timezone(timedelta(hours=8))


def parse_pub_date(date_str: str) -> datetime | None:
    """解析 RSS pubDate（RFC 2822 格式），返回 UTC datetime。"""
    if not date_str:
        return None
    try:
        dt = datetime.strptime(date_str.strip(), "%a, %d %b %Y %H:%M:%S %Z")
        return dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="抓取 B 站用户视频 RSS")
    parser.add_argument(
        "--time-range",
        type=parse_time_range,
        help="覆盖配置中的时间范围：today、yesterday、all、YYYYMMDD 或最近 N 个自然日",
    )
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--output-date", help="定时任务固定输出日期 YYYYMMDD")
    parser.add_argument("--state-file", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument(
        "--resume",
        action="store_true",
        help="根据报告继续未完成作者/视频；需配合 --report",
    )
    return parser.parse_args(argv)


def is_within_range(
    dt: datetime | None, time_range: Any, now: datetime | None = None
) -> bool:
    """
    判断视频发布时间是否在时间范围内。
    - "today": 仅当天（北京时间）
    - "yesterday": 仅昨天（北京时间）
    - "all":   所有视频
    - int:     最近 N 个自然日（含今天）
    - YYYYMMDD: 指定日期
    """
    if dt is None:
        return False
    if time_range == "all":
        return True

    now = now or datetime.now(TZ_BEIJING)
    dt_beijing = dt.astimezone(TZ_BEIJING)

    if time_range == "today":
        return dt_beijing.date() == now.date()
    if time_range == "yesterday":
        return dt_beijing.date() == now.date() - timedelta(days=1)

    if isinstance(time_range, (int, float)):
        days = int(time_range)
        start_date = now.date() - timedelta(days=days - 1)
        return start_date <= dt_beijing.date() <= now.date()

    if isinstance(time_range, str) and re.fullmatch(r"\d{8}", time_range):
        return dt_beijing.strftime("%Y%m%d") == time_range

    return False


# ==================== 翻译状态判断（auto 模式） ====================


def determine_translation_status(title: str, user_cfg: dict) -> int | str:
    """
    根据用户配置决定 CSV 第五列的值。

    返回:
        int  - 翻译状态 1~5
        ""   - 留空（fallback 为 null 且无匹配时）
    """
    ts = user_cfg["translation_status"]

    # 数字模式：固定值
    if isinstance(ts, int):
        return ts

    # auto 模式：关键字匹配
    if ts == "auto":
        keyword_map = user_cfg.get("keyword_map", {})
        # 按配置中的顺序依次匹配（Python 3.7+ dict 保序）
        for keyword, status in keyword_map.items():
            if keyword and keyword in title:
                return int(status)

        # 无匹配 → 回退
        fallback = user_cfg.get("fallback")
        if fallback is None:
            return ""  # CSV 留空
        return int(fallback)

    # 兜底
    return ""


# ==================== 状态与请求 ====================


def load_state(filepath: Path) -> dict:
    if not filepath.exists():
        return {"version": 1, "users": {}}
    with open(filepath, "r", encoding="utf-8") as f:
        state = json.load(f)
    if not isinstance(state, dict) or not isinstance(state.get("users"), dict):
        raise ValueError(f"状态文件格式无效: {filepath}")
    return state


def save_state(filepath: Path, state: dict) -> None:
    """原子写入状态，避免运行中断留下半个 JSON 文件。"""
    filepath.parent.mkdir(parents=True, exist_ok=True)
    temp_path = filepath.with_suffix(filepath.suffix + ".tmp")
    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(temp_path, filepath)


def create_retry_session(retries: int = 3, backoff_factor: float = 1.0):
    retry = Retry(
        total=retries,
        connect=retries,
        read=retries,
        status=retries,
        allowed_methods=frozenset({"GET"}),
        status_forcelist=(429, 500, 502, 503, 504),
        backoff_factor=backoff_factor,
        respect_retry_after_header=True,
    )
    session = requests.Session()
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def extract_bvid(video_url: str) -> str:
    match = re.search(r"/video/(BV[0-9A-Za-z]+)", video_url)
    if not match:
        raise ValueError(f"无法从视频链接提取 BV 号: {video_url}")
    return match.group(1)


def update_csv(filepath: Path, rows: list[dict]) -> tuple[int, int]:
    """保留已有 CSV 行，按 B 站链接追加新行并原子替换文件。"""
    existing_rows = []
    if filepath.exists():
        with open(filepath, "r", newline="", encoding="utf-8-sig") as f:
            existing_rows = list(csv.reader(f))

    known_links = {row[3] for row in existing_rows if len(row) > 3}
    rows_to_append = []
    for row in rows:
        if row["link"] in known_links:
            continue
        known_links.add(row["link"])
        rows_to_append.append(row)

    temp_path = filepath.with_suffix(filepath.suffix + ".tmp")
    with open(temp_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerows(existing_rows)
        for row in rows_to_append:
            writer.writerow(
                ["", "", row["title"], row["link"], row["translation_status"]]
            )
    os.replace(temp_path, filepath)
    return len(rows_to_append), len(existing_rows) + len(rows_to_append)


def load_existing_bvids(output_dir: Path) -> set[str]:
    """从已有 CSV 恢复已输出 BV，兼容首次启用或状态文件丢失。"""
    bvids = set()
    if not output_dir.exists():
        return bvids
    for filepath in output_dir.glob("*.csv"):
        with open(filepath, "r", newline="", encoding="utf-8-sig") as f:
            for row in csv.reader(f):
                if len(row) <= 3:
                    continue
                try:
                    bvids.add(extract_bvid(row[3]))
                except ValueError:
                    continue
    return bvids


# ==================== RSS 获取与解析 ====================


def sanitize_error(error: Any, access_key: str | None = None) -> str:
    """脱敏错误信息中的 RSSHub 密钥参数"""
    message = str(error)
    if access_key:
        for token in (
            access_key,
            quote(access_key, safe=""),
            quote_plus(access_key),
        ):
            if token:
                message = message.replace(token, "[REDACTED]")
    return re.sub(
        r"([?&](?:key|code)=)[^&\s'\"<>]+",
        r"\1[REDACTED]",
        message,
        flags=re.IGNORECASE,
    )


def fetch_rss(
    baseurl: str,
    user_id: str,
    session=requests,
    timeout: float = 30,
    access_key: str | None = None,
) -> str:
    """从 RSSHub 获取指定用户的视频 RSS XML"""
    url = f"{baseurl.rstrip('/')}/bilibili/user/video/{user_id}"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        )
    }
    kwargs: dict[str, Any] = {"headers": headers, "timeout": timeout}
    if access_key:
        kwargs["params"] = {"key": access_key}
    resp = session.get(url, **kwargs)
    resp.raise_for_status()
    return resp.text


def fetch_video_tags(
    video_url: str, session=requests, timeout: float = 30
) -> list[str]:
    """从 B 站 API 获取视频 tag 名称。"""
    bvid = extract_bvid(video_url)
    resp = session.get(
        "https://api.bilibili.com/x/tag/archive/tags",
        params={"bvid": bvid},
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            )
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("code") != 0:
        raise RuntimeError(f"B站 tag API 返回错误: {payload.get('message')}")

    return [
        tag["tag_name"]
        for tag in payload.get("data") or []
        if isinstance(tag, dict) and tag.get("tag_name")
    ]


def matches_tag_keywords(tags: list[str], user_cfg: dict) -> bool:
    """检查 tag 是否包含该用户配置的任一关键字（忽略大小写）。"""
    keywords = user_cfg.get("tag_keywords", [])
    if not keywords:
        return True

    folded_tags = [tag.casefold() for tag in tags]
    return any(
        str(keyword).casefold() in tag for keyword in keywords for tag in folded_tags
    )


def parse_rss(xml_content: str) -> tuple[str | None, list[dict]]:
    """
    解析 RSS XML。
    返回: (作者名, [{"title":..., "link":..., "pubDate":...}, ...])
    """
    root = ET.fromstring(xml_content)
    channel = root.find("channel")
    if channel is None:
        return None, []

    # 提取作者名（去掉 " 的 bilibili 空间" 后缀）
    title_elem = channel.find("title")
    author = "unknown"
    if title_elem is not None and title_elem.text:
        author = title_elem.text.strip()
        author = re.sub(r"\s*的\s*bilibili\s*空间\s*$", "", author).strip()

    items = []
    for item in channel.findall("item"):
        t = item.find("title")
        l = item.find("link")
        p = item.find("pubDate")
        items.append(
            {
                "title": t.text if t is not None and t.text else "",
                "link": l.text if l is not None and l.text else "",
                "pubDate": p.text if p is not None and p.text else "",
            }
        )

    return author, items


# ==================== 主流程 ====================


def main(argv=None):
    args = parse_args(argv)
    if args.resume and not args.report:
        raise ValueError("--resume 需要 --report")
    script_dir = Path(__file__).resolve().parent
    load_dotenv(script_dir / "config" / ".env", quiet=True)

    # 配置文件位于 config/ 子目录
    config_path = script_dir / "config" / "fetcher.jsonc"
    if not config_path.exists():
        print(f"[错误] 配置文件不存在: {config_path}")
        sys.exit(1)

    config = load_jsonc(str(config_path))

    # ---------- 全局默认值 ----------
    baseurl = config.get("baseurl", "https://rsshub.defnothowl.com")
    access_key = os.getenv("RSSHUB_ACCESS_KEY", "").strip() or None
    time_range = (
        args.time_range
        if args.time_range is not None
        else config.get("time_range", "today")
    )
    state_path = args.state_file or Path(config.get("state_file", "state/fetcher.json"))
    if not state_path.is_absolute():
        state_path = script_dir / state_path
    state = load_state(state_path)
    request_timeout = float(config.get("request_timeout", 30))
    if request_timeout <= 0:
        print("[错误] request_timeout 必须大于 0")
        sys.exit(1)
    retry_session = create_retry_session(
        retries=int(config.get("request_retries", 3)),
        backoff_factor=float(config.get("retry_backoff_factor", 1.0)),
    )
    output_dir = args.output_dir or script_dir / "output"
    os.makedirs(output_dir, exist_ok=True)
    existing_bvids = load_existing_bvids(output_dir)
    defaults = {
        "translation_status": config.get("default_translation_status", "auto"),
        "keyword_map": config.get("default_keyword_map", {}),
        "fallback": config.get("default_fallback", 5),
    }

    # ---------- 归一化用户列表 ----------
    raw_users = config.get("users", [])
    if not raw_users:
        print("[错误] 配置文件中 users 为空，请至少指定一个用户")
        sys.exit(1)

    previous = {}
    if args.resume and args.report.exists():
        previous = json.loads(args.report.read_text())
        if previous.get("time_range") != time_range:
            raise ValueError("报告时间范围不同，不能续跑")
    user_results = previous.get("user_results", {}) if args.resume else {}
    failures = []

    def fail(stage, uid, bvid=None, **details):
        failures.append(
            {
                "stage": stage,
                "uid": uid,
                "bvid": bvid,
                "retryable": stage not in ("publication_date", "bvid", "config"),
                **details,
            }
        )

    users = []
    for entry in raw_users:
        try:
            users.append(normalize_user_config(entry, defaults))
        except (ValueError, TypeError) as e:
            print(f"[警告] 跳过无效用户条目: {e}")
            fail("config", "invalid-entry")

    if not users:
        print("[错误] 没有有效的用户配置")
        sys.exit(1)

    # ---------- 收集视频数据 ----------
    grouped_rows = defaultdict(list)
    total_matched = 0

    today_str = args.output_date or datetime.now(TZ_BEIJING).strftime("%Y%m%d")

    def flush_rows():
        for author, rows in grouped_rows.items():
            safe_author = re.sub(r'[\\/:*?"<>|]', "_", author)
            filename = f"{safe_author}-{today_str}.csv"
            filepath = output_dir / filename

            try:
                added_count, row_count = update_csv(filepath, rows)
            except OSError:
                if not args.report:
                    raise
                for row in rows:
                    fail("csv", row["uid"], row["bvid"])
                continue

            for row in rows:
                user_state = state["users"][row["uid"]]
                seen = set(user_state.get("seen_bvids", []))
                seen.add(row["bvid"])
                existing_bvids.add(row["bvid"])
                user_state["seen_bvids"] = sorted(seen)

            print(
                f"\n✓ 已更新: {filepath}  "
                f"(新增 {added_count} 条，共 {row_count} 条)"
            )
        grouped_rows.clear()

    user_results = {
        u["id"]: user_results.get(
            u["id"],
            {
                "status": "pending",
                "failures": [{"stage": "pending", "uid": u["id"], "retryable": True}],
            },
        )
        for u in users
    }

    def all_failures():
        return [f for f in failures if f["uid"] == "invalid-entry"] + [
            failure
            for result in user_results.values()
            for failure in result.get("failures", [])
        ]

    def progress():
        if args.report:
            problems = all_failures()
            save_state(
                args.report,
                {
                    "version": 2,
                    "complete": not problems,
                    "failures": problems,
                    "user_results": user_results,
                    "users": len(users),
                    "completed_users": sum(
                        r.get("status") == "complete" for r in user_results.values()
                    ),
                    "matched": total_matched,
                    "time_range": time_range,
                    "coverage": "仅验证 RSS 返回内容，不保证平台投稿完整覆盖",
                },
            )

    progress()

    for user_cfg in users:
        uid = user_cfg["id"]
        result = user_results[uid]
        if args.resume and result.get("status") == "complete":
            print(f"✓ 作者 {result.get('author', uid)} 已完成，跳过网络请求")
            continue
        if (
            args.resume
            and result.get("failures")
            and all(not f.get("retryable", True) for f in result["failures"])
        ):
            print(f"作者 {result.get('author', uid)} 需要人工核对，保留失败清单")
            continue
        failure_start = len(failures)
        user_state = state["users"].setdefault(uid, {"seen_bvids": []})
        seen_bvids = set(user_state.get("seen_bvids", []))
        print(f"→ 正在获取用户 {uid} 的视频 RSS ...")
        try:
            if args.resume and result.get("rss_complete"):
                author, items = result["author"], result["items"]
                print("  使用已成功读取的 RSS，只继续未完成视频")
            else:
                xml_content = fetch_rss(
                    baseurl,
                    uid,
                    retry_session,
                    timeout=request_timeout,
                    access_key=access_key,
                )
                author, items = parse_rss(xml_content)
                if author is None:
                    raise ValueError("RSS 缺少 channel")
                result.update(rss_complete=True, author=author, items=items)
                user_state["author"] = author
                progress()
            print(f"  作者: {author}  |  RSS 共返回 {len(items)} 条")

            matched = 0
            for item in items:
                pub_dt = parse_pub_date(item["pubDate"])
                if pub_dt is None:
                    fail(
                        "publication_date",
                        uid,
                        video=item["link"],
                        title=item["title"],
                        author=author,
                    )
                    continue
                if not is_within_range(pub_dt, time_range):
                    continue

                try:
                    bvid = extract_bvid(item["link"])
                except ValueError as e:
                    print(f"  [警告] {e}")
                    fail(
                        "bvid",
                        uid,
                        video=item["link"],
                        title=item["title"],
                        author=author,
                    )
                    continue
                if bvid in seen_bvids or bvid in existing_bvids:
                    seen_bvids.add(bvid)
                    continue

                tag_keywords = user_cfg["tag_keywords"]
                if tag_keywords:
                    try:
                        tags = fetch_video_tags(
                            item["link"], retry_session, timeout=request_timeout
                        )
                    except (requests.RequestException, ValueError, RuntimeError) as e:
                        fail(
                            "tags",
                            uid,
                            bvid,
                            author=author,
                            title=item["title"],
                            video=item["link"],
                        )
                        print(f"  [警告] 无法获取视频 tag，已跳过 {item['link']}: {e}")
                        continue
                    if not matches_tag_keywords(tags, user_cfg):
                        seen_bvids.add(bvid)
                        continue

                ts = determine_translation_status(item["title"], user_cfg)
                grouped_rows[author].append(
                    {
                        "title": item["title"],
                        "link": item["link"],
                        "translation_status": ts,
                        "uid": uid,
                        "bvid": bvid,
                    }
                )
                matched += 1
                total_matched += 1

            print(f"  命中时间范围及 tag 过滤条件: {matched} 条")
            user_state["seen_bvids"] = sorted(seen_bvids)

        except requests.RequestException as e:
            fail("rss", uid)
            print(f"  [警告] 网络请求失败: {sanitize_error(e, access_key)}")
            continue
        except ET.ParseError as e:
            fail("rss", uid)
            print(f"  [警告] XML 解析失败: {sanitize_error(e, access_key)}")
            continue
        except Exception as e:
            fail("rss", uid)
            print(f"  [警告] 未知错误: {sanitize_error(e, access_key)}")
            continue
        finally:
            if args.report:
                flush_rows()
                try:
                    save_state(state_path, state)
                except OSError:
                    fail("state", uid)
                result["failures"] = failures[failure_start:]
                result["status"] = "pending" if result["failures"] else "complete"
                result["videos"] = {
                    item["link"]: {
                        "title": item["title"],
                        "complete": not any(
                            failure.get("video") == item["link"]
                            or (failure.get("bvid") and failure["bvid"] in item["link"])
                            for failure in result["failures"]
                        ),
                    }
                    for item in result.get("items", [])
                    if item.get("link")
                    and is_within_range(
                        parse_pub_date(item.get("pubDate", "")), time_range
                    )
                }
                progress()

    # ---------- 按作者输出 CSV 到 output/ 目录 ----------

    flush_rows()

    try:
        save_state(state_path, state)
    except OSError:
        fail("state", "all")
        if not args.report:
            raise
    if args.report:
        if any(f["stage"] == "state" for f in failures):
            for result in user_results.values():
                result.update(
                    status="pending",
                    failures=[{"stage": "state", "uid": "all", "retryable": True}],
                )
        progress()

    if total_matched == 0:
        print("\n没有发现尚未处理且符合条件的视频。")

    problems = all_failures() if args.report else failures
    print(
        f"\n本轮结束：{len(users)} 位作者，新增 {total_matched} 条，未完成问题 {len(problems)} 项。"
    )
    if args.report and problems:
        sys.exit(2)


if __name__ == "__main__":
    main()
