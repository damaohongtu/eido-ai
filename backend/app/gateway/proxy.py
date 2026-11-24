"""
Reverse proxy helpers — gateway → per-user sandbox container.

特性：
- 透传 SSE（text/event-stream）：禁止缓冲、保留 transport 流式，header 设置 X-Accel-Buffering: no
- 透传 multipart 上传与文件下载（流式 read/write，避免内存放大）
- 注入 X-Eido-User-Id + X-Eido-Gateway-Secret，供 user 容器走"信任网关头"分支
- 复用 httpx.AsyncClient 单例（连接池长期复用，避免 SSE 期间连接频繁重建）
"""

from __future__ import annotations

import logging
from contextlib import AsyncExitStack, aclosing
from typing import AsyncIterator, Optional

import httpx
from anyio import move_on_after
from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from app.core.api_key import API_KEY_HEADER
from app.core.logging_context import TRACE_ID_HEADER, get_trace_id
from app.core.tenant_credentials import gateway_secret
from app.gateway.sandbox_manager import SandboxHandle

logger = logging.getLogger(__name__)


_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}


_client: Optional[httpx.AsyncClient] = None
_observer_client: Optional[httpx.AsyncClient] = None
_OBSERVER_TOTAL_LIMIT = 32
_OBSERVER_USER_LIMIT = 4
_OBSERVER_READ_TIMEOUT = 45.0  # The sandbox emits a heartbeat every 12 seconds.
_observers: dict[str, int] = {}


def get_proxy_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        timeout = httpx.Timeout(connect=5.0, read=None, write=60.0, pool=5.0)
        limits = httpx.Limits(max_connections=200, max_keepalive_connections=64)
        _client = httpx.AsyncClient(
            timeout=timeout, limits=limits, follow_redirects=False, trust_env=False
        )
    return _client


def get_observer_client() -> httpx.AsyncClient:
    global _observer_client
    if _observer_client is None:
        _observer_client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=5.0, read=_OBSERVER_READ_TIMEOUT, write=60.0, pool=5.0),
            limits=httpx.Limits(max_connections=_OBSERVER_TOTAL_LIMIT),
            follow_redirects=False,
            trust_env=False,
        )
    return _observer_client


async def close_proxy_client() -> None:
    global _client, _observer_client
    async with AsyncExitStack() as cleanup:
        for client in (_client, _observer_client):
            if client is not None:
                cleanup.push_async_callback(client.aclose)
        _client = _observer_client = None


_STRIP_INCOMING = {
    "cookie",
    API_KEY_HEADER.lower(),
    # 防客户端伪造受信网关头：必须由 gateway 重新注入
    "x-eido-user-id",
    "x-eido-gateway-secret",
    "x-eido-user-token",
    "x-forwarded-user",
}


def _filter_request_headers(request: Request) -> dict[str, str]:
    headers: dict[str, str] = {}
    for k, v in request.headers.items():
        lk = k.lower()
        if lk in _HOP_BY_HOP:
            continue
        if lk in _STRIP_INCOMING:
            continue
        headers[k] = v
    return headers


def _filter_response_headers(resp: httpx.Response) -> dict[str, str]:
    headers: dict[str, str] = {}
    for k, v in resp.headers.items():
        if k.lower() in _HOP_BY_HOP:
            continue
        # Raw streams retain encoding; buffered responses remove it after decoding.
        headers[k] = v
    return headers


def inject_trust_headers(headers: dict[str, str], user_id: str) -> dict[str, str]:
    """给透传到 user 容器的请求注入受信网关头。"""
    headers = {k: v for k, v in headers.items() if k.lower() not in _STRIP_INCOMING}
    headers["X-Eido-User-Id"] = user_id
    headers["X-Eido-Gateway-Secret"] = gateway_secret(user_id)
    headers.setdefault("X-Forwarded-User", user_id)
    return headers


async def _aiter_request_body(request: Request) -> AsyncIterator[bytes]:
    async for chunk in request.stream():
        if chunk:
            yield chunk


class _ProxyStream(StreamingResponse):
    def __init__(
        self, upstream: httpx.Response, headers: dict[str, str], cleanup: AsyncExitStack
    ) -> None:
        super().__init__(upstream.aiter_raw(), status_code=upstream.status_code, headers=headers)
        self._cleanup = cleanup.pop_all()

    async def stream_response(self, send: Send) -> None:
        async with aclosing(self.body_iterator):
            await super().stream_response(send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._cleanup.aclose()


async def _close_upstream(upstream: httpx.Response) -> None:
    with move_on_after(5, shield=True):
        await upstream.aclose()


def _admit_observer(user_id: str) -> None:
    # Admission and release do not await; both run on the gateway event loop.
    count = _observers.get(user_id, 0)
    if count >= _OBSERVER_USER_LIMIT:
        raise HTTPException(429, "Too many reconnect observers for this user")
    if sum(_observers.values()) >= _OBSERVER_TOTAL_LIMIT:
        raise HTTPException(503, "Reconnect observer capacity reached")
    _observers[user_id] = count + 1


def _release_observer(user_id: str) -> None:
    count = _observers[user_id]
    if count == 1:
        del _observers[user_id]
    else:
        _observers[user_id] = count - 1


async def proxy_chat_observer(request: Request, user_id: str) -> Response:
    from app.gateway.sandbox_manager import get_sandbox_manager

    async with AsyncExitStack() as cleanup:
        _admit_observer(user_id)
        cleanup.callback(_release_observer, user_id)
        handle = await get_sandbox_manager().ensure_running(user_id)
        return await _proxy_request(
            request, handle, "/api/v1/chat/stream", get_observer_client(), cleanup
        )


async def proxy_request(
    request: Request,
    handle: SandboxHandle,
    *,
    upstream_path: str,
) -> Response:
    """通用反代：根据上游响应头自动选择 streaming 或 buffered 模式。"""
    async with AsyncExitStack() as cleanup:
        return await _proxy_request(request, handle, upstream_path, get_proxy_client(), cleanup)


async def _proxy_request(
    request: Request,
    handle: SandboxHandle,
    upstream_path: str,
    client: httpx.AsyncClient,
    cleanup: AsyncExitStack,
) -> Response:
    upstream_url = f"{handle.base_url}{upstream_path}"
    if request.url.query:
        upstream_url = f"{upstream_url}?{request.url.query}"

    headers = inject_trust_headers(_filter_request_headers(request), handle.user_id)
    # The gateway may have generated the ID when the client did not supply one.
    # Forward the resolved value so gateway and user-runtime logs correlate.
    headers[TRACE_ID_HEADER] = get_trace_id()
    headers["Accept-Encoding"] = "identity"
    method = request.method.upper()

    body_iter: AsyncIterator[bytes] | None = None
    if method not in ("GET", "HEAD", "DELETE"):
        body_iter = _aiter_request_body(request)

    from app.gateway.sandbox_manager import get_sandbox_manager

    manager = get_sandbox_manager()
    # retain increments before touching the registry, which can itself fail.
    cleanup.callback(manager.release, handle.user_id)
    manager.retain(handle.user_id)
    upstream_resp = await _send_upstream(client, method, upstream_url, headers, body_iter, handle)
    cleanup.push_async_callback(_close_upstream, upstream_resp)
    return await _proxy_response(upstream_resp, cleanup)


async def _send_upstream(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    headers: dict[str, str],
    body: AsyncIterator[bytes] | None,
    handle: SandboxHandle,
) -> httpx.Response:
    try:
        req = client.build_request(method=method, url=url, headers=headers, content=body)
        return await client.send(req, stream=True)
    except httpx.ConnectError as e:
        from app.gateway.sandbox_manager import get_sandbox_manager

        get_sandbox_manager().invalidate_health(handle.user_id)
        logger.warning(f"sandbox 不可达 {url}: {e}")
        raise HTTPException(status_code=502, detail=f"sandbox 不可达: {e}") from e
    except httpx.HTTPError as e:
        logger.warning(f"代理失败 {url}: {e}")
        raise HTTPException(status_code=502, detail=f"代理失败: {e}") from e


async def _proxy_response(upstream_resp: httpx.Response, cleanup: AsyncExitStack) -> Response:
    response_headers = _filter_response_headers(upstream_resp)

    upstream_ct = upstream_resp.headers.get("content-type", "")
    is_event_stream = "text/event-stream" in upstream_ct
    is_file_response = "content-disposition" in upstream_resp.headers
    try:
        content_length = int(upstream_resp.headers.get("content-length", "0"))
    except ValueError:
        content_length = 0
    streaming = is_event_stream or is_file_response or content_length > 1024 * 1024

    if streaming:
        if is_event_stream:
            # SSE 必须的几条 header
            response_headers.setdefault("cache-control", "no-store, no-transform")
            response_headers["X-Accel-Buffering"] = "no"
            response_headers.setdefault("Connection", "keep-alive")

        return _ProxyStream(upstream_resp, response_headers, cleanup)

    body = await upstream_resp.aread()
    response_headers.pop("content-encoding", None)
    return Response(content=body, status_code=upstream_resp.status_code, headers=response_headers)


async def proxy_internal_post(
    handle: SandboxHandle,
    *,
    upstream_path: str,
    json_body: Optional[dict] = None,
    user_id: Optional[str] = None,
) -> httpx.Response:
    """用于调度器内部触发：完整缓冲消费上游响应。"""
    headers = inject_trust_headers({}, user_id or handle.user_id)
    headers["Content-Type"] = "application/json"
    upstream_url = f"{handle.base_url}{upstream_path}"
    client = get_proxy_client()
    from app.gateway.sandbox_manager import get_sandbox_manager

    manager = get_sandbox_manager()
    manager.retain(handle.user_id)
    try:
        return await client.post(upstream_url, json=json_body or {}, headers=headers)
    finally:
        manager.release(handle.user_id)
