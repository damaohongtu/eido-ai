"""
Sandbox Manager — 每用户独立 FastAPI 沙盒编排（docker / k8s 双后端）。

- ensure_running(user_id) 幂等启动并返回 SandboxHandle
- release(user_id) 标记最近一次活跃时间，由 idle_gc_loop 决定是否回收
- idle_gc_loop() 周期扫描 sandbox_registry.db，对 last_active_at 超过
  EIDO_SANDBOX_IDLE_TTL 的沙盒执行回收，数据卷 / PVC 永远保留

编排后端：
- docker：Docker SDK + per-user 容器/bridge 网络/卷，容器名即内部寻址
- k8s：K8s API + per-user Pod/PVC（sandbox_k8s.K8sSandboxClient），Pod IP 寻址，
  registry 记录的 internal_host 在 Pod 重建后自动刷新

沙盒命名规则：`eido-user-<safe_user_id>`，user_id 走 safe_user_id 白名单后再拼接，
原始 user_id 仍记录在 registry.user_id 字段中。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from ipaddress import IPv4Network, ip_network
from pathlib import Path
from typing import Optional

from app.core.config import settings
from app.core.tenant_credentials import (
    derive_secret,
    gateway_secret,
    provider_token,
    safe_user_id,
    token_secret,
)
from app.gateway.net_pool import allocate_user_subnet

logger = logging.getLogger(__name__)


@dataclass
class SandboxHandle:
    user_id: str
    container_name: str
    internal_host: str
    internal_port: int
    status: str
    last_active_at: float

    @property
    def base_url(self) -> str:
        return f"http://{self.internal_host}:{self.internal_port}"


_REGISTRY_SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS sandbox_registry (
        user_id TEXT PRIMARY KEY,
        safe_user_id TEXT NOT NULL,
        container_name TEXT NOT NULL,
        internal_host TEXT NOT NULL,
        internal_port INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'unknown',
        last_active_at REAL NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    """,
]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class SandboxManager:
    """Per-user sandbox lifecycle（docker / k8s 双编排后端）。

    Local mode：sandbox 关闭，调用方仍可通过 ensure_running 拿到一个指向自身的
    SandboxHandle，方便单租户走相同的代码路径。
    """

    def __init__(self, *, mode: Optional[str] = None):
        self._mode = (mode or settings.EIDO_SANDBOX_MODE or "local").lower()
        self._db_path = str(settings.sandbox_registry_db_path)
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn: Optional[sqlite3.Connection] = None
        self._docker = None
        self._k8s = None
        self._lock = threading.RLock()
        self._gc_task: Optional[asyncio.Task] = None
        self._gc_stop = asyncio.Event()
        self._user_locks: dict[str, asyncio.Lock] = {}
        self._docker_locks: dict[str, threading.RLock] = {}
        self._active_requests: dict[str, int] = {}
        self._healthy: dict[str, tuple[float, SandboxHandle]] = {}

    # -------------------------------------------------------------- #
    #  Lifecycle                                                       #
    # -------------------------------------------------------------- #

    def connect(self) -> None:
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        for sql in _REGISTRY_SCHEMA:
            self._conn.execute(sql)
        self._conn.commit()
        logger.info(f"SandboxManager registry connected: {self._db_path} mode={self._mode}")

        if self._mode in ("docker", "k8s"):
            secret = (settings.EIDO_GATEWAY_SECRET or "").strip()
            if not secret or len(secret) < 16:
                # 没有共享密钥则受信网关头会被 user 容器拒绝，业务全报 401
                logger.error(
                    "✗ EIDO_SANDBOX_MODE=%s 但 EIDO_GATEWAY_SECRET 未配置/过短（< 16 字符）",
                    self._mode,
                )
                raise RuntimeError(
                    f"EIDO_GATEWAY_SECRET 未配置或过短，gateway 拒绝以 {self._mode} 模式启动"
                )
            if (settings.SESSION_SECRET_KEY or "") in ("", "dev-secret-change-in-production"):
                raise RuntimeError(
                    f"{self._mode} 沙箱模式禁止使用默认 SESSION_SECRET_KEY，请显式配置随机密钥"
                )

        if self._mode == "docker":
            try:
                import docker  # type: ignore

                self._docker = docker.from_env()
                self._docker.ping()
                logger.info("✓ Docker SDK 就绪")
            except Exception as e:
                self.close()
                raise RuntimeError("Docker 不可用，拒绝退回共享进程") from e
        elif self._mode == "k8s":
            from app.gateway.sandbox_k8s import K8sSandboxClient

            client = K8sSandboxClient()
            try:
                client.connect()
            except Exception as e:
                self.close()
                raise RuntimeError("Kubernetes API 不可用，拒绝退回共享进程") from e
            self._k8s = client

    def close(self) -> None:
        if self._docker:
            self._docker.close()
            self._docker = None
        if self._k8s:
            self._k8s.close()
            self._k8s = None
        if self._conn:
            self._conn.close()
            self._conn = None

    @property
    def mode(self) -> str:
        return self._mode

    # -------------------------------------------------------------- #
    #  Public API                                                      #
    # -------------------------------------------------------------- #

    async def ensure_running(self, user_id: str) -> SandboxHandle:
        """幂等启动并返回 user 容器句柄；本地模式返回指向自身的 handle。"""
        if not user_id:
            raise ValueError("user_id 为空")

        lock = self._user_locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            if self._mode not in ("docker", "k8s"):
                return self._build_local_handle(user_id)

            cached = self._healthy.get(user_id)
            if cached and time.monotonic() - cached[0] < settings.EIDO_SANDBOX_HEALTH_TTL:
                self._touch(user_id)
                return cached[1]
            if self._mode == "k8s":
                handle = await asyncio.to_thread(self._ensure_running_k8s, user_id)
            else:
                handle = await asyncio.to_thread(self._ensure_running_docker, user_id)
            await asyncio.to_thread(self._wait_health, handle)
            self._healthy[user_id] = (time.monotonic(), handle)
            return handle

    def retain(self, user_id: str) -> None:
        """Hold a lease throughout an upstream stream, including quota waits."""
        with self._lock:
            self._active_requests[user_id] = self._active_requests.get(user_id, 0) + 1
            self._touch(user_id)

    def release(self, user_id: str) -> None:
        with self._lock:
            count = self._active_requests.get(user_id, 0)
            if count > 1:
                self._active_requests[user_id] = count - 1
            else:
                self._active_requests.pop(user_id, None)
            self._touch(user_id)

    def invalidate_health(self, user_id: str) -> None:
        self._healthy.pop(user_id, None)

    async def stop(self, user_id: str) -> bool:
        """显式回收沙盒（docker：stop+remove 容器；k8s：删 Pod）。数据卷/PVC 不删除。"""
        if self._mode not in ("docker", "k8s"):
            return False
        return await asyncio.to_thread(self._stop_backend, user_id)

    async def start_idle_gc(self) -> None:
        if self._mode not in ("docker", "k8s"):
            return
        if self._gc_task is not None and not self._gc_task.done():
            return
        self._gc_stop.clear()
        self._gc_task = asyncio.create_task(self._idle_gc_loop())
        logger.info(f"sandbox idle gc started, ttl={settings.EIDO_SANDBOX_IDLE_TTL}s")

    async def stop_idle_gc(self) -> None:
        self._gc_stop.set()
        if self._gc_task:
            try:
                await asyncio.wait_for(self._gc_task, timeout=5)
            except Exception:
                pass
            self._gc_task = None

    async def _idle_gc_loop(self) -> None:
        ttl = max(60, int(settings.EIDO_SANDBOX_IDLE_TTL or 900))
        try:
            while not self._gc_stop.is_set():
                try:
                    await asyncio.wait_for(self._gc_stop.wait(), timeout=60)
                    break  # stop signaled
                except asyncio.TimeoutError:
                    pass
                try:
                    await asyncio.to_thread(self._run_gc_pass, ttl)
                except Exception as e:
                    logger.warning(f"sandbox gc 异常：{e}")
        except asyncio.CancelledError:
            pass

    def _run_gc_pass(self, ttl: int) -> None:
        if not self._conn:
            return
        cutoff = time.time() - ttl
        with self._lock:
            rows = self._conn.execute(
                "SELECT user_id FROM sandbox_registry WHERE status = 'running' AND last_active_at < ?",
                (cutoff,),
            ).fetchall()
            stale_users = [r["user_id"] for r in rows]

        for uid in stale_users:
            try:
                if self._stop_backend(uid, idle_before=cutoff):
                    logger.info(f"[sandbox-gc] 回收闲置沙盒 user={uid}")
            except Exception as e:
                logger.warning(f"[sandbox-gc] 回收 {uid} 失败: {e}")

    # -------------------------------------------------------------- #
    #  Internal                                                        #
    # -------------------------------------------------------------- #

    def _build_local_handle(self, user_id: str) -> SandboxHandle:
        """local 模式：所有用户共享当前进程，handle 指向自身。"""
        h = SandboxHandle(
            user_id=user_id,
            container_name="eido-local",
            internal_host="127.0.0.1",
            internal_port=settings.EIDO_USER_INTERNAL_PORT,
            status="running",
            last_active_at=time.time(),
        )
        return h

    def _ensure_user_network(self, safe: str, user_id: str) -> str:
        from docker.errors import NotFound

        name = f"{settings.EIDO_NET}-user-{safe}"
        try:
            network = self._docker.networks.get(name)
            if network.attrs.get("Labels", {}).get("io.eido.user_id") != user_id:
                raise RuntimeError("拒绝复用归属不匹配的 Docker network")
        except NotFound:
            # 配置了出网白名单时，user 网络设为 internal：容器无法直连外网，
            # 只能访问同网络内的 eido-gateway（模型 relay + egress 代理）。
            network = self._create_user_network(name, user_id)
        network.reload()
        gateway = self._docker.containers.get(settings.EIDO_GATEWAY_CONTAINER)
        if gateway.id not in network.attrs.get("Containers", {}):
            network.connect(gateway, aliases=["eido-gateway"])
        return name

    def _create_user_network(self, name: str, user_id: str):
        """创建用户网络；配置子网池时在池内分配未占用网段。

        分配与创建放在进程级锁内，避免并发用户拿到同一子网。池已满时抛
        :class:`SubnetPoolExhausted`，由调用方记录并让本次沙盒创建失败。
        """
        from docker.errors import APIError
        from docker.types import IPAMConfig, IPAMPool

        labels = {"io.eido.role": "user-network", "io.eido.user_id": user_id}
        pools = settings.user_net_subnet_pools
        if not pools:
            return self._docker.networks.create(
                name,
                driver="bridge",
                internal=settings.egress_enabled,
                labels=labels,
            )

        last_error: Exception | None = None
        with self._lock:
            for _ in range(3):
                subnet = allocate_user_subnet(
                    pools,
                    settings.EIDO_USER_NET_SUBNET_SIZE,
                    self._used_subnets(),
                )
                try:
                    network = self._docker.networks.create(
                        name,
                        driver="bridge",
                        internal=settings.egress_enabled,
                        labels={**labels, "io.eido.subnet": str(subnet)},
                        ipam=IPAMConfig(pool_configs=[IPAMPool(subnet=str(subnet))]),
                    )
                except APIError as exc:
                    # 池外客户端刚好占用了同一网段：重新扫描后重试。
                    if "overlap" not in str(exc).lower():
                        raise
                    last_error = exc
                    continue
                logger.info("用户网络已分配子网 %s user=%s", subnet, user_id)
                return network
        raise RuntimeError(f"为用户 {user_id} 创建 Docker 网络失败: {last_error}")

    def _used_subnets(self) -> list[IPv4Network]:
        """当前 Docker 已占用的 IPv4 子网（跨项目），分配时用于避让。"""
        used: list[IPv4Network] = []
        for network in self._docker.networks.list():
            configs = (network.attrs.get("IPAM") or {}).get("Config") or []
            for config in configs:
                subnet = (config or {}).get("Subnet")
                if not subnet:
                    continue
                try:
                    net = ip_network(subnet, strict=False)
                except ValueError:
                    continue
                if isinstance(net, IPv4Network):
                    used.append(net)
        return used

    def _ensure_running_docker(self, user_id: str) -> SandboxHandle:
        with self._docker_locks.setdefault(user_id, threading.RLock()):
            return self._ensure_running_locked(user_id)

    def _ensure_running_k8s(self, user_id: str) -> SandboxHandle:
        assert self._k8s is not None
        with self._docker_locks.setdefault(user_id, threading.RLock()):
            safe = safe_user_id(user_id)
            name = f"eido-user-{safe}"
            env = self._build_user_env(user_id)
            # Pod 重建后 IP 会变化，registry 每次刷新
            pod_ip = self._k8s.ensure(user_id, safe, env)
            self._upsert_row(user_id, safe, name, pod_ip)
            return self._build_handle_from_row(user_id)

    def _build_user_env(self, user_id: str) -> dict[str, str]:
        """docker / k8s 两种后端共用的 user 容器环境变量。"""
        env = {
            "EIDO_USER_ID": user_id,
            "EIDO_DATA_ROOT": "/data",
            "EIDO_TRUST_GATEWAY": "1",
            "AUTH_DISABLED": "False",
            "EIDO_API_URL": settings.EIDO_GATEWAY_INTERNAL_URL,
            "WORKSPACE_ROOT": "/workspace",
            "EIDO_GATEWAY_SECRET": gateway_secret(user_id),
            "EIDO_USER_TOKEN_SECRET": token_secret(user_id),
            "SESSION_SECRET_KEY": derive_secret(settings.SESSION_SECRET_KEY, "session", user_id),
            "EIDO_PROJECT_MAX_FILES": str(settings.EIDO_PROJECT_MAX_FILES),
            "EIDO_PROJECT_MAX_BYTES": str(settings.EIDO_PROJECT_MAX_BYTES),
            "EIDO_USER_PROJECT_MAX_FILES": str(settings.EIDO_USER_PROJECT_MAX_FILES),
            "EIDO_USER_PROJECT_MAX_BYTES": str(settings.EIDO_USER_PROJECT_MAX_BYTES),
        }
        # 透传 Claude provider 配置。Settings 同时支持进程环境和 backend/.env，
        # 避免本地启动 gateway 时因 .env 未 export 而丢失凭据。
        provider_env = settings.claude_agent_env
        if provider_env.get("ANTHROPIC_API_KEY") or provider_env.get("ANTHROPIC_AUTH_TOKEN"):
            provider_env.pop("ANTHROPIC_API_KEY", None)
            provider_env["ANTHROPIC_AUTH_TOKEN"] = provider_token(user_id)
            provider_env["ANTHROPIC_BASE_URL"] = (
                settings.EIDO_GATEWAY_INTERNAL_URL.rstrip("/") + "/api/v1/provider"
            )
        env.update(provider_env)
        from app.services.claude.models import load_model_catalog

        env["CLAUDE_MODEL_CATALOG_JSON"] = json.dumps(
            load_model_catalog().sandbox(), ensure_ascii=False
        )
        env["CLAUDE_COMPACT_PERCENT"] = str(settings.CLAUDE_COMPACT_PERCENT)
        env["CLAUDE_SIMPLE_SYSTEM_PROMPT"] = str(settings.CLAUDE_SIMPLE_SYSTEM_PROMPT).lower()
        env["CLAUDE_DEFAULT_RUNTIME_MODE"] = settings.CLAUDE_DEFAULT_RUNTIME_MODE
        if settings.CLAUDE_EFFORT:
            env["CLAUDE_EFFORT"] = settings.CLAUDE_EFFORT

        if settings.egress_enabled:
            from urllib.parse import urlsplit

            gateway_host = urlsplit(settings.EIDO_GATEWAY_INTERNAL_URL).hostname or "eido-gateway"
            proxy = f"http://{gateway_host}:{settings.EIDO_USER_EGRESS_PORT}"
            env["http_proxy"] = proxy
            env["https_proxy"] = proxy
            # 模型 relay 走 eido-gateway 直连，不进 egress 代理；localhost 同样直连。
            env["no_proxy"] = f"{gateway_host},127.0.0.1,localhost"
        return env

    def _ensure_running_locked(self, user_id: str) -> SandboxHandle:
        assert self._docker is not None
        safe = safe_user_id(user_id)
        container_name = f"eido-user-{safe}"

        existing = self._find_container(container_name)
        if existing is not None:
            existing.reload()
            labels = existing.attrs.get("Config", {}).get("Labels", {})
            if labels.get("io.eido.user_id") != user_id:
                raise RuntimeError("拒绝复用不属于当前用户的容器")
            if labels.get("io.eido.isolation_version") != "2":
                raise RuntimeError("旧版用户容器仍在运行，请先停止旧容器再升级；数据卷会保留")
            self._ensure_user_network(safe, user_id)
            if existing.status == "running":
                self._upsert_row(user_id, safe, container_name, container_name)
                return self._build_handle_from_row(user_id)
            try:
                existing.start()
                logger.info(f"复用已停止容器: {container_name}")
                self._upsert_row(user_id, safe, container_name, container_name)
                return self._build_handle_from_row(user_id)
            except Exception as e:
                logger.warning(f"启动停止中的容器失败 {container_name}: {e}; 将重建")
                try:
                    existing.remove(force=True)
                except Exception:
                    pass

        return self._create_container(user_id, safe, container_name)

    def _find_container(self, name: str):
        from docker.errors import NotFound

        try:
            return self._docker.containers.get(name)  # type: ignore
        except NotFound:
            return None

    def _host_claude_dir_from_gateway_mount(self) -> str | None:
        """Return the host-side source path mounted at /workspace/.claude.

        The Docker daemon validates bind sources on the host, not inside the
        gateway container. Inspecting the gateway container's own mounts gives
        us the real host path even when CLAUDE_DIR was configured as "~/.claude".
        """
        if not self._docker:
            return None
        container_id = os.environ.get("HOSTNAME", "").strip()
        if not container_id:
            return None
        try:
            current = self._docker.containers.get(container_id)  # type: ignore
            current.reload()
            for mount in current.attrs.get("Mounts", []):
                if mount.get("Destination") == "/workspace/.claude" and mount.get("Type") == "bind":
                    source = mount.get("Source")
                    return str(source) if source else None
        except Exception as e:
            logger.warning("反查 gateway .claude 宿主挂载失败: %s", e)
        return None

    def _resolve_host_skills_dir(self) -> str | None:
        """Resolve a host-side path suitable for Docker bind-mount Source."""
        skills_dir = settings.SKILLS_DIR
        if not skills_dir or not Path(skills_dir).exists():
            return None

        mounted_claude_dir = self._host_claude_dir_from_gateway_mount()
        if mounted_claude_dir:
            return str(Path(mounted_claude_dir) / "skills")

        host_claude_dir = os.environ.get("CLAUDE_DIR", "").strip()
        if host_claude_dir:
            if host_claude_dir.startswith("~"):
                logger.warning(
                    "CLAUDE_DIR=%r 仍包含 ~，无法作为 Docker daemon 的宿主机路径；"
                    "请在启动 compose 前展开为绝对路径",
                    host_claude_dir,
                )
                return None
            candidate = Path(host_claude_dir)
            candidate_str = str(candidate)
            if (
                candidate.is_absolute()
                and candidate_str != "/workspace"
                and not candidate_str.startswith("/workspace/")
            ):
                return str(candidate / "skills")
            logger.warning(
                "CLAUDE_DIR=%r 不是可传给 Docker daemon 的宿主机绝对路径，跳过 user skills bind-mount",
                host_claude_dir,
            )
            return None

        logger.warning(
            "未配置 CLAUDE_DIR，且无法从 gateway 容器挂载中反查宿主机 .claude；跳过 user skills bind-mount"
        )
        return None

    def _create_container(self, user_id: str, safe: str, name: str) -> SandboxHandle:
        assert self._docker is not None
        from docker.types import LogConfig, Mount

        env = self._build_user_env(user_id)

        volume_name = f"eido-user-{safe}"
        from docker.errors import NotFound

        try:
            volume = self._docker.volumes.get(volume_name)
            owner = (volume.attrs.get("Labels") or {}).get("io.eido.user_id")
            if owner and owner != user_id:
                raise RuntimeError("拒绝挂载其他用户的数据卷")
            if not owner:
                legacy = self._select_row(user_id)
                if not legacy or legacy["safe_user_id"] != safe:
                    raise RuntimeError("无法确认旧数据卷归属，拒绝自动挂载")
        except NotFound:
            self._docker.volumes.create(volume_name, labels={"io.eido.user_id": user_id})
        mounts: list[Mount] = [Mount("/data", volume_name, type="volume")]
        network = self._ensure_user_network(safe, user_id)
        # 技能库分两区挂载：
        #   - system（admin 上传 / 内置）：ro，所有用户共享只读
        #   - users/<safe>：ro，技能修改通过 gateway 管理接口完成
        # Docker bind-mount Source 必须是宿主侧路径，不能是容器内路径；
        # 优先从 gateway 自身 mount 反查宿主路径，避免误用 /workspace/.claude/skills。
        host_skills = self._resolve_host_skills_dir()
        if host_skills:
            host_system = str(Path(host_skills) / "system")
            host_user = str(Path(host_skills) / "users" / safe)
            # gateway 容器内通过挂载视图等价创建宿主目录，确保 bind-mount 能找到 source
            try:
                local_skills = Path(settings.SKILLS_DIR)
                (local_skills / "system").mkdir(parents=True, exist_ok=True)
                (local_skills / "users" / safe).mkdir(parents=True, exist_ok=True)
            except Exception as e:
                logger.warning("准备 skills 子目录失败（继续尝试挂载）: %s", e)
            mounts.append(
                Mount(
                    "/workspace/.claude/skills/system",
                    host_system,
                    type="bind",
                    read_only=True,
                )
            )
            mounts.append(
                Mount(
                    f"/workspace/.claude/skills/users/{safe}",
                    host_user,
                    type="bind",
                    read_only=True,
                )
            )

        try:
            cpus = float(settings.EIDO_USER_CPUS or 1.0)
        except Exception:
            cpus = 1.0
        nano_cpus = int(cpus * 1e9)
        mem = settings.EIDO_USER_MEM or "2g"
        pids = int(settings.EIDO_USER_PIDS_LIMIT or 500)

        kwargs = dict(
            image=settings.EIDO_USER_IMAGE,
            name=name,
            detach=True,
            network=network,
            read_only=True,
            init=True,
            user="10001:10001",
            environment=env,
            mounts=mounts,
            mem_limit=mem,
            nano_cpus=nano_cpus,
            pids_limit=pids,
            security_opt=["no-new-privileges:true"],
            cap_drop=["ALL"],
            tmpfs={"/tmp": f"size={settings.EIDO_USER_TMPFS_SIZE},mode=1777"},
            log_config=LogConfig(type="json-file", config={"max-size": "10m", "max-file": "3"}),
            restart_policy={"Name": "unless-stopped"},
            labels={
                "io.eido.role": "user-sandbox",
                "io.eido.isolation_version": "2",
                "io.eido.user_id": user_id,
            },
        )
        logger.info(f"启动 user 容器 user={user_id} name={name} image={settings.EIDO_USER_IMAGE}")
        self._docker.containers.run(**kwargs)
        host = name  # docker DNS：容器名即可解析
        self._upsert_row(user_id, safe, name, host)
        return self._build_handle_from_row(user_id)

    def _runtime_busy(self, user_id: str) -> bool:
        import httpx

        try:
            handle = self._build_handle_from_row(user_id)
            response = httpx.get(f"{handle.base_url}/health", timeout=2, trust_env=False)
            response.raise_for_status()
            return bool(response.json().get("active_runs", 0))
        except Exception:
            # Do not destroy a running task just because the health request failed.
            return True

    def _acquire_stop_slot(self, user_id: str, *, idle_before: float | None):
        """租约与闲置条件全部通过时返回 registry 行，否则 None。

        docker / k8s 两种后端共用的回收前置检查。
        """
        with self._lock:
            row = self._select_row(user_id)
            if not row or self._active_requests.get(user_id, 0):
                return None
            if idle_before is not None and row["last_active_at"] >= idle_before:
                return None
        if idle_before is not None and self._runtime_busy(user_id):
            self._touch(user_id)
            return None
        # Health polling may have overlapped a new request; recheck the lease.
        with self._lock:
            current = self._select_row(user_id)
            if self._active_requests.get(user_id, 0):
                return None
            if idle_before is not None and current["last_active_at"] >= idle_before:
                return None
            self.invalidate_health(user_id)
        return current

    def _stop_backend(self, user_id: str, *, idle_before: float | None = None) -> bool:
        if self._mode == "k8s":
            return self._stop_k8s(user_id, idle_before=idle_before)
        return self._stop_docker(user_id, idle_before=idle_before)

    def _stop_docker(self, user_id: str, *, idle_before: float | None = None) -> bool:
        with self._docker_locks.setdefault(user_id, threading.RLock()):
            row = self._acquire_stop_slot(user_id, idle_before=idle_before)
            if row is None:
                return False
            container = self._find_container(row["container_name"])
            if container is not None:
                labels = container.attrs.get("Config", {}).get("Labels", {})
                if labels.get("io.eido.user_id") != user_id:
                    raise RuntimeError("拒绝停止归属不匹配的容器")
                container.stop(timeout=30)
                container.remove()
            self._mark_status(user_id, "stopped")
            self._remove_user_network(row["safe_user_id"], user_id)
            return True

    def _stop_k8s(self, user_id: str, *, idle_before: float | None = None) -> bool:
        assert self._k8s is not None
        with self._docker_locks.setdefault(user_id, threading.RLock()):
            row = self._acquire_stop_slot(user_id, idle_before=idle_before)
            if row is None:
                return False
            # 只删 Pod；PVC 与 docker 模式的 volume 语义一致，永远保留
            self._k8s.stop(user_id, row["safe_user_id"])
            self._mark_status(user_id, "stopped")
            return True

    def _remove_user_network(self, safe: str, user_id: str) -> None:
        from docker.errors import NotFound

        try:
            network = self._docker.networks.get(f"{settings.EIDO_NET}-user-{safe}")
            if (network.attrs.get("Labels") or {}).get("io.eido.user_id") != user_id:
                raise RuntimeError("拒绝删除归属不匹配的 Docker network")
            gateway = self._docker.containers.get(settings.EIDO_GATEWAY_CONTAINER)
            network.reload()
            if gateway.id in network.attrs.get("Containers", {}):
                network.disconnect(gateway)
            network.remove()
        except NotFound:
            pass
        except Exception:
            logger.exception("回收用户网络失败 user=%s", user_id)

    def _wait_health(self, handle: SandboxHandle, *, timeout: float | None = None) -> None:
        """轮询 user 沙盒的 /health；超时抛 RuntimeError。"""
        if self._mode not in ("docker", "k8s"):
            return
        if timeout is None:
            # k8s：含 Pod 调度与容器重启窗口，等待上限远高于 docker
            timeout = (
                float(settings.EIDO_K8S_POD_READY_TIMEOUT)
                if self._mode == "k8s"
                else 30.0
            )
        import httpx

        deadline = time.monotonic() + timeout
        url = f"{handle.base_url}/health"
        last_err: Exception | None = None
        with httpx.Client(timeout=2.0, trust_env=False) as client:
            while time.monotonic() < deadline:
                try:
                    r = client.get(url)
                    if r.status_code == 200:
                        self._mark_status(handle.user_id, "running")
                        return
                except Exception as e:
                    last_err = e
                time.sleep(0.1)
        raise RuntimeError(f"user 容器健康检查超时: {handle.container_name} ({last_err})")

    # -------------------------------------------------------------- #
    #  SQLite helpers                                                  #
    # -------------------------------------------------------------- #

    def _upsert_row(self, user_id: str, safe: str, name: str, host: str) -> None:
        if not self._conn:
            return
        now_iso = _now_iso()
        now_ts = time.time()
        with self._lock:
            self._conn.execute(
                "INSERT INTO sandbox_registry (user_id, safe_user_id, container_name, internal_host,"
                " internal_port, status, last_active_at, created_at, updated_at) VALUES"
                " (?, ?, ?, ?, ?, 'running', ?, ?, ?)"
                " ON CONFLICT(user_id) DO UPDATE SET"
                " safe_user_id=excluded.safe_user_id,"
                " container_name=excluded.container_name,"
                " internal_host=excluded.internal_host,"
                " internal_port=excluded.internal_port,"
                " status='running',"
                " last_active_at=excluded.last_active_at,"
                " updated_at=excluded.updated_at",
                (
                    user_id,
                    safe,
                    name,
                    host,
                    settings.EIDO_USER_INTERNAL_PORT,
                    now_ts,
                    now_iso,
                    now_iso,
                ),
            )
            self._conn.commit()

    def _select_row(self, user_id: str):
        if not self._conn:
            return None
        return self._conn.execute(
            "SELECT * FROM sandbox_registry WHERE user_id = ?", (user_id,)
        ).fetchone()

    def _touch(self, user_id: str) -> None:
        if not self._conn:
            return
        with self._lock:
            self._conn.execute(
                "UPDATE sandbox_registry SET last_active_at=?, updated_at=? WHERE user_id=?",
                (time.time(), _now_iso(), user_id),
            )
            self._conn.commit()

    def _mark_status(self, user_id: str, status: str) -> None:
        if not self._conn:
            return
        with self._lock:
            self._conn.execute(
                "UPDATE sandbox_registry SET status=?, updated_at=? WHERE user_id=?",
                (status, _now_iso(), user_id),
            )
            self._conn.commit()

    def _build_handle_from_row(self, user_id: str) -> SandboxHandle:
        row = self._select_row(user_id)
        if not row:
            raise RuntimeError(f"sandbox registry 缺失 user_id={user_id}")
        return self._row_to_handle(row)

    def _row_to_handle(self, row) -> SandboxHandle:
        return SandboxHandle(
            user_id=row["user_id"],
            container_name=row["container_name"],
            internal_host=row["internal_host"],
            internal_port=int(row["internal_port"] or settings.EIDO_USER_INTERNAL_PORT),
            status=row["status"] or "unknown",
            last_active_at=float(row["last_active_at"] or 0),
        )


_instance: Optional[SandboxManager] = None


def get_sandbox_manager() -> SandboxManager:
    if _instance is None:
        raise RuntimeError("SandboxManager 尚未初始化")
    return _instance


def init_sandbox_manager(*, mode: Optional[str] = None) -> SandboxManager:
    global _instance
    _instance = SandboxManager(mode=mode)
    _instance.connect()
    return _instance
