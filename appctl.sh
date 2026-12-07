#!/usr/bin/env bash
# =============================================================================
# appctl.sh —— eido-gateway / cas-server / 用户沙盒的统一启停管理
#
# 宿主机端口（可通过 GATEWAY_PORT / CAS_PORT 覆盖）：
#   eido-gateway : 60088  ->  容器 80
#   cas-server   : 60086  ->  容器 8080
#
# 迁移到新服务器时，只需要修改下面的 HOST_IP 这一行；也可以临时覆盖：
#   HOST_IP=10.0.0.12 ./appctl.sh
#
# 用法：
#   ./appctl.sh                         # 启动（等同于 start all）
#   ./appctl.sh start   [all|gateway|cas]...
#   ./appctl.sh stop    [all|gateway|cas]...
#   ./appctl.sh restart [all|gateway|cas]...
#   ./appctl.sh status                  # 容器状态 + 用户沙盒 + 网络子网
#   ./appctl.sh sandboxes               # 只列出用户沙盒容器
#   ./appctl.sh config                  # 只生成/刷新 docker/.env，不启动容器
#   ./appctl.sh logs    [gateway|cas|all]
#
# 行为说明：
#   - stop/restart gateway 会自动停止并删除全部用户沙盒容器及其独立网络，
#     用户数据卷保留；下次使用该用户时 gateway 会自动重建沙盒。
#   - restart gateway 时若 docker/.env 中 EIDO_GATEWAY_NET_SUBNET 与现有 eido-net
#     不一致，会自动重建 eido-net（cas-server 会一并重建）。
#   - 修改 EIDO_USER_EGRESS_ALLOWLIST / EIDO_USER_NET_SUBNET_POOL /
#     EIDO_USER_NET_SUBNET_SIZE 后执行 `./appctl.sh restart gateway` 即生效。
#   - restart cas 只重建 cas-server，不动 gateway 与用户沙盒。
# =============================================================================
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"
ROOT="$(pwd)"

# ==================== 迁移到新服务器时，只需要改这一行 ====================
HOST_IP="${HOST_IP:-127.0.0.1}"
# ========================================================================

GATEWAY_PORT="${GATEWAY_PORT:-60088}"
CAS_PORT="${CAS_PORT:-60086}"

# 独立 compose 项目名，避免与同名目录下的其它 compose 项目互相影响
PROJECT_NAME="${PROJECT_NAME:-eido}"

ENV_FILE="${ENV_FILE:-$ROOT/docker/.env}"
COMPOSE_FILE="${COMPOSE_FILE:-$ROOT/docker/docker-compose.yml}"

# gateway 网络名（compose 中 eido-net 固定 name，不随项目名前缀变化）
NET_NAME="${EIDO_NET:-eido-net}"

# 停止用户沙盒容器的超时（秒）
SANDBOX_STOP_TIMEOUT="${SANDBOX_STOP_TIMEOUT:-30}"

GATEWAY_PUBLIC_URL="http://${HOST_IP}:${GATEWAY_PORT}"
CAS_PUBLIC_URL="http://${HOST_IP}:${CAS_PORT}/cas/"

# 由 configure_env 解析后的实际镜像；check_images 使用
GATEWAY_IMAGE=""
USER_IMAGE=""
CAS_IMAGE=""

# ensure_gateway_network 置位：eido-net 是否被重建
NET_RECREATED=0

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

require_docker() {
  command -v docker >/dev/null 2>&1 || die "未找到 docker 命令"
  docker info >/dev/null 2>&1 || die "无法访问 Docker daemon（请检查权限或 daemon 状态）"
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

has_env_key() {
  grep -qE "^[[:space:]]*$1=" "$ENV_FILE"
}

# 覆盖或追加一个配置项，保留其它已有配置
set_env() {
  local key="$1" value="$2" tmp
  tmp="$(mktemp)"
  grep -vE "^[[:space:]]*#?[[:space:]]*${key}=" "$ENV_FILE" >"$tmp" || true
  printf '%s=%s\n' "$key" "$value" >>"$tmp"
  mv "$tmp" "$ENV_FILE"
}

# 仅在 key 完全缺失时写入默认值；已有值（包括显式留空）保持不变
ensure_env_default() {
  local key="$1" value="$2"
  if ! has_env_key "$key"; then
    set_env "$key" "$value"
  fi
}

# 镜像 tag 优先级：环境变量 > .env 现有值 > 内置默认
resolve_image() {
  local from_env="${1:-}" key="$2" default="$3" value
  value="$from_env"
  [[ -n "$value" ]] || value="$(get_env "$key")"
  [[ -n "$value" ]] || value="$default"
  printf '%s' "$value"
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
  GATEWAY_IMAGE="$(resolve_image "${EIDO_GATEWAY_IMAGE:-}" EIDO_GATEWAY_IMAGE damaohongtu/eido-gateway:beta-20261207-4)"
  USER_IMAGE="$(resolve_image "${EIDO_USER_IMAGE:-}" EIDO_USER_IMAGE damaohongtu/eido-user:beta-20261207-4)"
  CAS_IMAGE="$(resolve_image "${CAS_IMAGE:-}" CAS_IMAGE apereo/cas:6.6.10)"
  set_env EIDO_GATEWAY_IMAGE "$GATEWAY_IMAGE"
  set_env EIDO_USER_IMAGE "$USER_IMAGE"
  set_env CAS_IMAGE "$CAS_IMAGE"

  # 固定子网配置：只补默认值，不覆盖已有配置（显式留空表示回退 Docker 默认池）
  ensure_env_default EIDO_GATEWAY_NET_SUBNET "$(resolve_image "${EIDO_GATEWAY_NET_SUBNET:-}" EIDO_GATEWAY_NET_SUBNET 10.211.0.0/24)"
  ensure_env_default EIDO_USER_NET_SUBNET_POOL "$(resolve_image "${EIDO_USER_NET_SUBNET_POOL:-}" EIDO_USER_NET_SUBNET_POOL 10.212.0.0/16)"
  ensure_env_default EIDO_USER_NET_SUBNET_SIZE "$(resolve_image "${EIDO_USER_NET_SUBNET_SIZE:-}" EIDO_USER_NET_SUBNET_SIZE 24)"

  resolve_dir CLAUDE_DIR "$HOME/.claude"
  resolve_dir LOG_DIR "$HOME/eido-logs"
  local log_dir
  log_dir="$(get_env LOG_DIR)"
  mkdir -p "$log_dir/gateway" "$log_dir/nginx" 2>/dev/null || true
}

check_images() {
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

# ---------------------------------------------------------------- #
#  用户沙盒与网络                                                    #
# ---------------------------------------------------------------- #

# 用户容器：新版本带 label；同时兼容旧版仅靠命名 eido-user-* 的容器
user_container_ids() {
  {
    docker ps -aq --filter "label=io.eido.role=user-sandbox" || true
    docker ps -aq --filter "name=^eido-user-" || true
  } | sort -u
}

# 每用户网络：label 为准，名称前缀兜底
user_network_names() {
  {
    docker network ls --format '{{.Name}}' --filter "label=io.eido.role=user-network" || true
    docker network ls --format '{{.Name}}' | grep -E "^${NET_NAME}-user-" || true
  } | sort -u
}

network_subnets() {
  docker network inspect "$1" --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' 2>/dev/null \
    | xargs 2>/dev/null || true
}

# 强制删除网络：先断开所有残留端点（仅用于 eido 自有的每用户网络 / 已 down 的 eido-net）
remove_network_force() {
  local net="$1" c
  docker network inspect "$net" >/dev/null 2>&1 || return 0
  for c in $(docker network inspect "$net" --format '{{range .Containers}}{{.Name}} {{end}}'); do
    warn "从网络 ${net} 断开残留容器 ${c}"
    docker network disconnect -f "$net" "$c" >/dev/null 2>&1 || true
  done
  if ! docker network rm "$net" >/dev/null 2>&1; then
    warn "删除网络失败：$net（可手动检查 docker network inspect $net）"
  fi
}

# 停止并删除所有用户沙盒容器；数据卷（io.eido.user_id 标记）保留
cleanup_sandboxes() {
  local ids
  ids="$(user_container_ids)"
  if [[ -z "$ids" ]]; then
    log "没有用户沙盒需要回收"
    return 0
  fi
  log "停止用户沙盒（超时 ${SANDBOX_STOP_TIMEOUT}s，数据卷保留）"
  # shellcheck disable=SC2086
  docker stop -t "$SANDBOX_STOP_TIMEOUT" $ids >/dev/null 2>&1 || true
  # shellcheck disable=SC2086
  docker rm $ids >/dev/null 2>&1 || true
  log "用户沙盒已回收"
}

# 删除所有每用户网络。出网白名单 / 子网池变更只有重建网络才会生效，
# 所以 stop / restart gateway 都会调用这里。
cleanup_user_networks() {
  local names net
  names="$(user_network_names)"
  if [[ -z "$names" ]]; then
    return 0
  fi
  for net in $names; do
    log "删除用户网络：${net}"
    remove_network_force "$net"
  done
}

# eido-net 子网与配置不一致时重建（Docker/Compose 不会自动迁移已存在网络的子网）
ensure_gateway_network() {
  NET_RECREATED=0
  local desired current
  desired="$(get_env EIDO_GATEWAY_NET_SUBNET)"
  desired="${desired:-10.211.0.0/24}"
  current="$(network_subnets "$NET_NAME")"
  if [[ -z "$current" ]]; then
    return 0
  fi
  if [[ "$current" != "$desired" ]]; then
    warn "${NET_NAME} 现有子网 ${current}，配置为 ${desired}；重建网络（cas-server 会一并重建）"
    compose down >/dev/null 2>&1 || true
    remove_network_force "$NET_NAME"
    NET_RECREATED=1
  fi
  return 0
}

# ---------------------------------------------------------------- #
#  服务选择                                                          #
# ---------------------------------------------------------------- #

# 由命令参数生成 SERVICES 数组（all|gateway|cas）
SERVICES=()
parse_services() {
  local arg normalized
  SERVICES=()
  for arg in "$@"; do
    case "$arg" in
      all) normalized="all" ;;
      gateway|eido-gateway|eido) normalized="gateway" ;;
      cas|cas-server) normalized="cas" ;;
      *) die "未知服务：$arg（可选：all、gateway、cas）" ;;
    esac
    SERVICES+=("$normalized")
  done
  ((${#SERVICES[@]})) || SERVICES=(all)
  # all 与具体服务混写时，等价于 all
  for arg in "${SERVICES[@]}"; do
    if [[ "$arg" == "all" ]]; then
      SERVICES=(all)
      return 0
    fi
  done
}

want_service() {
  local s
  for s in "${SERVICES[@]}"; do
    [[ "$s" == "all" || "$s" == "$1" ]] && return 0
  done
  return 1
}

print_hints() {
  echo
  log "前端地址：${GATEWAY_PUBLIC_URL}/ai-eido/"
  log "健康检查：${GATEWAY_PUBLIC_URL}/ai-eido/health"
  log "CAS 地址：${CAS_PUBLIC_URL}"
  log "CAS 测试账号：casuser/Mellon、test1/123456、admin/admin123"
  log "查看状态：./appctl.sh status    查看日志：./appctl.sh logs"
}

# ---------------------------------------------------------------- #
#  启停                                                              #
# ---------------------------------------------------------------- #

start() {
  require_docker
  configure_env
  check_images

  ensure_gateway_network
  if (( NET_RECREATED )); then
    log "启动 eido-gateway 与 cas-server（eido-net 已重建）"
    compose up -d eido-gateway cas
    wait_http "eido-gateway" "http://127.0.0.1:${GATEWAY_PORT}/ai-eido/health" 120 || true
    wait_http "cas-server" "http://127.0.0.1:${CAS_PORT}/cas/login" 240 || true
  else
    if want_service gateway; then
      log "启动 eido-gateway（宿主机 ${GATEWAY_PORT}）"
      compose up -d --no-deps eido-gateway
      wait_http "eido-gateway" "http://127.0.0.1:${GATEWAY_PORT}/ai-eido/health" 120 || true
    fi
    if want_service cas; then
      log "启动 cas-server（宿主机 ${CAS_PORT}）"
      compose up -d --no-deps cas
      wait_http "cas-server" "http://127.0.0.1:${CAS_PORT}/cas/login" 240 || true
    fi
  fi

  print_hints
}

stop() {
  require_docker
  ensure_env_file

  if want_service gateway; then
    # 先停 gateway，避免它继续拉起沙盒
    log "停止 eido-gateway"
    compose stop eido-gateway >/dev/null 2>&1 || true
    cleanup_sandboxes
    # 出网白名单 / 子网池变更需要重建网络，stop 时一并清掉
    cleanup_user_networks
  fi
  if want_service cas; then
    log "停止 cas-server"
    compose stop cas >/dev/null 2>&1 || true
  fi
  log "已停止"
}

restart() {
  require_docker
  configure_env
  check_images

  # 只重启 cas：不影响 gateway 与用户沙盒
  if ! want_service gateway; then
    log "重建 cas-server（不影响 eido-gateway 与用户沙盒）"
    compose up -d --no-deps --force-recreate cas
    wait_http "cas-server" "http://127.0.0.1:${CAS_PORT}/cas/login" 240 || true
    return
  fi

  # gateway（或全部）：先停 gateway，再清理沙盒容器与网络，最后按新配置启动
  log "停止 eido-gateway"
  compose stop eido-gateway >/dev/null 2>&1 || true
  cleanup_sandboxes
  cleanup_user_networks

  ensure_gateway_network
  if (( NET_RECREATED )); then
    log "启动 eido-gateway 与 cas-server（eido-net 已重建）"
    compose up -d eido-gateway cas
    wait_http "eido-gateway" "http://127.0.0.1:${GATEWAY_PORT}/ai-eido/health" 120 || true
    wait_http "cas-server" "http://127.0.0.1:${CAS_PORT}/cas/login" 240 || true
  else
    log "重建 eido-gateway（宿主机 ${GATEWAY_PORT}）"
    compose up -d --no-deps --force-recreate eido-gateway
    wait_http "eido-gateway" "http://127.0.0.1:${GATEWAY_PORT}/ai-eido/health" 120 || true
    if want_service cas; then
      log "重建 cas-server（宿主机 ${CAS_PORT}）"
      compose up -d --no-deps --force-recreate cas
      wait_http "cas-server" "http://127.0.0.1:${CAS_PORT}/cas/login" 240 || true
    fi
  fi

  print_hints
}

# ---------------------------------------------------------------- #
#  查看                                                              #
# ---------------------------------------------------------------- #

status() {
  ensure_env_file
  if ! docker info >/dev/null 2>&1; then
    warn "无法访问 Docker daemon，无法显示状态"
    return 1
  fi

  log "服务容器"
  compose ps eido-gateway cas || true

  echo
  log "用户沙盒"
  local ids
  ids="$(user_container_ids)"
  if [[ -z "$ids" ]]; then
    echo "  （无）"
  else
    # shellcheck disable=SC2086
    docker ps -a --format 'table {{.Names}}\t{{.Status}}\t{{.Image}}' $ids
  fi

  echo
  log "网络"
  local net internal
  for net in "$NET_NAME" $(user_network_names); do
    docker network inspect "$net" >/dev/null 2>&1 || continue
    internal="$(docker network inspect "$net" --format '{{.Internal}}' 2>/dev/null || echo '?')"
    printf '  %-48s subnet=%-24s internal=%s\n' "$net" "$(network_subnets "$net")" "$internal"
  done
}

sandboxes() {
  require_docker
  local ids
  ids="$(user_container_ids)"
  if [[ -z "$ids" ]]; then
    log "没有用户沙盒容器"
    return 0
  fi
  # shellcheck disable=SC2086
  docker ps -a --format 'table {{.Names}}\t{{.Status}}\t{{.Image}}' $ids
}

logs() {
  ensure_env_file
  local service="${1:-gateway}"
  case "$service" in
    gateway|eido-gateway) service="eido-gateway" ;;
    cas|cas-server) service="cas" ;;
    all) compose logs -f --tail=200; return ;;
    *) die "未知服务：${1}（可选：gateway、cas、all）" ;;
  esac
  compose logs -f --tail=200 "$service"
}

show_config() {
  configure_env
  log "配置已写入 ${ENV_FILE}"
  grep -E '^(EIDO_PORT|CAS_PORT|COMPOSE_PROFILES|EIDO_GATEWAY_IMAGE|EIDO_USER_IMAGE|CAS_IMAGE|AUTH_DISABLED|CAS_SERVER_URL|CAS_INTERNAL_URL|CAS_SERVICE_URL|FRONTEND_URL|EIDO_USER_EGRESS_ALLOWLIST|EIDO_GATEWAY_NET_SUBNET|EIDO_USER_NET_SUBNET_POOL|EIDO_USER_NET_SUBNET_SIZE|CLAUDE_DIR|LOG_DIR)=' "$ENV_FILE"
  echo
  warn "模型 Key（ANTHROPIC_API_KEY / GLM_API_KEY / DEEPSEEK_* 等）请在该文件中填写"
}

usage() {
  awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"
}

cmd="${1:-start}"
shift || true

case "$cmd" in
  start)
    parse_services "$@"
    start
    ;;
  stop)
    parse_services "$@"
    stop
    ;;
  restart)
    parse_services "$@"
    restart
    ;;
  status)
    status
    ;;
  sandboxes)
    sandboxes
    ;;
  config)
    show_config
    ;;
  logs)
    logs "${1:-gateway}"
    ;;
  -h|--help|help)
    usage
    ;;
  *)
    die "未知命令：${cmd}（可选：start、stop、restart、status、sandboxes、config、logs）"
    ;;
esac
