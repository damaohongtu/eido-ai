#!/usr/bin/env bash
# =============================================================================
# appctl.sh —— eido-gateway / cas-server / 用户沙盒的统一启停管理
#
# 脚本不读取、不写入、也不内置任何业务配置：端口、镜像、认证、出网白名单、
# 子网等全部由 compose 读取 .env 决定。脚本只负责指定 .env 路径，并管理
# 容器生命周期与用户沙盒回收。
#
# 指定 .env（默认 docker/.env）：
#   ./appctl.sh --env-file /srv/eido/runtime.env restart gateway
#   ENV_FILE=/srv/eido/runtime.env ./appctl.sh status
#
# 用法：
#   ./appctl.sh [--env-file PATH] start   [all|gateway|cas]...
#   ./appctl.sh [--env-file PATH] stop    [all|gateway|cas]...
#   ./appctl.sh [--env-file PATH] restart [all|gateway|cas]...
#   ./appctl.sh [--env-file PATH] status
#   ./appctl.sh [--env-file PATH] sandboxes
#   ./appctl.sh [--env-file PATH] config      # 打印 compose 解析后的配置
#   ./appctl.sh [--env-file PATH] logs [gateway|cas|all]
#
# 行为说明：
#   - stop / restart gateway 会自动停止并删除全部用户沙盒容器及其每用户网络，
#     用户数据卷保留；下次使用时由 gateway 自动重建。
#   - restart gateway：只重建 gateway，不动 cas 与 eido-net。
#   - restart cas：只重建 cas，不动 gateway、沙盒与网络。
#   - restart all（等价于 restart）：compose down 后重建 gateway、cas，
#     eido-net 一并重建，因此修改任何网络相关配置（含 EIDO_GATEWAY_NET_SUBNET）
#     后用它可以生效。
#   - 修改 EIDO_USER_EGRESS_ALLOWLIST / EIDO_USER_NET_SUBNET_POOL /
#     EIDO_USER_NET_SUBNET_SIZE 后用 restart gateway 生效。
# =============================================================================
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"
ROOT="$(pwd)"

# 编排参数（与业务配置无关，可按部署环境覆盖）
PROJECT_NAME="${PROJECT_NAME:-eido}"
COMPOSE_FILE="${COMPOSE_FILE:-$ROOT/docker/docker-compose.yml}"
ENV_FILE="${ENV_FILE:-$ROOT/docker/.env}"
NET_NAME="${EIDO_NET:-eido-net}"
SANDBOX_STOP_TIMEOUT="${SANDBOX_STOP_TIMEOUT:-30}"

# compose 中固定的容器名
GATEWAY_CONTAINER="eido-gateway"
CAS_CONTAINER="cas-server"

log()  { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[警告]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[错误]\033[0m %s\n' "$*" >&2; exit 1; }

usage() {
  awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"
}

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

require_env_file() {
  [[ -f "$ENV_FILE" ]] \
    || die "未找到 .env：$ENV_FILE（请从 docker/.env.example 复制并填写，或用 --env-file 指定）"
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

# 强制删除网络：先断开所有残留端点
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

# 删除所有每用户网络（出网白名单 / 子网池变更需重建网络才生效）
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

# 等待容器就绪：有 healthcheck 等 healthy，否则等 running
wait_container() {
  local name="$1" timeout="${2:-120}" elapsed=0 state
  while (( elapsed < timeout )); do
    state="$(docker inspect "$name" \
      --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' \
      2>/dev/null || true)"
    case "$state" in
      healthy|running)
        log "${name} 已启动（${state}）"
        return 0
        ;;
      unhealthy|exited|dead)
        warn "${name} 状态异常：${state}，请查看：./appctl.sh logs"
        return 1
        ;;
    esac
    sleep 2
    elapsed=$((elapsed + 2))
  done
  warn "${name} 在 ${timeout}s 内未就绪，请查看：./appctl.sh logs"
  return 1
}

# ---------------------------------------------------------------- #
#  服务选择                                                          #
# ---------------------------------------------------------------- #

SERVICES=()

parse_services() {
  local arg
  SERVICES=()
  for arg in "$@"; do
    case "$arg" in
      all) SERVICES=(all); return 0 ;;
      gateway|eido-gateway|eido) SERVICES+=("gateway") ;;
      cas|cas-server) SERVICES+=("cas") ;;
      *) die "未知服务：$arg（可选：all、gateway、cas）" ;;
    esac
  done
  ((${#SERVICES[@]})) || SERVICES=(all)
}

want_service() {
  local s
  for s in "${SERVICES[@]}"; do
    [[ "$s" == "all" || "$s" == "$1" ]] && return 0
  done
  return 1
}

is_all() {
  [[ "${SERVICES[0]}" == "all" ]]
}

print_hints() {
  echo
  log "查看状态：./appctl.sh status    查看日志：./appctl.sh logs"
}

# ---------------------------------------------------------------- #
#  启停                                                              #
# ---------------------------------------------------------------- #

start() {
  require_docker
  require_env_file

  if is_all; then
    log "启动 eido-gateway 与 cas-server"
    compose up -d
    wait_container "$GATEWAY_CONTAINER" 120 || true
    wait_container "$CAS_CONTAINER" 240 || true
  else
    if want_service gateway; then
      log "启动 eido-gateway"
      compose up -d --no-deps eido-gateway
      wait_container "$GATEWAY_CONTAINER" 120 || true
    fi
    if want_service cas; then
      log "启动 cas-server"
      compose up -d --no-deps cas
      wait_container "$CAS_CONTAINER" 240 || true
    fi
  fi

  print_hints
}

stop() {
  require_docker
  require_env_file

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
  require_env_file

  # 只重启 cas：不影响 gateway、沙盒与网络
  if ! want_service gateway; then
    log "重建 cas-server"
    compose up -d --no-deps --force-recreate cas
    wait_container "$CAS_CONTAINER" 240 || true
    return
  fi

  # 全量重启：down 会删除 eido-net，确保网络相关配置（子网等）一并生效
  if is_all; then
    log "全量重建 eido-gateway、cas-server 与 ${NET_NAME}"
    compose down >/dev/null 2>&1 || true
    remove_network_force "$NET_NAME"
    cleanup_sandboxes
    cleanup_user_networks
    compose up -d
    wait_container "$GATEWAY_CONTAINER" 120 || true
    wait_container "$CAS_CONTAINER" 240 || true
    print_hints
    return
  fi

  # 只重启 gateway：先停 gateway，再清理沙盒容器与网络，不动 cas
  log "停止 eido-gateway"
  compose stop eido-gateway >/dev/null 2>&1 || true
  cleanup_sandboxes
  cleanup_user_networks

  log "重建 eido-gateway"
  compose up -d --no-deps --force-recreate eido-gateway
  wait_container "$GATEWAY_CONTAINER" 120 || true

  print_hints
}

# ---------------------------------------------------------------- #
#  查看                                                              #
# ---------------------------------------------------------------- #

# 列出用户沙盒（docker ps 不支持位置参数，按 inspect 逐个输出）
print_user_containers() {
  local ids id
  ids="$(user_container_ids)"
  if [[ -z "$ids" ]]; then
    echo "  （无）"
    return 0
  fi
  printf '  %-40s %-14s %s\n' NAME STATUS IMAGE
  for id in $ids; do
    docker inspect "$id" \
      --format '{{.Name}}|{{.State.Status}}|{{.Config.Image}}' 2>/dev/null \
      | sed 's#^/##' \
      | awk -F'|' '{ printf "  %-40s %-14s %s\n", $1, $2, $3 }'
  done
}

status() {
  require_env_file
  if ! docker info >/dev/null 2>&1; then
    warn "无法访问 Docker daemon，无法显示状态"
    return 1
  fi

  log "服务容器"
  compose ps eido-gateway cas || true

  echo
  log "用户沙盒"
  print_user_containers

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
  print_user_containers
}

logs() {
  require_env_file
  local service="${1:-gateway}"
  case "$service" in
    gateway|eido-gateway) service="eido-gateway" ;;
    cas|cas-server) service="cas" ;;
    all) compose logs -f --tail=200; return ;;
    *) die "未知服务：${1}（可选：gateway、cas、all）" ;;
  esac
  compose logs -f --tail=200 "$service"
}

# 打印 compose 依据 .env 解析后的最终配置
show_config() {
  require_env_file
  compose config
}

# ---------------------------------------------------------------- #
#  入口                                                              #
# ---------------------------------------------------------------- #

while [[ $# -gt 0 ]]; do
  case "$1" in
    -e|--env-file)
      [[ -n "${2:-}" ]] || die "--env-file 需要路径"
      ENV_FILE="$2"
      shift 2
      ;;
    --env-file=*)
      ENV_FILE="${1#*=}"
      shift
      ;;
    -h|--help|help)
      usage
      exit 0
      ;;
    --)
      shift
      break
      ;;
    -*)
      die "未知选项：$1"
      ;;
    *)
      break
      ;;
  esac
done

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
  *)
    die "未知命令：${cmd}（可选：start、stop、restart、status、sandboxes、config、logs）"
    ;;
esac
