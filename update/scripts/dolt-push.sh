#!/usr/bin/env bash
set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="${PROJECT_ROOT:-$(cd "$SCRIPT_DIR/../.." && pwd)}"

# 加载项目根目录 .env
if [[ -f "$PROJECT_ROOT/.env" ]]; then
	# shellcheck disable=SC1091
	set -a
	source "$PROJECT_ROOT/.env"
	set +a
fi

DOLT_DIR="${DOLT_DIR:-$PROJECT_ROOT/dolt}"
DOLTHUB_REMOTE="${DOLTHUB_REMOTE:-origin}"
DOLT_BRANCH="${DOLT_BRANCH:-main}"
RELEASE_DATE=$(date +%Y%m%d)

MODE="publish"
DRY_RUN=0
UNDO_COUNT=1
UNDO_PUSH=0
ASSUME_YES=0
POSITIONAL=()

usage() {
	cat <<EOF
用法: $(basename "$0") [选项] [DB_PATH]

默认发布模式:
  将 SQLite 中的 authors/videos 表导出并提交推送到 DoltHub
  DB_PATH                 SQLite 数据库路径 (默认: \$PROJECT_ROOT/backend/random-2hu-stuff.db)

选项:
  -n, --dry-run           预演模式 只检查并展示变更 不修改仓库或推送远端
  --undo [N]              撤回最近 N 个 commit 默认为 1 (仅本地 reset)
  --push                  与 --undo 联用 强制推送撤回到远端
  -y, --yes               跳过 --undo 的交互确认
  -h, --help              显示此帮助信息
EOF
}

while [[ $# -gt 0 ]]; do
	case "$1" in
	-h | --help)
		usage
		exit 0
		;;
	-n | --dry-run)
		DRY_RUN=1
		shift
		;;
	--undo)
		MODE="undo"
		if [[ $# -ge 2 && "$2" =~ ^[1-9][0-9]*$ ]]; then
			UNDO_COUNT="$2"
			shift 2
		else
			shift
		fi
		;;
	--undo=*)
		MODE="undo"
		UNDO_VAL="${1#--undo=}"
		if [[ ! "$UNDO_VAL" =~ ^[1-9][0-9]*$ ]]; then
			echo "错误: --undo 的数量必须为正整数: $UNDO_VAL" >&2
			exit 1
		fi
		UNDO_COUNT="$UNDO_VAL"
		shift
		;;
	--push)
		UNDO_PUSH=1
		shift
		;;
	-y | --yes)
		ASSUME_YES=1
		shift
		;;
	--)
		shift
		while [[ $# -gt 0 ]]; do
			POSITIONAL+=("$1")
			shift
		done
		;;
	-*)
		echo "错误: 未知选项 $1" >&2
		usage >&2
		exit 1
		;;
	*)
		POSITIONAL+=("$1")
		shift
		;;
	esac
done

if [[ "$UNDO_PUSH" -eq 1 && "$MODE" != "undo" ]]; then
	echo "错误: --push 只能与 --undo 组合使用" >&2
	exit 1
fi

if [[ "$MODE" == "publish" && ${#POSITIONAL[@]} -gt 1 ]]; then
	echo "错误: 多余的位置参数: ${POSITIONAL[*]:1}" >&2
	exit 1
fi

if [[ "$MODE" == "undo" && ${#POSITIONAL[@]} -gt 0 ]]; then
	if [[ "${POSITIONAL[0]}" =~ ^-?[0-9]+$ ]]; then
		echo "错误: 撤回数量必须为正整数: ${POSITIONAL[0]}" >&2
	else
		echo "错误: --undo 模式不接受位置参数: ${POSITIONAL[*]}" >&2
	fi
	exit 1
fi

require_dolt_repo() {
	if [ ! -d "$DOLT_DIR/.dolt" ]; then
		echo "错误: $DOLT_DIR 不是有效的 Dolt 仓库"
		echo "请先执行:"
		echo "  mkdir -p \"$DOLT_DIR\" && cd \"$DOLT_DIR\""
		echo "  dolt init"
		echo "  dolt remote add origin <yourname/random-2hu-stuff>"
		exit 1
	fi
}

run_undo() {
	require_dolt_repo
	cd "$DOLT_DIR"

	local status_output
	status_output=$(dolt status)
	if ! printf '%s\n' "$status_output" | grep -q "nothing to commit"; then
		if [[ "$DRY_RUN" -eq 1 ]]; then
			echo "警告: $DOLT_DIR 存在未提交变更，继续展示撤回预演:"
			printf '%s\n' "$status_output"
		else
			echo "错误: $DOLT_DIR 存在未提交变更，请先提交或清理后再执行撤回" >&2
			printf '%s\n' "$status_output" >&2
			exit 1
		fi
	fi

	local log_output esc clean_log line
	log_output=$(dolt log -n "$((UNDO_COUNT + 1))" --oneline)
	esc=$(printf '\033')
	clean_log=$(printf '%s\n' "$log_output" | sed "s/${esc}\[[0-9;]*m//g")

	local -a commits=()
	while IFS= read -r line; do
		if [[ -n "$line" ]]; then
			commits+=("$line")
		fi
	done <<<"$clean_log"

	if [[ ${#commits[@]} -le "$UNDO_COUNT" ]]; then
		echo "错误: 历史 commit 数量不足（当前仅 ${#commits[@]} 个），无法撤回 $UNDO_COUNT 个 commit" >&2
		exit 1
	fi

	echo "==> 即将撤回的 commit:"
	local i
	for ((i = 0; i < UNDO_COUNT; i++)); do
		echo "  ${commits[$i]}"
	done
	echo "==> 回退后目标 commit:"
	echo "  ${commits[$UNDO_COUNT]}"

	if [[ "$DRY_RUN" -eq 1 ]]; then
		echo "[dry-run] 将执行: dolt reset --hard \"HEAD~$UNDO_COUNT\""
		if [[ "$UNDO_PUSH" -eq 1 ]]; then
			echo "[dry-run] 将执行: dolt push --force \"$DOLTHUB_REMOTE\" \"$DOLT_BRANCH\""
		fi
		echo "[dry-run] 预演完成，未修改 $DOLT_DIR，也未推送到远端。"
		exit 0
	fi

	if [[ "$ASSUME_YES" -eq 0 ]]; then
		if [ ! -t 0 ]; then
			echo "错误: 非交互环境下执行撤回请加上 -y/--yes 确认" >&2
			exit 1
		fi
		local prompt reply
		if [[ "$UNDO_PUSH" -eq 1 ]]; then
			prompt="确认撤回本地并强制推送到 $DOLTHUB_REMOTE/$DOLT_BRANCH? [y/N] "
		else
			prompt="确认撤回本地 $UNDO_COUNT 个 commit? [y/N] "
		fi
		read -r -p "$prompt" reply
		if [[ ! "$reply" =~ ^[yY]$ ]]; then
			echo "已取消"
			exit 0
		fi
	fi

	dolt reset --hard "HEAD~$UNDO_COUNT"

	if [[ "$UNDO_PUSH" -eq 1 ]]; then
		dolt push --force "$DOLTHUB_REMOTE" "$DOLT_BRANCH"
		echo "已撤回 $UNDO_COUNT 个 commit，并强制同步到 $DOLTHUB_REMOTE/$DOLT_BRANCH。"
	else
		echo "已撤回本地 $UNDO_COUNT 个 commit。"
		echo "如需同步撤回远端，请执行: cd \"$DOLT_DIR\" && dolt push --force \"$DOLTHUB_REMOTE\" \"$DOLT_BRANCH\"（或重新带 --push 运行）"
	fi
}

run_publish() {
	local db_path="${POSITIONAL[0]:-$PROJECT_ROOT/backend/random-2hu-stuff.db}"

	if [ ! -f "$db_path" ]; then
		echo "错误: 找不到数据库文件 $db_path"
		exit 1
	fi

	require_dolt_repo

	echo "==> 从 SQLite 导出表为 CSV ..."
	TMPDIR=$(mktemp -d)
	trap 'rm -rf "$TMPDIR"' EXIT

	python3 - "$db_path" "$TMPDIR" <<'EOF'
import sqlite3, csv, os, sys

db = sqlite3.connect(sys.argv[1])
db.row_factory = sqlite3.Row
tmpdir = sys.argv[2]

for table in ("authors", "videos"):
    rows = db.execute(f"SELECT * FROM {table}").fetchall()
    if not rows:
        continue
    out = os.path.join(tmpdir, f"{table}.csv")
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(rows[0].keys())
        w.writerows(rows)
    print(f"  {table}: {len(rows)} 行 -> {out}")

db.close()
EOF

	local work_dolt_dir
	if [[ "$DRY_RUN" -eq 1 ]]; then
		work_dolt_dir="$TMPDIR/dolt"
		mkdir -p "$work_dolt_dir"
		if ! cp -a --reflink=auto "$DOLT_DIR/.dolt" "$work_dolt_dir/.dolt" 2>/dev/null; then
			cp -a "$DOLT_DIR/.dolt" "$work_dolt_dir/.dolt"
		fi
		if [[ -e "$DOLT_DIR/.doltcfg" ]]; then
			if ! cp -a --reflink=auto "$DOLT_DIR/.doltcfg" "$work_dolt_dir/.doltcfg" 2>/dev/null; then
				cp -a "$DOLT_DIR/.doltcfg" "$work_dolt_dir/.doltcfg"
			fi
		fi
		echo "==> [dry-run] 导入到临时 Dolt 副本 $work_dolt_dir ..."
	else
		work_dolt_dir="$DOLT_DIR"
		echo "==> 导入到 Dolt 仓库 $work_dolt_dir ..."
	fi

	cd "$work_dolt_dir"

	column_exists() {
		local table=$1 column=$2
		dolt sql -r csv -q \
			"SELECT column_name FROM information_schema.columns
     WHERE table_schema = DATABASE()
       AND table_name = '$table'
       AND column_name = '$column';" |
			tail -n +2 |
			grep -qx "$column"
	}

	# 先迁移新增列 避免 dolt table import -r 静默忽略 CSV 值
	if dolt ls | grep -q "^[[:space:]]*videos[[:space:]]*$"; then
		if ! column_exists videos original_duration; then
			echo "  添加 videos.original_duration ..."
			dolt sql -q \
				"ALTER TABLE videos ADD COLUMN original_duration INT AFTER original_thumbnail;"
		fi
		if ! column_exists videos repost_duration; then
			echo "  添加 videos.repost_duration ..."
			dolt sql -q \
				"ALTER TABLE videos ADD COLUMN repost_duration INT AFTER repost_thumbnail;"
		fi
	fi

	# 表存在用 replace (-r) 否则 create (-c)
	dolt_import() {
		local table=$1 file=$2
		if dolt ls | grep -q "^[[:space:]]*${table}[[:space:]]*$"; then
			dolt table import -r "$table" "$file"
		else
			dolt table import -c "$table" "$file"
		fi
	}

	dolt_import authors "$TMPDIR/authors.csv"
	dolt_import videos "$TMPDIR/videos.csv"

	echo "==> 检查变更 ..."
	dolt diff --stat

	if [[ "$DRY_RUN" -eq 1 ]]; then
		echo "[dry-run] 将执行: dolt add ."
		echo "[dry-run] 将执行: dolt commit -m \"database update $RELEASE_DATE\""
		echo "[dry-run] 将执行: dolt push \"$DOLTHUB_REMOTE\" \"$DOLT_BRANCH\""
		echo "[dry-run] 预演完成，未修改 $DOLT_DIR，也未推送到远端。"
		exit 0
	fi

	echo "==> 提交并推送 ..."
	dolt add .
	dolt commit -m "database update $RELEASE_DATE"
	dolt push "$DOLTHUB_REMOTE" "$DOLT_BRANCH"

	echo ""
	echo "发布完成！"
	REMOTE_URL=$(dolt remote -v 2>/dev/null | awk -v r="$DOLTHUB_REMOTE" '$1==r{print $2; exit}' | sed 's|https://doltremoteapi.dolthub.com/||')
	echo "DoltHub 地址: https://www.dolthub.com/repositories/${REMOTE_URL:-<your-repo>}"
	echo "克隆命令: dolt clone ${REMOTE_URL:-<yourname/random-2hu-stuff>}"
}

if [[ "$MODE" == "undo" ]]; then
	run_undo
else
	run_publish
fi
