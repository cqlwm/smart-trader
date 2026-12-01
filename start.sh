#!/usr/bin/env bash
# 统一启动入口: 本地开发 / 本地生产 / Docker
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

IMAGE_NAME="smart-trader"
IMAGE_TAG="${IMAGE_TAG:-latest}"
CONTAINER_NAME="${CONTAINER_NAME:-smart-trader}"
FRONTEND_PORT=5173

MODE="dev"
BUILD_IMAGE=1

usage() {
  cat <<'EOF'
用法: ./start.sh [选项]

模式 (三选一, 默认本地开发):
  --dev           本地开发: 后端热重载 + Vite 开发服务器(5173)
  --prod          本地生产: 构建前端后由后端单端口托管
  --docker        构建镜像并以容器后台运行

其他:
  --no-build      --docker 模式下跳过镜像构建, 复用现有镜像
  -h, --help      显示本帮助

环境变量:
  SMART_TRADER_API_PORT  覆盖 .env 中的后端端口 (默认 8000)
  IMAGE_TAG              镜像标签 (默认 latest)
  CONTAINER_NAME         容器名 (默认 smart-trader)
EOF
}

if [ -t 1 ]; then
  C_INFO=$'\033[1;34m'
  C_ERR=$'\033[1;31m'
  C_OFF=$'\033[0m'
else
  C_INFO=""
  C_ERR=""
  C_OFF=""
fi

log_info() { printf '%s[start]%s %s\n' "$C_INFO" "$C_OFF" "$*"; }
log_error() { printf '%s[start]%s %s\n' "$C_ERR" "$C_OFF" "$*" >&2; }

require_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    log_error "缺少命令: $1"
    exit 1
  fi
}

ensure_env_file() {
  if [ ! -f .env ]; then
    log_error ".env 不存在, 请按 README「配置环境变量」创建"
    exit 1
  fi
}

env_value() {
  local line
  line="$(grep -E "^$1=" .env | tail -n 1 || true)"
  printf '%s' "${line#*=}"
}

backend_port() {
  local port="${SMART_TRADER_API_PORT:-}"
  if [ -z "$port" ]; then
    port="$(env_value SMART_TRADER_API_PORT)"
  fi
  printf '%s' "${port:-8000}"
}

ensure_python_env() {
  if [ ! -d .venv ]; then
    log_info "未找到 .venv, 执行 uv sync"
    uv sync
  fi
}

ensure_web_env() {
  if [ ! -d web/node_modules ]; then
    log_info "未找到 web/node_modules, 执行 npm install"
    (cd web && npm install)
  fi
}

kill_tree() {
  local pid="$1" child
  [ -n "$pid" ] || return 0
  for child in $(pgrep -P "$pid" 2>/dev/null || true); do
    kill_tree "$child"
  done
  kill "$pid" 2>/dev/null || true
}

stop_tree() {
  local pid="$1" i=0
  [ -n "$pid" ] || return 0
  kill_tree "$pid"
  while kill -0 "$pid" 2>/dev/null && [ "$i" -lt 20 ]; do
    sleep 0.1
    i=$((i + 1))
  done
  kill -9 "$pid" 2>/dev/null || true
}

BACKEND_PID=""
FRONTEND_PID=""

cleanup() {
  trap - EXIT INT TERM
  log_info "正在停止本地服务"
  stop_tree "$FRONTEND_PID"
  stop_tree "$BACKEND_PID"
  wait 2>/dev/null || true
}

run_dev() {
  require_cmd uv
  require_cmd npm
  ensure_env_file
  ensure_python_env
  ensure_web_env

  local port
  port="$(backend_port)"

  log_info "后端 http://127.0.0.1:${port} (热重载)"
  log_info "前端 http://127.0.0.1:${FRONTEND_PORT} (Vite, /api 代理到 ${port})"
  if [ "$port" != "8000" ]; then
    log_error "注意: vite.config.ts 的代理目标固定为 8000, 当前后端端口为 ${port}, 前端 /api 请求会失败"
  fi

  uv run python run.py --reload &
  BACKEND_PID=$!
  (cd web && npm run dev) &
  FRONTEND_PID=$!

  trap cleanup EXIT
  trap 'cleanup; exit 0' INT TERM

  while kill -0 "$BACKEND_PID" 2>/dev/null && kill -0 "$FRONTEND_PID" 2>/dev/null; do
    sleep 1
  done
  log_error "有服务进程退出, 停止另一个进程"
  exit 1
}

run_prod() {
  require_cmd uv
  require_cmd npm
  ensure_env_file
  ensure_python_env
  ensure_web_env

  local port
  port="$(backend_port)"

  log_info "构建前端 (web/dist)"
  (cd web && npm run build)

  log_info "后端 http://127.0.0.1:${port} (同时托管前端)"
  exec uv run python run.py
}

run_docker() {
  require_cmd docker
  ensure_env_file

  local port
  port="$(backend_port)"

  mkdir -p .data

  if [ "$BUILD_IMAGE" -eq 1 ]; then
    log_info "构建镜像 ${IMAGE_NAME}:${IMAGE_TAG}"
    docker build -t "${IMAGE_NAME}:${IMAGE_TAG}" .
  elif ! docker image inspect "${IMAGE_NAME}:${IMAGE_TAG}" >/dev/null 2>&1; then
    log_error "镜像 ${IMAGE_NAME}:${IMAGE_TAG} 不存在, 去掉 --no-build 重新执行"
    exit 1
  fi

  docker stop "$CONTAINER_NAME" >/dev/null 2>&1 || true
  docker rm "$CONTAINER_NAME" >/dev/null 2>&1 || true

  log_info "启动容器 ${CONTAINER_NAME}, 端口 127.0.0.1:${port}"
  docker run --name "$CONTAINER_NAME" --restart=always \
    -v /etc/localtime:/etc/localtime:ro \
    -v "${ROOT_DIR}/.env:/usr/local/app/.env:ro" \
    -v "${ROOT_DIR}/.data:/usr/local/app/.data" \
    -e PROJECT_PATH=/usr/local/app \
    -e SMART_TRADER_API_HOST=0.0.0.0 \
    -e "SMART_TRADER_API_PORT=${port}" \
    -p "127.0.0.1:${port}:${port}" \
    -d "${IMAGE_NAME}:${IMAGE_TAG}" >/dev/null

  log_info "已启动: http://127.0.0.1:${port} (查看日志: docker logs -f ${CONTAINER_NAME})"
  docker ps --filter "name=${CONTAINER_NAME}" --format '  {{.Status}}  {{.Ports}}'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dev) MODE="dev" ;;
    --prod) MODE="prod" ;;
    --docker) MODE="docker" ;;
    --no-build) BUILD_IMAGE=0 ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      log_error "未知参数: $1"
      usage >&2
      exit 2
      ;;
  esac
  shift
done

case "$MODE" in
  dev) run_dev ;;
  prod) run_prod ;;
  docker) run_docker ;;
esac
