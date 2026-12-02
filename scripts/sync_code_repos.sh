#!/usr/bin/env bash
# 代码问答用的代码库定时更新：对每个开放项目执行 fetch + 快进合并，让机器人读到最新的 master。
#
# 在宿主机上跑（代码目录由宿主机挂进容器；容器内不一定有 git 凭据）。设计原则：宁可不更新，也不动坏检出——
#   * 只做快进（--ff-only），不会产生合并提交、不会丢本地提交
#   * 工作区有未提交的改动、当前不在目标分支、已和远端分叉：跳过并报警，不强行处理
#   * 不会 checkout / reset / clean，不碰任何本地文件
# 一个项目失败不影响其他项目；有任何项目失败时退出码为 1，方便 cron / 监控发现。
#
# 用法：
#   scripts/sync_code_repos.sh                 # 按 .env / 环境变量的配置更新
#   scripts/sync_code_repos.sh -r /data/code   # 指定代码根目录（宿主机路径），项目在其下同名子目录
#   scripts/sync_code_repos.sh -m 'fbi=/mnt/www/bi,bi-common=/mnt/www/fbi-common'
#                                              # 项目目录和项目名不一致时，逐个指定宿主机路径
#   scripts/sync_code_repos.sh -n              # 只检查、不更新（dry-run）
#
# 配置（环境变量优先，其次项目 .env；.env 只按 KEY=VALUE 解析，不会被当 shell 执行）：
#   CODE_SYNC_MAP       逐项目指定宿主机路径：项目名=路径，逗号分隔。优先于根目录；
#                       项目名是代码问答里用的名字（容器内 /repos/ 下的子目录名），
#                       路径是它在宿主机上的实际目录（两者可以不同名）。
#                       不配也行：脚本会从运行中的机器人容器的挂载里自动得到（需要 docker 权限）
#   CODE_SYNC_ROOT      代码根目录（宿主机路径）。映射里没有的项目到这里找同名子目录；
#                       未设置时用 FBI_REPO_PATH
#   CODE_QA_PROJECTS    要更新的项目，逗号分隔，默认 fbi,bi-common,ard-api,ard-etl
#   CODE_QA_BRANCH      目标分支，默认 master（和代码问答要求的分支保持一致）
#   CODE_SYNC_REMOTE    远端名，默认 origin
#   CODE_SYNC_TIMEOUT   单次 git fetch 的超时秒数，默认 120（系统有 timeout 命令时生效）
#   CODE_SYNC_LOCK_DIR  锁目录，默认 /tmp/my-agent-code-sync.lock
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
ENV_FILE="${CODE_SYNC_ENV_FILE:-$PROJECT_DIR/.env}"

DEFAULT_PROJECTS="fbi,bi-common,ard-api,ard-etl"
DEFAULT_BRANCH="master"

log() { printf '%s [%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" "$2"; }

# 从 .env 里取某个键的值（去掉引号和行尾注释前的空白）；取不到输出空
env_file_value() {
  [ -f "$ENV_FILE" ] || return 0
  local line value
  line="$(grep -E "^[[:space:]]*$1=" "$ENV_FILE" | tail -n 1)" || return 0
  value="${line#*=}"
  value="${value%%[[:space:]]#*}"
  value="${value%"${value##*[![:space:]]}"}"   # 去掉行尾空白
  value="${value#\"}"; value="${value%\"}"
  value="${value#\'}"; value="${value%\'}"
  printf '%s' "$value"
}

# 环境变量优先，其次 .env，最后默认值
setting() {
  local name="$1" default="$2" value
  value="${!name:-}"
  [ -n "$value" ] || value="$(env_file_value "$name")"
  printf '%s' "${value:-$default}"
}

usage() { sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//'; }

ROOT_OVERRIDE=""
MAP_SOURCE=""
DRY_RUN=0
MAP_OVERRIDE=""
while getopts "r:m:nh" opt; do
  case "$opt" in
    r) ROOT_OVERRIDE="$OPTARG" ;;
    m) MAP_OVERRIDE="$OPTARG" ;;
    n) DRY_RUN=1 ;;
    h) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
done

ROOT="${ROOT_OVERRIDE:-$(setting CODE_SYNC_ROOT "")}"
[ -n "$ROOT" ] || ROOT="$(setting FBI_REPO_PATH "")"
PATH_MAP="${MAP_OVERRIDE:-$(setting CODE_SYNC_MAP "")}"
CONTAINER_ROOT="$(setting FBI_REPO_PATH "/repos")"   # 容器内的代码根目录（.env 里给机器人用的那个值）
PROJECTS="$(setting CODE_QA_PROJECTS "$DEFAULT_PROJECTS")"
BRANCH="$(setting CODE_QA_BRANCH "$DEFAULT_BRANCH")"
REMOTE="$(setting CODE_SYNC_REMOTE "origin")"
FETCH_TIMEOUT="$(setting CODE_SYNC_TIMEOUT "120")"
LOCK_DIR="${CODE_SYNC_LOCK_DIR:-/tmp/my-agent-code-sync.lock}"


# 防止上一轮还没跑完（网络慢）又启动一轮：mkdir 是原子操作，macOS / Linux 都能用
acquire_lock() {
  if mkdir "$LOCK_DIR" 2>/dev/null; then
    printf '%s' "$$" > "$LOCK_DIR/pid"
    return 0
  fi
  local holder
  holder="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
  if [ -n "$holder" ] && ! kill -0 "$holder" 2>/dev/null; then  # 持有者已不在：上次异常退出留下的锁
    log WARN "清理残留的锁（进程 $holder 已不存在）"
    rm -rf "$LOCK_DIR"
    mkdir "$LOCK_DIR" 2>/dev/null && printf '%s' "$$" > "$LOCK_DIR/pid" && return 0
  fi
  return 1
}

if ! acquire_lock; then
  log WARN "上一轮更新还在运行，本轮跳过"
  exit 0
fi
trap 'rm -rf "$LOCK_DIR"' EXIT

run_git() {  # run_git <dir> <args...>；有 timeout 命令就给 fetch 加超时
  local dir="$1"; shift
  if [ "${1:-}" = "fetch" ] && command -v timeout >/dev/null 2>&1; then
    GIT_TERMINAL_PROMPT=0 timeout "$FETCH_TIMEOUT" git -C "$dir" "$@"
  else
    GIT_TERMINAL_PROMPT=0 git -C "$dir" "$@"
  fi
}

# 没有手动配置时，从运行着的机器人容器的挂载信息里自动得到「项目名=宿主机路径」：
# 找到把本项目目录挂进去的容器，再取它挂在 <容器内代码根目录>/<项目名> 的那些挂载。
# 这样新增项目只要给容器多挂一个目录，不用再改这里的任何配置。docker 不可用时输出空。
detect_map_from_docker() {
  command -v docker >/dev/null 2>&1 || return 0
  local self ids id mounts root="${CONTAINER_ROOT%/}"
  self="$(cd "$PROJECT_DIR" && pwd -P)"
  ids="$(docker ps -q 2>/dev/null)" || return 0
  for id in $ids; do
    mounts="$(docker inspect --format '{{range .Mounts}}{{.Source}}|{{.Destination}}{{"\n"}}{{end}}' "$id" 2>/dev/null)" || continue
    printf '%s\n' "$mounts" | grep -qE "^($PROJECT_DIR|$self)\|" || continue
    printf '%s\n' "$mounts" | awk -F'|' -v root="$root/" '
      index($2, root) == 1 { name = substr($2, length(root) + 1); if (name != "" && name !~ /\//) printf "%s%s=%s", sep, name, $1; sep = "," }'
    return 0
  done
}

# 项目的宿主机目录：先看 CODE_SYNC_MAP 里有没有，没有就是 <根目录>/<项目名>；都没有时输出空
project_dir() {
  local project="$1" pair key
  local -a pairs
  IFS=',' read -r -a pairs <<< "$PATH_MAP"
  for pair in ${pairs[@]+"${pairs[@]}"}; do
    key="$(printf '%s' "${pair%%=*}" | tr -d '[:space:]')"
    if [ "$key" = "$project" ] && [ "$pair" != "${pair#*=}" ]; then
      printf '%s' "${pair#*=}" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//'
      return 0
    fi
  done
  [ -n "$ROOT" ] && printf '%s' "$ROOT/$project"
  return 0
}

if [ -z "$PATH_MAP" ]; then
  PATH_MAP="$(detect_map_from_docker)"
  [ -n "$PATH_MAP" ] && MAP_SOURCE="（从容器挂载自动得到）"
fi

FAILED=0
UPDATED=0

sync_one() {
  local project="$1" dir current before after
  dir="$(project_dir "$project")"

  if [ -z "$dir" ]; then
    log ERROR "$project: 没有配置路径（需要 CODE_SYNC_MAP 里有 $project=<路径>，或指定代码根目录）"; return 1
  fi
  if [ ! -d "$dir" ]; then
    log WARN "$project: 目录 $dir 不存在，跳过"; return 1
  fi
  if ! git -C "$dir" rev-parse --git-dir >/dev/null 2>&1; then
    log WARN "$project: 不是 git 仓库，跳过"; return 1
  fi

  current="$(git -C "$dir" symbolic-ref --quiet --short HEAD 2>/dev/null || true)"
  if [ "$current" != "$BRANCH" ]; then
    log WARN "$project: 当前在 '${current:-游离 HEAD}'，不在 $BRANCH，跳过（脚本不会切换分支）"; return 1
  fi
  if [ -n "$(git -C "$dir" status --porcelain --untracked-files=no)" ]; then
    log WARN "$project: 工作区有未提交的改动，跳过"; return 1
  fi

  if ! run_git "$dir" fetch --quiet "$REMOTE" "$BRANCH"; then
    log ERROR "$project: git fetch $REMOTE $BRANCH 失败（网络 / 凭据 / 超时）"; return 1
  fi

  before="$(git -C "$dir" rev-parse --short HEAD)"
  after="$(git -C "$dir" rev-parse --short FETCH_HEAD)"
  if git -C "$dir" merge-base --is-ancestor FETCH_HEAD HEAD; then
    log INFO "$project: 已是最新（$before）"; return 0
  fi
  if ! git -C "$dir" merge-base --is-ancestor HEAD FETCH_HEAD; then
    log ERROR "$project: 本地 $before 与远端 $after 已分叉，无法快进，需要人工处理"; return 1
  fi

  if [ "$DRY_RUN" -eq 1 ]; then
    log INFO "$project: [dry-run] 可从 $before 快进到 $after"; return 0
  fi
  if ! git -C "$dir" merge --ff-only --quiet FETCH_HEAD; then
    log ERROR "$project: 快进合并失败（可能有未跟踪文件挡路）"; return 1
  fi
  log INFO "$project: 已更新 $before -> $after"
  UPDATED=$((UPDATED + 1))
}

log INFO "开始更新代码库：root=${ROOT:-（未设置）} map=${PATH_MAP:-（无）}${MAP_SOURCE:-} branch=$BRANCH remote=$REMOTE projects=$PROJECTS$([ "$DRY_RUN" -eq 1 ] && echo ' (dry-run)')"
IFS=',' read -r -a PROJECT_LIST <<< "$PROJECTS"
for raw in "${PROJECT_LIST[@]}"; do
  project="$(printf '%s' "$raw" | tr -d '[:space:]')"
  [ -n "$project" ] || continue
  case "$project" in
    */*|..|.) log ERROR "项目名 '$project' 不合法，跳过"; FAILED=$((FAILED + 1)); continue ;;
  esac
  sync_one "$project" || FAILED=$((FAILED + 1))
done

log INFO "完成：更新 $UPDATED 个，失败/跳过 $FAILED 个"
[ "$FAILED" -eq 0 ]
