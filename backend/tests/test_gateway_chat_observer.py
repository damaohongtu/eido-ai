"""Exercise observer admission and cleanup with in-process upstreams only."""

import asyncio
from collections import Counter
from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException, Request

from app.gateway import proxy, router_user, sandbox_manager


class Upstream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.closed = 0
        self.sent = False

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self

    async def __anext__(self) -> bytes:
        if self.sent:
            raise StopAsyncIteration
        self.sent = True
        return b": ping\n\n"

    async def aclose(self) -> None:
        self.closed += 1


class Manager:
    def __init__(self) -> None:
        self.leases: Counter[str] = Counter()
        self.ensure_running = AsyncMock(side_effect=self.handle)
        self.invalidate_health = lambda user_id: None

    @staticmethod
    def handle(user_id: str) -> SimpleNamespace:
        return SimpleNamespace(user_id=user_id, base_url="http://sandbox.test")

    def retain(self, user_id: str) -> None:
        self.leases[user_id] += 1

    def release(self, user_id: str) -> None:
        assert self.leases[user_id] > 0
        self.leases[user_id] -= 1


def observer_request() -> Request:
    return Request(
        {
            "type": "http",
            "asgi": {"spec_version": "2.4"},
            "method": "GET",
            "path": "/api/v1/chat/stream",
            "headers": [(b"x-eido-user-id", b"untrusted")],
            "query_string": b"session_id=session&assistant_message_id=reply",
        }
    )


async def receive() -> dict:
    return {"type": "http.disconnect"}


@pytest.fixture
async def observer_pool(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SimpleNamespace]:
    manager = Manager()
    streams: list[Upstream] = []
    requests: list[httpx.Request] = []

    async def transport(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        stream = Upstream()
        streams.append(stream)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

    monkeypatch.setattr(proxy, "_OBSERVER_TOTAL_LIMIT", 3)
    monkeypatch.setattr(proxy, "_OBSERVER_USER_LIMIT", 2)
    monkeypatch.setattr(proxy, "_observer_client", None)
    monkeypatch.setattr(proxy, "_client", None)
    monkeypatch.setattr(sandbox_manager, "get_sandbox_manager", lambda: manager)
    monkeypatch.setattr(proxy, "gateway_secret", lambda user_id: f"test-{user_id}")
    original_client = httpx.AsyncClient

    def fake_client(**kwargs: object) -> httpx.AsyncClient:
        return original_client(transport=httpx.MockTransport(transport), **kwargs)

    monkeypatch.setattr(proxy.httpx, "AsyncClient", fake_client)
    try:
        yield SimpleNamespace(manager=manager, streams=streams, requests=requests)
    finally:
        await proxy.close_proxy_client()


async def test_admission_allows_multiple_tabs_and_isolates_legacy_requests(observer_pool) -> None:
    request = observer_request()
    open_stream = router_user.proxy_chat_stream
    streams = [await open_stream(request, "alice") for _ in range(2)]
    with pytest.raises(HTTPException) as per_user:
        await open_stream(request, "alice")
    assert per_user.value.status_code == 429
    streams.append(await open_stream(request, "bob"))
    with pytest.raises(HTTPException) as overall:
        await open_stream(request, "carol")
    assert overall.value.status_code == 503
    assert observer_pool.manager.ensure_running.await_count == 3
    assert observer_pool.requests[0].headers["x-eido-user-id"] == "alice"
    assert observer_pool.requests[0].url.params["assistant_message_id"] == "reply"
    assert observer_pool.requests[0].extensions["timeout"]["read"] > 12

    legacy = await proxy.proxy_request(request, Manager.handle("carol"), upstream_path="/legacy")
    assert observer_pool.requests[-1].extensions["timeout"]["read"] is None
    assert proxy._observer_client is not proxy._client
    send = AsyncMock()
    await legacy(request.scope, receive, send)
    await streams.pop(0)(request.scope, receive, send)
    streams.append(await open_stream(request, "carol"))
    for stream in streams:
        await stream(request.scope, receive, send)
    assert not any(observer_pool.manager.leases.values())
    assert all(stream.closed == 1 for stream in observer_pool.streams)
    observer = proxy._observer_client
    await proxy.close_proxy_client()
    assert observer.is_closed


@pytest.mark.parametrize("phase", ["headers", "body", "cancel", "upstream"])
async def test_admission_and_lease_release_on_failure(
    observer_pool, monkeypatch, phase: str
) -> None:
    monkeypatch.setattr(proxy, "_OBSERVER_USER_LIMIT", 1)
    request = observer_request()
    if phase == "upstream":
        client = proxy.get_observer_client()
        with monkeypatch.context() as patch:
            patch.setattr(client, "send", AsyncMock(side_effect=httpx.ConnectError("offline")))
            with pytest.raises(HTTPException) as failed:
                await router_user.proxy_chat_stream(request, "alice")
            assert failed.value.status_code == 502
    else:
        response = await router_user.proxy_chat_stream(request, "alice")
        sending = asyncio.Event()

        async def fail_send(message: dict) -> None:
            if phase == "cancel":
                sending.set()
                await asyncio.Future()
            elif phase == "headers" or message["type"] == "http.response.body":
                raise OSError("send failed")

        if phase == "cancel":
            task = asyncio.create_task(response(request.scope, receive, fail_send))
            await asyncio.wait_for(sending.wait(), timeout=1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            from starlette.requests import ClientDisconnect

            with pytest.raises(ClientDisconnect):
                await response(request.scope, receive, fail_send)
        assert observer_pool.streams[0].closed == 1

    assert observer_pool.manager.leases["alice"] == 0
    response = await router_user.proxy_chat_stream(request, "alice")
    await response(request.scope, receive, AsyncMock())
    assert observer_pool.manager.leases["alice"] == 0


async def test_cancel_while_waiting_for_upstream_headers(observer_pool, monkeypatch) -> None:
    waiting = asyncio.Event()

    async def wait_for_headers(*args: object, **kwargs: object) -> httpx.Response:
        waiting.set()
        await asyncio.Future()
        raise AssertionError("expected cancellation")

    client = proxy.get_observer_client()
    with monkeypatch.context() as patch:
        patch.setattr(client, "send", wait_for_headers)
        task = asyncio.create_task(router_user.proxy_chat_stream(observer_request(), "alice"))
        await asyncio.wait_for(waiting.wait(), timeout=1)
        assert observer_pool.manager.leases["alice"] == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert observer_pool.manager.leases["alice"] == 0
    assert not proxy._observers


async def test_response_header_preparation_failure_releases_resources(
    observer_pool, monkeypatch
) -> None:
    def fail_headers(upstream: httpx.Response) -> dict[str, str]:
        raise ValueError("cannot prepare headers")

    monkeypatch.setattr(proxy, "_filter_response_headers", fail_headers)
    with pytest.raises(ValueError, match="cannot prepare headers"):
        await router_user.proxy_chat_stream(observer_request(), "alice")
    assert observer_pool.streams[0].closed == 1
    assert observer_pool.manager.leases["alice"] == 0
    assert not proxy._observers
