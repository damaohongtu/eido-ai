# Provider 接入与沙盒部署指南

本文面向自建/私有化部署场景，说明如何把 Eido 接入模型 provider（Anthropic 兼容端点或
LiteLLM 聚合网关），并在 Docker 沙盒多用户模式下配合出网白名单运行。

对应镜像：`damaohongtu/eido-gateway` / `damaohongtu/eido-user`（本文以 `beta-20261204` 为例）。
网络白名单能力从该版本开始提供。

---

## 部署拓扑

```
浏览器 ──► eido-gateway（nginx + FastAPI，宿主机 80/60088）
             │  1) /ai-eido/api/v1/provider/... 模型 relay
             │  2) 每个用户的 egress 正向代理 :8888（白名单）
             ▼
         eido-net-user-<user>（internal=true，禁止直连外网）
             │
             ▼
         eido-user-<user>（每用户容器，http_proxy 指向 gateway:8888）
             │
             ▼  经 relay（no_proxy 直连）
         上游 provider（Anthropic API / DeepSeek / LiteLLM / ...）
```

关键约束：

- user 容器不直接访问模型上游，也不直接访问外网；模型请求由 gateway 的 relay 转发。
- 其余出网流量（agent 内的 curl、MCP HTTP 调用等）只能经 gateway 的 egress 代理，
  命中白名单才放行，否则返回 `403 Forbidden` + `X-Eido-Egress-Denied: 1`。
- 白名单未配置（留空）时保持旧行为：user 网络非 internal，不注入代理。

---

## 1. 获取镜像

### 在线拉取

```bash
docker pull damaohongtu/eido-gateway:beta-20261204
docker pull damaohongtu/eido-user:beta-20261204
docker pull damaohongtu/eido-base:beta-20261201   # 仅重新构建时需要
```

### 离线导入

```bash
gzip -t eido-gateway-beta-20261204.tar.gz
sha256sum -c SHA256SUMS        # 与发布方提供的校验文件比对
docker load -i eido-gateway-beta-20261204.tar.gz
docker load -i eido-user-beta-20261204.tar.gz
```

导出（发布方）：

```bash
docker save damaohongtu/eido-gateway:beta-20261204 | gzip > eido-gateway-beta-20261204.tar.gz
docker save damaohongtu/eido-user:beta-20261204    | gzip > eido-user-beta-20261204.tar.gz
sha256sum eido-*-beta-20261204.tar.gz >> SHA256SUMS
```

如果需要从源码构建：

```bash
(cd frontend && npm run build)
docker buildx bake -f docker/docker-bake.hcl --load base gateway user \
  --set IMAGE_TAG=beta-20261204

# 没有 buildx bake 的老环境可逐个构建：
docker build -f docker/gateway.Dockerfile --build-arg BASE_IMAGE=damaohongtu/eido-base:beta-20261201 \
  -t damaohongtu/eido-gateway:beta-20261204 .
docker build -f docker/user.Dockerfile --build-arg BASE_IMAGE=damaohongtu/eido-base:beta-20261201 \
  -t damaohongtu/eido-user:beta-20261204 .
```

---

## 2. 配置环境变量

复制模板并填写；`.env` 含密钥，必须保持在版本库之外（仓库已将其加入 `.gitignore`）。

```bash
cp docker/.env.example docker/.env
```

至少需要：

| 变量 | 说明 |
| --- | --- |
| `EIDO_GATEWAY_SECRET` | gateway ↔ user 共享密钥，建议 32+ 随机字符 |
| `SESSION_SECRET_KEY` | 登录会话密钥，生成后登录用户可获得固定 API Key |
| `EIDO_GATEWAY_IMAGE` / `EIDO_USER_IMAGE` | 本次部署的镜像标签 |
| `AUTH_DISABLED` / CAS 相关 | 认证方式，见 [authentication.md](authentication.md) |

生成随机值：

```bash
openssl rand -hex 32
```

---

## 3. 接入模型 Provider

Eido 通过 `backend/config/models.yaml` 维护模型目录。`provider` 支持直接值或
`*_env` 环境变量名；`api_key` 与 `auth_token` 二选一，未配置的字段回退到全局
`ANTHROPIC_*` 设置。

### 方式 A：直连 Anthropic 兼容端点

适合 Anthropic 官方 API、MiniMax、DeepSeek 等原生兼容 Anthropic 协议的端点。

```yaml
models:
  - id: deepseek
    label: DeepSeek
    model: deepseek-chat
    provider:
      base_url_env: DEEPSEEK_BASE_URL      # 例：https://api.deepseek.com/anthropic
      auth_token_env: DEEPSEEK_AUTH_TOKEN
      small_fast_model_env: DEEPSEEK_SMALL_FAST_MODEL
```

gateway 是唯一出网点，provider 域名不需要加入 user 出网白名单。

### 方式 B：经 LiteLLM 聚合网关

适合需要统一虚拟密钥、配额、审计或协议转换的部署。LiteLLM 与 Langfuse 栈见
[`docker/observability/`](../docker/observability/)。

```yaml
  - id: deepseek-v4-flash
    label: DeepSeek V4 Flash
    model: deepseek-v4-flash
    description: 经 LiteLLM 网关提供的 DeepSeek V4 Flash
    provider:
      base_url: http://host.docker.internal:4000
      auth_token_env: LITELLM_VIRTUAL_KEY
      small_fast_model: deepseek-v4-flash
```

同时确认：

1. `docker/docker-compose.yml` 的 `eido-gateway` 服务有
   `extra_hosts: ["host.docker.internal:host-gateway"]`（Linux 下访问宿主机）；
2. `docker/.env` 中 `LITELLM_VIRTUAL_KEY` 已填写（虚拟密钥只放 `.env`）；
3. LiteLLM 中的模型由 UI/API 管理（`STORE_MODEL_IN_DB=True` 时写入数据库），
   `config.yaml` 只保留通用设置。

模型目录挂载的是 `../backend/config` 目录而不是单文件，修改 `models.yaml` 后无需重启
gateway 即可生效（已创建的会话仍需重新选择模型）。

---

## 4. 配置出网白名单

在 `docker/.env` 中设置（`host:port` 精确匹配，host 不区分大小写，逗号分隔）：

```bash
EIDO_USER_EGRESS_ALLOWLIST=baidu.com:443,www.baidu.com:443,8.134.83.141:33333
# 代理监听端口，默认 8888，仅 gateway 角色使用
# EIDO_USER_EGRESS_PORT=8888
```

注意：

- 条目不含协议，HTTPS 用 `:443`，HTTP 用实际端口；端口省略或非法会导致 gateway 启动失败。
- 只放行精确的 `host:port`，不会自动匹配子域名或重定向目标。例如 `https://baidu.com`
  会 301 到 `https://www.baidu.com`，需要把两者都加入。
- 特殊条目 `*`（或 `*:*`）表示放行全部目标，但仍保留 internal 网络与代理，适合需要统一
  出口审计的场景。忽略代理环境变量的程序（裸 socket、SSH 等）在 internal 网络下仍会被阻断；
  需要完全直连时请留空白名单。
- 留空表示不限出网（旧行为）；生产环境建议显式配置。
- 模型 relay、`localhost` 已通过 `no_proxy` 直连，不需要也不应加入白名单。

### 固定容器子网（可选，推荐）

Docker 默认地址池是全局共享的：每个活跃用户都会创建一个 bridge 网络，长期运行
可能耗尽默认池，或选中与 VPC / VPN 重叠的网段。可显式划分 eido 的网段：

```bash
# 每个 user 网络从池中切分 /24（compose 默认已是 10.212.0.0/16；
# 显式设为空可回退到 Docker 默认地址池）
EIDO_USER_NET_SUBNET_POOL=10.212.0.0/16
EIDO_USER_NET_SUBNET_SIZE=24
# gateway 网络（compose 中的 eido-net）子网（默认 10.211.0.0/24）
EIDO_GATEWAY_NET_SUBNET=10.211.0.0/24
```

注意：

- 子网池不能与 VPC、VPN 或现有 Docker 网络重叠；gateway 网络与用户池应分开。
- 该配置只在 docker 编排后端生效；k8s 模式下被忽略（Pod 网络由 CNI 管理）。
- 子网只在创建网络时写入：已有的 `eido-net` 和 `eido-net-user-*` 必须删除重建
  才会迁移到新网段（用户数据卷保留）。
- 池耗尽时 gateway 日志会给出明确错误，不会静默退回默认池。

### 启用/修改白名单后的重建

白名单在 gateway 启动时读取，且已经存在的 user 容器/网络不会自动套用新策略：

```bash
# 1. 停止并删除旧 user 容器（保留 eido-user-* 数据卷）
docker rm -f eido-user-<user>

# 2. 解除并删除旧的用户网络（非 internal 的网络会被复用）
docker network disconnect eido-net-user-<user> eido-gateway
docker network rm eido-net-user-<user>

# 3. 重建 gateway
docker compose --env-file docker/.env -p eido -f docker/docker-compose.yml \
  --profile sandbox --profile cas up -d --no-deps --force-recreate eido-gateway
```

gateway 启动后会按注册表懒恢复 sandbox，新容器自动带上代理环境变量并接入新创建的
internal 网络。旧版本 `docker-compose`（无 compose v2 插件）将命令中的
`docker compose` 换成 `docker-compose` 即可。

如果修改了 `EIDO_GATEWAY_NET_SUBNET`，还需要先停止 gateway 并删除已存在的 `eido-net`：
Compose 会复用同名网络，不会自动迁移它的子网。

---

## 5. 启动

```bash
docker compose --env-file docker/.env -p eido -f docker/docker-compose.yml \
  --profile sandbox --profile cas up -d
```

只启动 gateway 时加 `--no-deps`。首次部署可用
`docker/observability/setup-db.sh`、`setup-buckets.sh` 初始化 LiteLLM 库与 Langfuse bucket。

---

## 6. 验证清单

```bash
# gateway 健康
curl -sf http://127.0.0.1:${EIDO_PORT:-80}/ai-eido/health

# 白名单已加载（日志）
docker exec eido-gateway sh -c "grep egress /var/log/eido/app/app.log | tail -1"
# 期望：egress 正向代理已启动 0.0.0.0:8888，白名单 N 项

# user 网络与代理注入
docker network inspect eido-net-user-<user> --format 'internal={{.Internal}}'
docker exec eido-user-<user> env | grep -i proxy
# 期望：internal=true；http_proxy/https_proxy=http://eido-gateway:8888

# 放行
docker exec eido-user-<user> curl -sSL -o /dev/null -w '%{http_code}\n' https://baidu.com
docker exec eido-user-<user> curl -sS -o /dev/null -w '%{http_code}\n' http://8.134.83.141:33333

# 拒绝（应为 403 且带 X-Eido-Egress-Denied）
docker exec eido-user-<user> curl -sS -D - https://example.com | head -5

# 直连外网应失败（internal 网络）
docker exec eido-user-<user> curl --noproxy '*' -m 5 https://baidu.com

# 模型 relay 正常
docker exec eido-user-<user> curl -sS -o /dev/null -w '%{http_code}\n' \
  http://eido-gateway/ai-eido/health
```

---

## 7. 升级与回滚

- 升级 gateway 前先备份 `eido-gateway-data` 卷（`sandbox_registry.db` / `scheduled_tasks.db`）。
- 旧版 user 容器不会自动更新：删除 `eido-user-*` 容器后由 gateway 懒重建；
  **不要删除 user 数据卷**。
- 数据库迁移是 additive 的，回滚时保留升级后的数据库与 `/data`，不要反向删表。
- 关闭出网限制只需清空 `EIDO_USER_EGRESS_ALLOWLIST` 并重建 gateway 与 user 容器；
  已建成的 internal 网络必须删除重建，否则仍保持限制。
