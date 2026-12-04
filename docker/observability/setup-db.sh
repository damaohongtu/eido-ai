#!/usr/bin/env bash
# LiteLLM 复用 langfuse 的 postgres 实例，但需要单独的 litellm 库。
# 首次启动 observability 栈后执行一次即可（幂等）。
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

COMPOSE=(docker-compose -p observability -f docker-compose.yml)

if "${COMPOSE[@]}" exec -T postgres psql -U postgres -tAc \
    "SELECT 1 FROM pg_database WHERE datname='litellm'" | grep -q 1; then
  echo "database exists: litellm"
else
  "${COMPOSE[@]}" exec -T postgres psql -U postgres -c "CREATE DATABASE litellm"
  echo "created database: litellm"
fi
