#!/usr/bin/env bash
# =============================================================================
# appctl.sh —— 启动 / 停止 eido-gateway 与 cas-server
#
# 宿主机端口（可通过 GATEWAY_PORT / CAS_PORT 覆盖）：
#   eido-gateway : 60088  ->  容器 80
#   cas-server   : 60086  ->  容器 8080
#
# 迁移到新服务器时，只需要修改下面的 HOST_IP 这一行；也可以临时覆盖：
#   HOST_IP=10.0.0.12 ./appctl.sh
#
# 用法：
#   ./appctl.sh                 # 启动（默认）
#   ./appctl.sh start
#   ./appctl.sh stop
#   ./appctl.sh restart
#   ./appctl.sh status
#   ./appctl.sh config          # 只生成/刷新 docker/.env，不启动容器
#   ./appctl.sh logs [eido-gateway|cas]
# =============================================================================
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"
ROOT="$(pwd)"

# ==================== 迁移到新服务器时，只需要改这一行 ====================
HOST_IP="${HOST_IP:-192.168.43.243}"
# ========================================================================

GATEWAY_PORT="${GATEWAY_PORT:-60088}"
CAS_PORT="${CAS_PORT:-60086}"

# ============ 本地已有镜像（重新构建镜像后只改这里的 tag）============
GATEWAY_IMAGE="${EIDO_GATEWAY_IMAGE:-damaohongtu/eido-gateway:beta-20261201}"
USER_IMAGE="${EIDO_USER_IMAGE:-damaohongtu/eido-user:beta-20261201}"
CAS_IMAGE="${CAS_IMAGE:-apereo/cas:6.6.10}"
# 独立 compose 项目名，避免与同名目录下的其它 compose 项目（如 Dify）互相影响
PROJECT_NAME="${PROJECT_NAME:-eido}"
# ===================================================================

ENV_FILE="${ENV_FILE:-$ROOT/docker/.env}"
COMPOSE_FILE="${COMPOSE_FILE:-$ROOT/docker/docker-compose.yml}"

GATEWAY_PUBLIC_URL="http://${HOST_IP}:${GATEWAY_PORT}"
CAS_PUBLIC_URL="http://${HOST_IP}:${CAS_PORT}/cas/"

log()  { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[警告]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[错误]\033[0m %s\n' "$*" >&2; exit 1; }

# 兼容 docker compose 插件与独立版 docker-compose
run_compose() {
  if docker compose version >/dev/null 2>&1; then
    docker compose "$@"
  elif command -v docker-compose >/dev/null 2>&1; then
    docker-compose "$@"
  else
    die "未找到 docker compose 或 docker-compose，请先安装 Docker Compose"
  fi
}

compose() {
  run_compose --env-file "$ENV_FILE" -p "$PROJECT_NAME" -f "$COMPOSE_FILE" \
    --profile sandbox --profile cas "$@"
}

ensure_env_file() {
  if [[ -f "$ENV_FILE" ]]; then
    return
  fi
  local example="$ROOT/docker/.env.example"
  [[ -f "$example" ]] || die "缺少 $ENV_FILE，且未找到 $example"
  install -m 600 "$example" "$ENV_FILE"
  log "已根据 docker/.env.example 生成 $ENV_FILE（模型 Key 请在该文件中填写）"
}

get_env() {
  sed -nE "s/^[[:space:]]*$1=(.*)$/\1/p" "$ENV_FILE" | tail -n 1
}

# 覆盖或追加一个配置项，保留其它已有配置
set_env() {
  local key="$1" value="$2" tmp
  tmp="$(mktemp)"
  grep -vE "^[[:space:]]*#?[[:space:]]*${key}=" "$ENV_FILE" >"$tmp" || true
  printf '%s=%s\n' "$key" "$value" >>"$tmp"
  mv "$tmp" "$ENV_FILE"
}

gen_secret() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 32
  else
    head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n'
  fi
}

# 展开 ~；若配置来自另一台机器（旧绝对路径不存在），回退到当前用户 HOME 下的默认目录
resolve_dir() {
  local key="$1" default_dir="$2" value parent
  value="$(get_env "$key")"
  value="${value/#\~/$HOME}"
  if [[ -z "$value" ]]; then
    value="$default_dir"
  else
    case "$value" in
      /*)
        parent="${value%/*}"
        [[ -d "$parent" ]] || value="$default_dir"
        ;;
    esac
  fi
  set_env "$key" "$value"
}

# 所有对外地址都由 HOST_IP + 端口推导，迁移时无需改动其它配置
configure_env() {
  ensure_env_file

  set_env EIDO_PORT "$GATEWAY_PORT"
  set_env CAS_PORT "$CAS_PORT"
  # 让直接执行 docker-compose -f docker/docker-compose.yml up -d 也能落到这两个服务
  set_env COMPOSE_PROFILES "sandbox,cas"
  set_env AUTH_DISABLED "False"
  set_env CAS_SERVER_URL "$CAS_PUBLIC_URL"
  # 浏览器走 HOST_IP:60086，gateway 容器内走 eido-net 的 cas-server:8080
  set_env CAS_INTERNAL_URL "http://cas-server:8080/cas/"
  set_env CAS_SERVICE_URL "${GATEWAY_PUBLIC_URL}/ai-eido/api/v1/auth/callback"
  set_env FRONTEND_URL "${GATEWAY_PUBLIC_URL}/ai-eido/"

  # 只在首次缺失时生成，避免每次重启导致登录态失效
  [[ -n "$(get_env EIDO_GATEWAY_SECRET)" ]] || set_env EIDO_GATEWAY_SECRET "$(gen_secret)"
  [[ -n "$(get_env SESSION_SECRET_KEY)" ]] || set_env SESSION_SECRET_KEY "$(gen_secret)"

  # 使用本地已有镜像（compose 已设 pull_policy: never，不会联网拉取）
  set_env EIDO_GATEWAY_IMAGE "$GATEWAY_IMAGE"
  set_env EIDO_USER_IMAGE "$USER_IMAGE"
  set_env CAS_IMAGE "$CAS_IMAGE"

  resolve_dir CLAUDE_DIR "$HOME/.claude"
  resolve_dir LOG_DIR "$HOME/eido-logs"
  local log_dir
  log_dir="$(get_env LOG_DIR)"
  mkdir -p "$log_dir/gateway" "$log_dir/nginx" 2>/dev/null || true
}

check_images() {
  if ! docker info >/dev/null 2>&1; then
    warn "无法访问 Docker daemon（无权限或未启动），跳过本地镜像检查"
    return 0
  fi

  local image
  for image in "$GATEWAY_IMAGE" "$USER_IMAGE" "$CAS_IMAGE"; do
    if docker image inspect "$image" >/dev/null 2>&1; then
      log "使用本地镜像：$image"
    else
      warn "本地未找到镜像 $image；pull_policy=never 不会自动拉取，请先 docker load 或构建"
    fi
  done
}

wait_http() {
  local name="$1" url="$2" timeout="${3:-120}" elapsed=0
  if ! command -v curl >/dev/null 2>&1; then
    warn "未安装 curl，跳过 ${name} 就绪检查"
    return 0
  fi
  log "等待 ${name} 就绪：${url}"
  while (( elapsed < timeout )); do
    if curl -fsS -o /dev/null --max-time 5 "$url" 2>/dev/null; then
      log "${name} 已就绪"
      return 0
    fi
    sleep 3
    elapsed=$((elapsed + 3))
  done
  warn "${name} 在 ${timeout}s 内未就绪，请查看日志：./appctl.sh logs"
  return 1
}

start() {
  configure_env
  check_images

  log "启动 eido-gateway(宿主机 ${GATEWAY_PORT}) 与 cas-server(宿主机 ${CAS_PORT})"
  compose up -d eido-gateway cas

  wait_http "eido-gateway" "http://127.0.0.1:${GATEWAY_PORT}/ai-eido/health" 120 || true
  wait_http "cas-server" "http://127.0.0.1:${CAS_PORT}/cas/login" 240 || true

  echo
  log "前端地址：${GATEWAY_PUBLIC_URL}/ai-eido/"
  log "健康检查：${GATEWAY_PUBLIC_URL}/ai-eido/health"
  log "CAS 地址：${CAS_PUBLIC_URL}"
  log "CAS 测试账号：casuser/Mellon、test1/123456、admin/admin123"
  log "查看状态：./appctl.sh status    查看日志：./appctl.sh logs"
}

stop() {
  ensure_env_file
  log "停止 eido-gateway 与 cas-server"
  compose stop eido-gateway cas
}

status() {
  ensure_env_file
  compose ps eido-gateway cas
}

logs() {
  ensure_env_file
  local service="${1:-eido-gateway}"
  case "$service" in
    eido-gateway) ;;
    cas|cas-server) service="cas" ;;
    *) die "未知服务：$1（可选：eido-gateway、cas）" ;;
  esac
  compose logs -f --tail=200 "$service"
}

show_config() {
  configure_env
  log "配置已写入 ${ENV_FILE}"
  grep -E '^(EIDO_PORT|CAS_PORT|COMPOSE_PROFILES|EIDO_GATEWAY_IMAGE|EIDO_USER_IMAGE|CAS_IMAGE|AUTH_DISABLED|CAS_SERVER_URL|CAS_INTERNAL_URL|CAS_SERVICE_URL|FRONTEND_URL|CLAUDE_DIR|LOG_DIR)=' "$ENV_FILE"
  echo
  warn "模型 Key（ANTHROPIC_API_KEY / GLM_API_KEY / DEEPSEEK_* 等）请在该文件中填写"
}

case "${1:-start}" in
  start)   start ;;
  stop)    stop ;;
  restart) stop; start ;;
  status)  status ;;
  config)  show_config ;;
  logs)    logs "${2:-eido-gateway}" ;;
  -h|--help|help)
    sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
    ;;
  *) die "未知命令：$1（可选：start、stop、restart、status、config、logs）" ;;
esac
