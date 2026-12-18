"""Cross-tenant credentials and sandbox lifecycle boundaries."""

import base64
import hashlib
import hmac
import time
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from pydantic import SecretStr
from starlette.requests import Request

from app.core.auth import get_current_user_id
from app.core.config import settings
from app.core.tenant_credentials import (
    gateway_secret,
    provider_token,
    safe_user_id,
    token_secret,
    verify_provider_token,
)
from app.core.user_token import create_user_token, verify_user_token
from app.gateway.sandbox_manager import SandboxManager


@pytest.fixture
def credentials(monkeypatch):
    monkeypatch.setattr(settings, "EIDO_GATEWAY_SECRET", "gateway-master-unique-secret")
    monkeypatch.setattr(settings, "SESSION_SECRET_KEY", "session-master-unique-secret")
    monkeypatch.setattr(settings, "EIDO_USER_TOKEN_SECRET", "token-master-unique-secret")
    monkeypatch.setattr(settings, "EIDO_TRUST_GATEWAY", False)
    monkeypatch.setattr(
        settings,
        "CLAUDE_MODEL_CATALOG_JSON",
        '{"default":"test","models":[{"id":"test","model":"test-model"}]}',
    )


def test_tenant_cannot_mint_other_identity(credentials, monkeypatch):
    alice_secret = token_secret("alice")
    alice_token = create_user_token("alice")
    bob_token = create_user_token("bob")
    assert gateway_secret("alice") != gateway_secret("bob")
    assert alice_secret != gateway_secret("alice")
    monkeypatch.setattr(settings, "EIDO_TRUST_GATEWAY", True)
    monkeypatch.setattr(settings, "EIDO_USER_ID", "alice")
    monkeypatch.setattr(settings, "EIDO_USER_TOKEN_SECRET", alice_secret)
    assert verify_user_token(alice_token) == "alice"
    assert verify_user_token(create_user_token("alice")) == "alice"
    for action in (lambda: create_user_token("bob"), lambda: verify_user_token(bob_token)):
        with pytest.raises(ValueError):
            action()
    # Even hand-crafted signatures using the exposed tenant key fail at gateway.
    payload = f"bob:{int(time.time()) + 60}"
    signature = hmac.new(alice_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    forged = base64.urlsafe_b64encode(f"{payload}:{signature}".encode()).decode()
    monkeypatch.setattr(settings, "EIDO_TRUST_GATEWAY", False)
    monkeypatch.setattr(settings, "EIDO_USER_TOKEN_SECRET", "token-master-unique-secret")
    with pytest.raises(ValueError):
        verify_user_token(forged)


def test_sandbox_rejects_cookie_and_wrong_bound_identity(credentials, monkeypatch):
    monkeypatch.setattr(settings, "EIDO_TRUST_GATEWAY", True)
    monkeypatch.setattr(settings, "EIDO_USER_ID", "alice")
    monkeypatch.setattr(settings, "EIDO_GATEWAY_SECRET", "alice-secret")

    def request(user):
        return Request(
            {
                "type": "http",
                "headers": [
                    (b"x-eido-user-id", user.encode()),
                    (b"x-eido-gateway-secret", b"alice-secret"),
                ],
                "session": {"user_id": "bob"},
            }
        )

    assert get_current_user_id(request("alice")) == "alice"
    with pytest.raises(HTTPException) as caught:
        get_current_user_id(request("bob"))
    assert caught.value.status_code == 401


def test_provider_token_is_identity_and_purpose_bound(credentials):
    token = provider_token("alice")
    assert verify_provider_token(token) == "alice"
    encoded_bob = base64.urlsafe_b64encode(b"bob").decode().rstrip("=")
    for forged in (
        f"v1.{encoded_bob}.{token.split('.')[-1]}",
        "",
        "v1.invalid.no",
        gateway_secret("alice"),
    ):
        with pytest.raises(ValueError):
            verify_provider_token(forged)


def test_long_user_ids_do_not_collide():
    assert safe_user_id("a" * 48 + "1") != safe_user_id("a" * 48 + "2")


def test_gc_preserves_active_streams_and_native_tasks(tmp_path, monkeypatch):
    manager = SandboxManager(mode="local")
    manager._db_path = str(tmp_path / "registry.db")
    manager.connect()
    try:
        manager._upsert_row("alice", "alice", "eido-user-alice", "eido-user-alice")
        manager.retain("alice")
        assert not manager._stop_docker("alice", idle_before=time.time() + 1)
        manager.release("alice")
        monkeypatch.setattr(manager, "_runtime_busy", lambda _: True)
        assert not manager._stop_docker("alice", idle_before=time.time() + 1)

        # A new request during the health probe must also prevent collection.
        def became_active(user):
            manager.retain(user)
            return False

        monkeypatch.setattr(manager, "_runtime_busy", became_active)
        assert not manager._stop_docker("alice", idle_before=time.time() + 1)
    finally:
        manager.close()


@pytest.mark.asyncio
async def test_provider_relay_hides_master_and_forwards_reset(credentials, monkeypatch):
    from app.gateway import provider, sandbox_manager

    monkeypatch.setattr(settings, "ANTHROPIC_BASE_URL", "https://provider.example/anthropic")
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", SecretStr("master-only"))
    monkeypatch.setattr(settings, "ANTHROPIC_AUTH_TOKEN", SecretStr(""))
    manager = MagicMock()
    monkeypatch.setattr(sandbox_manager, "get_sandbox_manager", lambda: manager)

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"error":"rate_limit"}\n\n'

    async def handler(request):
        assert str(request.url) == "https://provider.example/anthropic/v1/messages?beta=true"
        assert request.headers["x-eido-api-key"] == "master-only"
        assert "x-api-key" not in request.headers
        assert "authorization" not in request.headers
        assert "cookie" not in request.headers
        assert await request.aread() == b"{}"
        return httpx.Response(
            429, headers={"retry-after": "10", "content-type": "text/event-stream"}, stream=Stream()
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as upstream:
        monkeypatch.setattr(provider, "get_proxy_client", lambda: upstream)
        app = FastAPI()
        app.include_router(provider.router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gateway"
        ) as client:
            denied = await client.post("/provider/v1/messages", json={})
            assert denied.status_code == 401
            denied_path = await client.post(
                "/provider/arbitrary",
                headers={"authorization": "Bearer " + provider_token("alice")},
            )
            assert denied_path.status_code == 404
            response = await client.post(
                "/provider/v1/messages?beta=true",
                content=b"{}",
                headers={
                    "authorization": "Bearer " + provider_token("alice"),
                    "cookie": "secret=bad",
                },
            )
            assert response.status_code == 429
            assert response.headers["retry-after"] == "10"
            assert "rate_limit" in response.text
    manager.retain.assert_called_once_with("alice")
    manager.release.assert_called_once_with("alice")


@pytest.mark.asyncio
async def test_provider_relay_uses_selected_model_credentials(credentials, monkeypatch):
    from app.gateway import provider, sandbox_manager

    monkeypatch.setattr(settings, "ANTHROPIC_BASE_URL", "https://global.example")
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", SecretStr("global-key"))
    monkeypatch.setattr(settings, "ANTHROPIC_AUTH_TOKEN", SecretStr(""))
    monkeypatch.setattr(settings, "ANTHROPIC_MODEL", "")
    monkeypatch.setattr(
        settings,
        "CLAUDE_MODEL_CATALOG_JSON",
        '{"default":"glm","models":['
        '{"id":"glm","model":"glm-5.3"},'
        '{"id":"deepseek","model":"deepseek-chat","provider":{'
        '"base_url":"https://deepseek.example/anthropic",'
        '"auth_token":"deepseek-secret"}}]}',
    )
    manager = MagicMock()
    monkeypatch.setattr(sandbox_manager, "get_sandbox_manager", lambda: manager)

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"ok":true}'

    async def handler(request):
        assert str(request.url) == "https://deepseek.example/anthropic/v1/messages"
        assert request.headers["authorization"] == "Bearer deepseek-secret"
        assert "x-eido-api-key" not in request.headers
        return httpx.Response(200, stream=Stream())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as upstream:
        monkeypatch.setattr(provider, "get_proxy_client", lambda: upstream)
        app = FastAPI()
        app.include_router(provider.router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gateway"
        ) as client:
            response = await client.post(
                "/provider/deepseek/v1/messages",
                content=b"{}",
                headers={"authorization": "Bearer " + provider_token("alice")},
            )

    assert response.status_code == 200
    manager.retain.assert_called_once_with("alice")
    manager.release.assert_called_once_with("alice")


@pytest.mark.asyncio
async def test_provider_relay_forwards_langfuse_tracing_headers(credentials, monkeypatch):
    from app.gateway import provider, sandbox_manager

    monkeypatch.setattr(settings, "ANTHROPIC_BASE_URL", "https://provider.example/anthropic")
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", SecretStr("master-only"))
    monkeypatch.setattr(settings, "ANTHROPIC_AUTH_TOKEN", SecretStr(""))
    manager = MagicMock()
    monkeypatch.setattr(sandbox_manager, "get_sandbox_manager", lambda: manager)

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"ok":true}'

    async def handler(request):
        assert request.headers["langfuse_session_id"] == "sess-123"
        assert request.headers["langfuse_trace_user_id"] == "alice"
        # 白名单之外的头部（如 cookie 与其他自定义头）仍被剥离。
        assert "cookie" not in request.headers
        assert "x-arbitrary" not in request.headers
        return httpx.Response(200, stream=Stream())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as upstream:
        monkeypatch.setattr(provider, "get_proxy_client", lambda: upstream)
        app = FastAPI()
        app.include_router(provider.router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gateway"
        ) as client:
            response = await client.post(
                "/provider/v1/messages",
                content=b"{}",
                headers={
                    "authorization": "Bearer " + provider_token("alice"),
                    "langfuse_session_id": "sess-123",
                    "langfuse_trace_user_id": "alice",
                    "cookie": "secret=bad",
                    "x-arbitrary": "should-be-stripped",
                },
            )

    assert response.status_code == 200
    manager.retain.assert_called_once_with("alice")
    manager.release.assert_called_once_with("alice")


@pytest.mark.asyncio
async def test_scheduled_script_is_forwarded_to_owner_container(monkeypatch):
    from unittest.mock import AsyncMock

    from app.gateway import proxy, sandbox_manager
    from app.services.tasks import executor as task_executor
    from app.services.tasks import script_runner

    handle = object()
    manager = MagicMock()
    manager.ensure_running = AsyncMock(return_value=handle)
    monkeypatch.setattr(sandbox_manager, "get_sandbox_manager", lambda: manager)
    response = httpx.Response(
        200,
        json={"returncode": 0, "stdout": "tenant result", "stderr": ""},
        request=httpx.Request("POST", "http://tenant"),
    )
    forwarded = AsyncMock(return_value=response)
    monkeypatch.setattr(proxy, "proxy_internal_post", forwarded)
    monkeypatch.setattr(settings, "EIDO_TRUST_GATEWAY", False)
    monkeypatch.setattr(settings, "EIDO_SANDBOX_MODE", "docker")
    monkeypatch.setattr(task_executor, "_append_task_message", AsyncMock())
    local = AsyncMock(side_effect=AssertionError("must never execute on gateway"))
    monkeypatch.setattr(script_runner, "run_script", local)
    await task_executor._execute_script(
        {
            "user_id": "alice",
            "type": "script",
            "params": {"script_path": "/bin/echo", "args": ["hello"]},
        },
        "session1",
    )
    manager.ensure_running.assert_awaited_once_with("alice")
    assert forwarded.call_args.kwargs["json_body"] == {
        "session_id": "session1",
        "command": ["/bin/echo", "hello"],
    }
    local.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/v1/chat/chat", "/api/v1/chat/completions"])
async def test_public_api_key_routes_chat_to_owner_without_forwarding_key(
    credentials, monkeypatch, path
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.core.api_key import issue_api_key
    from app.gateway import proxy, router_user, sandbox_manager

    monkeypatch.setattr(settings, "AUTH_DISABLED", False)
    key = issue_api_key("alice")
    manager = MagicMock()
    manager.ensure_running = AsyncMock(
        return_value=SimpleNamespace(user_id="alice", base_url="http://alice-runtime")
    )
    monkeypatch.setattr(router_user, "get_sandbox_manager", lambda: manager)
    monkeypatch.setattr(sandbox_manager, "get_sandbox_manager", lambda: manager)

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type":"content","content":"hello"}\n\ndata: [DONE]\n\n'

    async def handler(request):
        assert str(request.url) == f"http://alice-runtime{path}"
        assert request.headers["x-eido-user-id"] == "alice"
        assert request.headers["x-eido-gateway-secret"] == gateway_secret("alice")
        assert "x-eido-api-key" not in request.headers
        assert await request.aread() == b"{}"
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream", "X-Session-Id": "external-id"},
            stream=Stream(),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as upstream:
        monkeypatch.setattr(proxy, "get_proxy_client", lambda: upstream)
        app = FastAPI()
        app.include_router(router_user.router, prefix="/api/v1")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://eido"
        ) as client:
            response = await client.post(
                path,
                headers={"X-EIDO-API-Key": key, "X-Eido-User-Id": "bob"},
                json={},
            )

    assert response.status_code == 200
    assert response.headers["x-session-id"] == "external-id"
    assert 'data: {"type":"content","content":"hello"}' in response.text
    assert "data: [DONE]" in response.text
    manager.ensure_running.assert_awaited_once_with("alice")
    manager.release.assert_called_once_with("alice")
