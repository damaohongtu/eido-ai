"""
Configuration management for the application.
"""

from functools import lru_cache
from ipaddress import IPv4Network, ip_network
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings

# 工作区根目录（backend/app/core/ → backend/app/ → backend/ → workspace/）
_WORKSPACE_ROOT = Path(__file__).parents[3]

# 白名单通配条目：命中表示放行全部 host:port（端口 0 仅作占位，不参与匹配）
EGRESS_ALLOW_ALL_ENTRY: tuple[str, int] = ("*", 0)


def parse_egress_allowlist(raw: str) -> frozenset[tuple[str, int]]:
    """解析 ``"host:port[,host:port...]"`` 为 ``(host, port)`` 集合。

    host 与 port 均精确匹配：开发环境填 ``10.0.0.5:8080``，生产填
    ``api.example.com:443``。特殊条目 ``*``（或 ``*:*``）表示放行全部目标。
    非法条目（缺端口、端口非整数或越界）抛 ValueError，遵循「边界处快速失败」原则。
    """
    entries: set[tuple[str, int]] = set()
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        if item in ("*", "*:*"):
            entries.add(EGRESS_ALLOW_ALL_ENTRY)
            continue
        host, sep, port_str = item.rpartition(":")
        if not sep:
            raise ValueError(f"egress 白名单条目缺少端口: {item!r}")
        host = host.strip().lower()
        if not host:
            raise ValueError(f"egress 白名单 host 为空: {item!r}")
        try:
            port = int(port_str)
        except ValueError as exc:
            raise ValueError(f"egress 白名单端口非法: {item!r}") from exc
        if not 1 <= port <= 65535:
            raise ValueError(f"egress 白名单端口越界: {item!r}")
        entries.add((host, port))
    return frozenset(entries)


@lru_cache(maxsize=16)
def _parse_user_net_subnet_pools(raw: str) -> tuple[IPv4Network, ...]:
    pools: list[IPv4Network] = []
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        if "/" not in item:
            # 裸地址会被 ip_network 当成 /32，几乎必然是配置手误
            raise ValueError(f"用户网络子网池条目缺少前缀长度: {item!r}")
        try:
            # strict 模式要求地址是网络地址，避免 10.0.0.1/24 这类手误被静默纠正
            network = ip_network(item, strict=True)
        except ValueError as exc:
            raise ValueError(f"用户网络子网池条目非法: {item!r}") from exc
        if network.version != 4:
            raise ValueError(f"用户网络子网池仅支持 IPv4: {item!r}")
        pools.append(network)
    return tuple(pools)


def parse_user_net_subnet_pools(raw: str) -> tuple[IPv4Network, ...]:
    """解析 ``EIDO_USER_NET_SUBNET_POOL``（逗号分隔的 IPv4 CIDR）。

    留空表示不启用固定子网池，继续由 Docker 默认地址池分配。
    非网络地址（如 ``10.0.0.1/24``）、IPv6、非法 CIDR 均抛 ValueError。
    """
    return _parse_user_net_subnet_pools(raw)


class Settings(BaseSettings):
    """Application settings with validation."""

    # API Configuration
    API_V1_STR: str = "/api/v1"
    PROJECT_NAME: str = "Eido AI Backend"
    VERSION: str = "1.0.0"

    # CORS Configuration（allow_credentials=True 时不能使用 "*"，需明确列出 origin）
    BACKEND_CORS_ORIGINS: list[str] = [
        "http://localhost:5173",
        "http://localhost:3000",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:3000",
    ]
    BACKEND_CORS_ORIGIN_REGEX: str | None = None

    DEBUG: bool = False

    # Skills Configuration
    SKILLS_DIR: str = str(_WORKSPACE_ROOT / ".claude" / "skills")
    WORKSPACE_ROOT: str = str(_WORKSPACE_ROOT)

    # Login providers / Session
    AUTH_DISABLED: bool = False
    AUTH_ALLOWED_USER_IDS: str = ""
    # GitHub 账号白名单（匹配资料里的 login），逗号分隔、大小写不敏感；留空不限制。
    AUTH_ALLOWED_GITHUB_USERS: str = ""
    DEFAULT_DEV_USER_ID: str = "dev-local"
    # 须含 /cas 路径；末尾必须有 /，否则 python-cas 用 urljoin 会错误拼成 http://host/login
    CAS_SERVER_URL: str = "http://localhost:3331/cas/"
    # 容器验证 ticket 时可使用内网地址，浏览器仍跳转 CAS_SERVER_URL。
    CAS_INTERNAL_URL: str = ""
    CAS_SERVICE_URL: str = "http://localhost:8000/api/v1/auth/callback"
    CAS_VERSION: str = "2"
    FRONTEND_URL: str = "http://localhost:3000/ai-eido/"
    SESSION_SECRET_KEY: str = "dev-secret-change-in-production"
    GITHUB_CLIENT_ID: str = ""
    GITHUB_CLIENT_SECRET: SecretStr = SecretStr("")
    GITHUB_REDIRECT_URI: str = ""
    # OIDC 提供方数组；包含 client_secret，避免在配置日志中暴露。
    OIDC_PROVIDERS_JSON: SecretStr = SecretStr("[]")

    # Scheduled tasks & signed token
    SCHEDULED_TASKS_DB: str = ""
    EIDO_USER_TOKEN_SECRET: str = ""
    EIDO_USER_TOKEN_TTL: int = 300

    # ---------------- Per-user sandbox / data isolation ---------------- #
    # 数据根目录。沙箱容器内由 gateway 注入 `/data`；本机/兼容部署留空，回退到
    # WORKSPACE_ROOT/.eido。
    EIDO_DATA_ROOT: str = ""
    # 显式覆盖 chat_sessions.db 路径，沙箱模式下指向 /data/chat_sessions.db。
    CHAT_SESSIONS_DB: str = ""
    # 沙箱模式：local | docker | k8s（gateway 端使用，user 容器无需关心）
    EIDO_SANDBOX_MODE: str = "local"
    # gateway 用于启动 user 容器的镜像 tag
    EIDO_USER_IMAGE: str = "eido-user:latest"
    # gateway / user 共享的 docker 网络
    EIDO_NET: str = "eido-net"
    EIDO_GATEWAY_CONTAINER: str = "eido-gateway"
    EIDO_GATEWAY_INTERNAL_URL: str = "http://eido-gateway/ai-eido"
    # ---------------- K8s 沙盒编排（EIDO_SANDBOX_MODE=k8s）---------------- #
    # user Pod / PVC 所在 namespace
    EIDO_K8S_NAMESPACE: str = "eido-system"
    # user PVC 使用的 StorageClass；空串 = 集群默认 SC
    EIDO_K8S_STORAGE_CLASS: str = ""
    # 共享技能库 PVC 名称（gateway 与 user Pod 同时挂载）
    EIDO_K8S_SKILLS_CLAIM: str = "eido-skills"
    # 单用户数据 PVC 初始容量（docker volume 无容量限制，PVC 必须显式给定）
    EIDO_K8S_USER_STORAGE: str = "5Gi"
    # user Pod Ready 等待超时（秒）；含调度与镜像拉取时间
    EIDO_K8S_POD_READY_TIMEOUT: int = Field(default=120, gt=0)
    # user Pod 拉取镜像用的 imagePullSecret（可选）
    EIDO_K8S_IMAGE_PULL_SECRET: str = ""
    EIDO_SANDBOX_HEALTH_TTL: int = Field(default=15, ge=0)
    EIDO_USER_TMPFS_SIZE: str = "512m"
    # 闲置回收 TTL（秒），默认 15min
    EIDO_SANDBOX_IDLE_TTL: int = 900
    # gateway 持久化 sandbox 注册表的 SQLite
    SANDBOX_REGISTRY_DB: str = ""
    # 资源限额
    EIDO_USER_MEM: str = "2g"
    EIDO_USER_CPUS: float = 1.0
    EIDO_USER_PIDS_LIMIT: int = 500
    # Project 共享资料配额。单文件上限仍由 API 固定为 20 MiB；这里限制累计占用，
    # 防止单个已认证用户持续上传填满持久化卷。
    EIDO_PROJECT_MAX_FILES: int = Field(default=100, gt=0)
    EIDO_PROJECT_MAX_BYTES: int = Field(default=512 * 1024 * 1024, gt=0)
    EIDO_USER_PROJECT_MAX_FILES: int = Field(default=500, gt=0)
    EIDO_USER_PROJECT_MAX_BYTES: int = Field(default=2 * 1024 * 1024 * 1024, gt=0)
    # gateway → user 共享 secret，user 容器进入"信任网关头"模式必须校验该值
    EIDO_GATEWAY_SECRET: str = ""
    # user 容器内开关：仅在沙箱模式下置 1
    EIDO_TRUST_GATEWAY: bool = False
    # user 容器绑定的 user_id（容器启动时注入）
    EIDO_USER_ID: str = ""
    # gateway 内部访问 user 容器使用的端口（容器内监听 8000）
    EIDO_USER_INTERNAL_PORT: int = 8000
    # user 容器出网白名单（逗号分隔 "host:port"）；仅放行命中项，其余经 egress 代理拒绝
    EIDO_USER_EGRESS_ALLOWLIST: str = ""
    # gateway 内 egress 正向代理监听端口（仅 gateway 角色使用）
    EIDO_USER_EGRESS_PORT: int = Field(default=8888, ge=1, le=65535)
    # 每用户沙盒网络的子网池（逗号分隔 IPv4 CIDR）；留空则由 Docker 默认地址池分配。
    # 配置后 gateway 创建 user 网络时会从池中挑选未被占用的子网，避免默认池耗尽/与
    # VPC、VPN 路由冲突。仅 docker 编排后端生效，k8s 模式忽略该配置。
    EIDO_USER_NET_SUBNET_POOL: str = ""
    # 从池中切分给单个用户网络的子网前缀长度（例如池 /16 + 24 表示每个用户 /24）
    EIDO_USER_NET_SUBNET_SIZE: int = Field(default=24, ge=8, le=30)

    # 管理员白名单（逗号分隔 user_id），命中者上传/修改的技能写入 system 区
    EIDO_ADMIN_USERS: str = "admin"

    # Claude Agent SDK / Claude Code provider configuration.  These fields must
    # be declared explicitly: pydantic-settings reads backend/.env into the
    # Settings object, but does not export arbitrary/extra keys to os.environ.
    # Keep credentials as SecretStr so Settings repr/validation logs cannot
    # accidentally expose them.
    ANTHROPIC_BASE_URL: str = ""
    ANTHROPIC_API_KEY: SecretStr = SecretStr("")
    ANTHROPIC_AUTH_TOKEN: SecretStr = SecretStr("")
    ANTHROPIC_MODEL: str = ""
    EIDO_USER_MODELS_FILE: str = ""
    EIDO_MODEL_CONFIG_URL: str = ""
    # Exact host:port exceptions for personal providers on trusted private networks.
    EIDO_MODEL_ALLOWED_HOSTS: str = ""
    CLAUDE_MODELS_FILE: str = ""
    # Gateway serializes the file-backed catalog into user containers.
    CLAUDE_MODEL_CATALOG_JSON: str = ""
    GLM_BASE_URL: str = ""
    GLM_API_KEY: SecretStr = SecretStr("")
    GLM_AUTH_TOKEN: SecretStr = SecretStr("")
    GLM_SMALL_FAST_MODEL: str = ""
    DEEPSEEK_BASE_URL: str = ""
    DEEPSEEK_API_KEY: SecretStr = SecretStr("")
    DEEPSEEK_AUTH_TOKEN: SecretStr = SecretStr("")
    DEEPSEEK_SMALL_FAST_MODEL: str = ""
    CLAUDE_EFFORT: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    CLAUDE_DEFAULT_RUNTIME_MODE: Literal["qa", "agent"] = "agent"
    CLAUDE_COMPACT_PERCENT: int = Field(default=80, ge=50, le=95)
    CLAUDE_CLI_PATH: str = ""
    CLAUDE_SIMPLE_SYSTEM_PROMPT: bool = True
    ANTHROPIC_SMALL_FAST_MODEL: str = ""
    API_TIMEOUT_MS: int = Field(default=300000, gt=0)
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC: bool = False
    CLAUDE_CODE_USE_BEDROCK: bool = False
    CLAUDE_CODE_USE_ANTHROPIC_AWS: bool = False
    CLAUDE_CODE_USE_VERTEX: bool = False
    CLAUDE_CODE_USE_FOUNDRY: bool = False

    # Logging Configuration
    LOG_LEVEL: str = "INFO"
    LOG_DIR: str = "logs"

    @property
    def data_root(self) -> Path:
        """统一的数据根目录。沙箱容器：/data；本机：<workspace>/.eido"""
        if self.EIDO_DATA_ROOT.strip():
            return Path(self.EIDO_DATA_ROOT)
        return Path(self.WORKSPACE_ROOT) / ".eido"

    @property
    def chat_sessions_db_path(self) -> Path:
        if self.CHAT_SESSIONS_DB.strip():
            return Path(self.CHAT_SESSIONS_DB)
        return self.data_root / "chat_sessions.db"

    @property
    def scheduled_tasks_db_path(self) -> Path:
        if self.SCHEDULED_TASKS_DB.strip():
            return Path(self.SCHEDULED_TASKS_DB)
        return self.data_root / "scheduled_tasks.db"

    @property
    def mcp_servers_db_path(self) -> Path:
        """Encrypted, user-scoped MCP configuration database."""
        return self.data_root / "mcp_servers.db"

    @property
    def claude_data_root(self) -> Path:
        """Durable Claude Code transcripts, settings, and auto-memory."""
        return self.data_root / "claude"

    @property
    def sandbox_registry_db_path(self) -> Path:
        if self.SANDBOX_REGISTRY_DB.strip():
            return Path(self.SANDBOX_REGISTRY_DB)
        return self.data_root / "sandbox_registry.db"

    @property
    def workspaces_root(self) -> Path:
        """会话工作区根目录：<data_root>/workspaces。"""
        return self.data_root / "workspaces"

    @property
    def projects_root(self) -> Path:
        """项目共享资料根目录：<data_root>/projects。"""
        return self.data_root / "projects"

    @property
    def token_secret(self) -> str:
        return self.EIDO_USER_TOKEN_SECRET.strip() or self.SESSION_SECRET_KEY

    @property
    def admin_user_set(self) -> set[str]:
        """admin 白名单（逗号分隔）的集合形式。"""
        return {u.strip() for u in (self.EIDO_ADMIN_USERS or "").split(",") if u.strip()}

    @property
    def egress_allowlist(self) -> frozenset[tuple[str, int]]:
        """user 容器出网白名单的 ``(host, port)`` 集合形式。"""
        return parse_egress_allowlist(self.EIDO_USER_EGRESS_ALLOWLIST)

    @property
    def egress_enabled(self) -> bool:
        """白名单非空时才启用出网限制；留空维持旧行为（不限制出网）。"""
        return bool(self.EIDO_USER_EGRESS_ALLOWLIST.strip())

    @property
    def user_net_subnet_pools(self) -> tuple[IPv4Network, ...]:
        """每用户网络的子网池；空元组表示沿用 Docker 默认地址池。"""
        return parse_user_net_subnet_pools(self.EIDO_USER_NET_SUBNET_POOL)

    @property
    def sandbox_orchestrator_mode(self) -> str:
        """编排后端模式：docker（Docker SDK + docker.sock）或 k8s（K8s API）。"""
        return (self.EIDO_SANDBOX_MODE or "local").strip().lower()

    @property
    def is_gateway_role(self) -> bool:
        """当前进程是否为沙盒 gateway（编排者）。

        docker / k8s 两种沙盒模式都代表 gateway 角色；user 容器以
        EIDO_TRUST_GATEWAY=1 启动，优先级高于沙盒模式判断。
        """
        if self.EIDO_TRUST_GATEWAY:
            return False
        return self.sandbox_orchestrator_mode in ("docker", "k8s")

    def is_admin(self, user_id: str | None) -> bool:
        """判断给定 user_id 是否在 admin 白名单内。"""
        if not user_id:
            return False
        return user_id in self.admin_user_set

    @property
    def claude_agent_env(self) -> dict[str, str]:
        """Return the explicit, non-empty provider environment for Agent SDK.

        Agent SDK 0.2+ runs a bundled Claude Code process. Passing provider
        credentials through ``ClaudeAgentOptions.env`` makes local ``.env``
        loading deterministic and avoids relying on the launching shell to
        export secrets.
        """
        env: dict[str, str] = {}
        plain_values = {
            "ANTHROPIC_BASE_URL": self.ANTHROPIC_BASE_URL,
            "ANTHROPIC_MODEL": self.ANTHROPIC_MODEL,
            "ANTHROPIC_SMALL_FAST_MODEL": self.ANTHROPIC_SMALL_FAST_MODEL,
        }
        for key, value in plain_values.items():
            if value.strip():
                env[key] = value.strip()

        secret_values = {
            "ANTHROPIC_API_KEY": self.ANTHROPIC_API_KEY,
            "ANTHROPIC_AUTH_TOKEN": self.ANTHROPIC_AUTH_TOKEN,
        }
        for key, value in secret_values.items():
            raw = value.get_secret_value().strip()
            if raw:
                env[key] = raw

        env["API_TIMEOUT_MS"] = str(self.API_TIMEOUT_MS)
        boolean_flags = {
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": (
                self.CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC
            ),
            "CLAUDE_CODE_USE_BEDROCK": self.CLAUDE_CODE_USE_BEDROCK,
            "CLAUDE_CODE_USE_ANTHROPIC_AWS": self.CLAUDE_CODE_USE_ANTHROPIC_AWS,
            "CLAUDE_CODE_USE_VERTEX": self.CLAUDE_CODE_USE_VERTEX,
            "CLAUDE_CODE_USE_FOUNDRY": self.CLAUDE_CODE_USE_FOUNDRY,
        }
        for key, enabled in boolean_flags.items():
            if enabled:
                env[key] = "1"
        return env

    @field_validator("CLAUDE_EFFORT", mode="before")
    @classmethod
    def empty_effort_uses_default(cls, value):
        return value or None

    @field_validator("CAS_SERVER_URL", "CAS_INTERNAL_URL", mode="before")
    @classmethod
    def normalize_cas_server_url(cls, v: str) -> str:
        if not isinstance(v, str) or not v.strip():
            return v
        return v.rstrip("/") + "/"

    @model_validator(mode="after")
    def validate_user_net_subnet_pool(self) -> "Settings":
        """启动时校验子网池：语法、IPv4、以及切分大小不小于池前缀。"""
        for pool in parse_user_net_subnet_pools(self.EIDO_USER_NET_SUBNET_POOL):
            if self.EIDO_USER_NET_SUBNET_SIZE < pool.prefixlen:
                raise ValueError(
                    f"EIDO_USER_NET_SUBNET_SIZE={self.EIDO_USER_NET_SUBNET_SIZE} "
                    f"必须不小于子网池 {pool} 的前缀长度 /{pool.prefixlen}"
                )
        return self

    class Config:
        env_file = ".env"
        case_sensitive = True
        extra = "ignore"


settings = Settings()
