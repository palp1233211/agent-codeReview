#!/usr/bin/env bash
# 把 sync_code_repos.sh 安装成宿主机的定时任务（crontab），可重复执行：已有的同名任务会被替换。
#
# 用法：
#   scripts/install_code_sync_cron.sh                  # 每 10 分钟更新一次
#   scripts/install_code_sync_cron.sh -s '*/5 * * * *' # 自定义 cron 表达式
#   scripts/install_code_sync_cron.sh -r /data/code    # 指定代码根目录（宿主机路径），写进任务里
#   scripts/install_code_sync_cron.sh -m 'fbi=/mnt/www/bi,bi-common=/mnt/www/fbi-common,...'
#                                                      # 项目目录和项目名不同名时逐个指定
#   scripts/install_code_sync_cron.sh -p               # 只打印将写入的任务，不修改 crontab
#   scripts/install_code_sync_cron.sh -u               # 卸载
#
# 日志默认写到 <项目>/logs/code-sync.log（超过 1MB 自动轮转一次，保留一份 .1）。
set -eu

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
SYNC_SCRIPT="$SCRIPT_DIR/sync_code_repos.sh"
LOG_FILE="${CODE_SYNC_LOG:-$PROJECT_DIR/logs/code-sync.log}"
MARKER="# my-agent:code-sync"

SCHEDULE="*/10 * * * *"
ROOT=""
MAP=""
PRINT_ONLY=0
UNINSTALL=0
while getopts "s:r:m:pu" opt; do
  case "$opt" in
    s) SCHEDULE="$OPTARG" ;;
    r) ROOT="$OPTARG" ;;
    m) MAP="$OPTARG" ;;
    p) PRINT_ONLY=1 ;;
    u) UNINSTALL=1 ;;
    *) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 2 ;;
  esac
done

# 当前 crontab 里去掉本任务后的内容（没有 crontab 时为空）
current_without_ours() {
  { crontab -l 2>/dev/null || true; } | grep -vF "$MARKER" || true
}

if [ "$UNINSTALL" -eq 1 ]; then
  current_without_ours | crontab -
  echo "已卸载代码更新定时任务"
  exit 0
fi

[ -x "$SYNC_SCRIPT" ] || chmod +x "$SYNC_SCRIPT"

root_arg=""
[ -n "$ROOT" ] && root_arg=" -r '$ROOT'"
[ -n "$MAP" ] && root_arg="$root_arg -m '$MAP'"

# 日志太大时先轮转，再追加本轮输出；cron 的环境很干净，PATH 要显式给
ENTRY="$SCHEDULE PATH=/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin; mkdir -p '$(dirname "$LOG_FILE")'; [ \"\$(wc -c < '$LOG_FILE' 2>/dev/null || echo 0)\" -gt 1048576 ] && mv '$LOG_FILE' '$LOG_FILE.1'; '$SYNC_SCRIPT'$root_arg >> '$LOG_FILE' 2>&1 $MARKER"

if [ "$PRINT_ONLY" -eq 1 ]; then
  echo "$ENTRY"
  exit 0
fi

{ current_without_ours; echo "$ENTRY"; } | crontab -
echo "已安装：$SCHEDULE"
echo "日志：$LOG_FILE"
echo "查看：crontab -l | grep code-sync"
