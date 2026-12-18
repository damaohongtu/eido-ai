"""Gateway persistence, tenant isolation and legacy chat model contracts."""

import json
from contextlib import contextmanager
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.api.v1.endpoints import chat, models
from app.core.auth import get_current_user_id
from app.core.config import settings
from app.core.tenant_credentials import provider_token
from app.services import model_settings as service
from app.services.model_network import provider_request
from tests import test_project_api


@pytest.fixture
def setup_models(tmp_path, monkeypatch):
    for name, value in {
        "EIDO_TRUST_GATEWAY": False,
        "EIDO_DATA_ROOT": str(tmp_path),
        "EIDO_USER_MODELS_FILE": "",
        "ANTHROPIC_MODEL": "",
        "EIDO_GATEWAY_SECRET": "test-gateway-master",
        "ANTHROPIC_API_KEY": SecretStr("platform-secret"),
        "CLAUDE_MODEL_CATALOG_JSON": json.dumps(
            {
                "default": "platform",
                "models": [{"id": "platform", "label": "Platform", "model": "platform-model"}],
            }
        ),
    }.items():
        monkeypatch.setattr(settings, name, value)
    store = service.ModelSettingsStore(tmp_path)
    monkeypatch.setattr(service, "_store", store)
    yield tmp_path
    store.close()


def data(**changes):
    return {
        "label": "My model",
        "model": "custom-model",
        "description": "",
        "base_url": "https://custom.example/anthropic",
        "api_key": "personal-secret",
        "auth_mode": "api_key",
        "small_fast_model": "",
        "enabled": True,
        **changes,
    }


@contextmanager
def project_api_harness(tmp_path, monkeypatch):
    fixture = test_project_api.project_api.__wrapped__(tmp_path, monkeypatch)
    harness = next(fixture)
    try:
        yield harness
    finally:
        fixture.close()
        harness.store.close()


@pytest.fixture
def client(setup_models):
    app = FastAPI()
    app.include_router(models.router, prefix="/models")
    app.include_router(chat.router, prefix="/chat")
    identity = {"user": "alice"}
    app.dependency_overrides[get_current_user_id] = lambda: identity["user"]
    with TestClient(app) as client:
        yield client, identity


def test_encrypted_redacted_isolated_and_durable(client, setup_models):
    client, identity = client
    created = client.post("/models", json=data())
    assert created.status_code == 200, created.text
    model_id = created.json()["id"]
    assert "personal-secret" not in created.text
    assert created.json()["settings"]["default"] == "platform"
    client.put("/models/default", json={"model": model_id}).raise_for_status()
    assert client.get("/chat/models").json()["default"] == model_id
    identity["user"] = "bob"
    assert client.put("/models/default", json={"model": model_id}).status_code == 400
    assert client.put("/models/" + model_id, json=data()).status_code == 404
    assert client.delete("/models/" + model_id).status_code == 404
    assert client.get("/chat/models").json()["default"] == "platform"
    assert model_id not in client.get("/models/settings").text
    reopened = service.ModelSettingsStore(setup_models)
    assert reopened.read("alice")["default"] == model_id
    assert reopened.read("alice")["models"][0]["api_key"] == "personal-secret"
    reopened.close()
    for filename in ["model_settings.db", "model_settings.db-wal"]:
        path = setup_models / filename
        if path.exists():
            assert b"personal-secret" not in path.read_bytes()


def test_edit_retains_key_and_new_url_requires_new_key(client):
    client, _ = client
    model_id = client.post("/models", json=data()).json()["id"]
    assert (
        client.put("/models/" + model_id, json=data(api_key="", label="Renamed")).status_code == 200
    )
    assert service.effective_catalog("alice").find(model_id).provider.api_key == "personal-secret"
    assert (
        client.put(
            "/models/" + model_id, json=data(api_key="", base_url="https://other.example")
        ).status_code
        == 400
    )
    assert (
        client.put(
            "/models/" + model_id, json=data(api_key="new", base_url="https://other.example")
        ).status_code
        == 200
    )
    env = (
        service.effective_catalog("alice").find(model_id).provider.apply(settings.claude_agent_env)
    )
    assert env["ANTHROPIC_API_KEY"] == "new" and "ANTHROPIC_AUTH_TOKEN" not in env
    assert client.post("/models", json=data(api_key="")).status_code == 400
    assert (
        client.post("/models", json=data(base_url="https://user:pass@custom.example")).status_code
        == 400
    )
    assert client.post("/models", json=data(model="  ")).status_code == 422


def test_admin_precedence_and_no_restart_overwrite(setup_models, monkeypatch):
    path = setup_models / "users.yaml"
    path.write_text(
        json.dumps(
            {
                "users": {
                    "alice": {
                        "default": "work",
                        "models": [
                            {
                                "id": "work",
                                "model": "work-model",
                                "provider": {
                                    "base_url": "https://work.example",
                                    "api_key_env": "WORK_MODEL_KEY",
                                },
                            }
                        ],
                    }
                }
            }
        )
    )
    monkeypatch.setenv("WORK_MODEL_KEY", "work-secret")
    monkeypatch.setattr(settings, "EIDO_USER_MODELS_FILE", str(path))
    service.validate_startup_models()
    assert service.effective_catalog("alice").default == "assigned.work"
    assert service.effective_catalog("bob").default == "platform"
    model_id = service.save_personal("alice", data())
    service.set_default("alice", model_id)
    service.validate_startup_models()
    assert service.effective_catalog("alice").default == model_id
    public = str(service.effective_catalog("alice").sandbox())
    assert all(
        value not in public
        for value in ["work-secret", "personal-secret", "work.example", "custom.example"]
    )
    service.delete_personal("alice", model_id)
    assert service.effective_catalog("alice").default == "assigned.work"
    service.set_default("alice", "platform")
    service.set_default("alice", None)
    assert service.effective_catalog("alice").default == "assigned.work"
    path.write_text('{"users":{}}')
    assert service.effective_catalog("alice").default == "platform"


def test_disabled_explicit_model_never_falls_back(client):
    client, _ = client
    model_id = client.post("/models", json=data()).json()["id"]
    client.put("/models/default", json={"model": model_id})
    client.put("/models/" + model_id, json=data(api_key="", enabled=False)).raise_for_status()
    assert client.get("/chat/models").json()["default"] == "platform"
    assert model_id not in client.get("/chat/models").text
    with pytest.raises(ValueError):
        service.effective_catalog("alice").find(model_id)
    assert client.get("/models/settings").json()["models"][-1]["enabled"] is False


def test_chat_optional_model_compatibility(setup_models, tmp_path, monkeypatch):
    with project_api_harness(tmp_path, monkeypatch) as h:
        uid = h.identity["user_id"]
        personal = service.save_personal(uid, data())
        service.set_default(uid, personal)
        first = h.client.post("/api/v1/sessions/", json={}).json()
        assert first["model"] == personal
        service.set_default(uid, "platform")

        def send(endpoint, session_id, model=None, reply="reply1"):
            body = {
                "session_id": session_id,
                "assistant_message_id": reply,
                "messages": [{"role": "user", "content": "hello"}],
            }
            if model is not None:
                body["model"] = model
            return h.client.post("/api/v1/chat/" + endpoint, json=body)

        assert send("chat", first["id"]).status_code == 200
        assert h.chat_service.model == personal
        assert send("chat", first["id"], "platform", "reply2").status_code == 200
        assert h.chat_service.model == "platform"
        assert h.store.get_session(uid, first["id"])["model"] == "platform"
        assert send("completions", "external-new").status_code == 200
        assert h.chat_service.model == "platform"
        assert send("completions", "external-custom", personal).status_code == 200
        assert h.chat_service.model == personal
        assert send("completions", "invalid", "another-users-model").status_code == 400
        service.delete_personal(uid, personal)
        assert send("chat", first["id"], personal, "reply3").status_code == 400


@pytest.mark.asyncio
async def test_dynamic_runtime_catalog_has_no_secrets(setup_models, monkeypatch):
    model_id = service.save_personal("alice", data())
    service.set_default("alice", model_id)
    app = FastAPI()
    app.include_router(models.router, prefix="/models")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway"
    ) as client:
        assert (await client.get("/models/runtime")).status_code == 401
        response = await client.get(
            "/models/runtime", headers={"Authorization": "Bearer " + provider_token("alice")}
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["default"] == model_id
        assert "personal-secret" not in response.text and "base_url" not in response.text
    original = httpx.AsyncClient

    async def handler(request):
        assert request.headers["authorization"] == "Bearer runtime-token"
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(settings, "EIDO_TRUST_GATEWAY", True)
    monkeypatch.setattr(settings, "EIDO_USER_ID", "alice")
    monkeypatch.setattr(settings, "EIDO_MODEL_CONFIG_URL", "http://gateway/models/runtime")
    monkeypatch.setattr(settings, "ANTHROPIC_AUTH_TOKEN", SecretStr("runtime-token"))
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handler), **kw)
    )
    assert (await service.fetch_catalog("alice")).default == model_id
    payload["default"] = "platform"
    assert (await service.fetch_catalog("alice")).default == "platform"
    with pytest.raises(RuntimeError, match="不能保存"):
        service.get_model_settings_store()
    with pytest.raises(ValueError):
        await service.fetch_catalog("bob")


@pytest.mark.asyncio
async def test_personal_network_guard_and_pinning(setup_models, monkeypatch):
    model_id = service.save_personal("alice", data(base_url="http://127.0.0.1:19431"))
    spec = service.effective_catalog("alice").find(model_id)
    monkeypatch.setattr(settings, "EIDO_MODEL_ALLOWED_HOSTS", "")
    async with httpx.AsyncClient() as client:
        with pytest.raises(ValueError, match="受限网络"):
            await provider_request(client, spec, "POST", "v1/messages")
        monkeypatch.setattr(settings, "EIDO_MODEL_ALLOWED_HOSTS", "127.0.0.1:19431")
        request = await provider_request(
            client,
            spec,
            "POST",
            "v1/messages",
            headers={
                "authorization": "Bearer caller-token",
                "x-api-key": "caller-key",
                "x-eido-api-key": "caller-platform-key",
            },
        )
        assert request.headers["x-api-key"] == "personal-secret"
        assert "authorization" not in request.headers
        assert "x-eido-api-key" not in request.headers
        assert request.headers["host"] == "127.0.0.1:19431"
        assert request.extensions["sni_hostname"] == "127.0.0.1"


@pytest.mark.asyncio
async def test_platform_header_and_assigned_runtime_isolation(setup_models, monkeypatch):
    platform = service.effective_catalog("alice").find("platform")
    async with httpx.AsyncClient() as client:
        request = await provider_request(client, platform, "POST", "v1/messages")
        assert request.headers["x-api-key"] == "platform-secret"
        assert "x-eido-api-key" not in request.headers
        request = await provider_request(
            client, platform, "POST", "v1/messages", legacy_key_header=True
        )
        assert request.headers["x-eido-api-key"] == "platform-secret"
        assert "x-api-key" not in request.headers

    path = setup_models / "users.yaml"
    path.write_text(
        json.dumps(
            {
                "users": {
                    "alice": {
                        "models": [
                            {
                                "id": "work",
                                "model": "work-model",
                                "provider": {
                                    "base_url": "https://work.example",
                                    "api_key": "work-key",
                                },
                            }
                        ]
                    }
                }
            }
        )
    )
    monkeypatch.setattr(settings, "EIDO_USER_MODELS_FILE", str(path))
    assigned = service.effective_catalog("alice").find("assigned.work")
    env = assigned.agent_env(
        {
            "ANTHROPIC_BASE_URL": "http://gateway/provider",
            "ANTHROPIC_AUTH_TOKEN": "runtime-token",
            "ANTHROPIC_SMALL_FAST_MODEL": "platform-fast",
        },
        relay=True,
    )
    assert env["ANTHROPIC_BASE_URL"].endswith("/assigned.work")
    assert env["ANTHROPIC_MODEL"] == "work-model"
    assert "ANTHROPIC_SMALL_FAST_MODEL" not in env
    async with httpx.AsyncClient() as client:
        request = await provider_request(client, assigned, "POST", "v1/messages")
        assert request.headers["x-api-key"] == "work-key"
        assert "x-eido-api-key" not in request.headers


@pytest.mark.asyncio
async def test_relay_owner_and_personal_credentials(setup_models, monkeypatch):
    from app.gateway import provider, sandbox_manager

    model_id = service.save_personal("alice", data(base_url="http://127.0.0.1:19431"))
    monkeypatch.setattr(settings, "EIDO_MODEL_ALLOWED_HOSTS", "127.0.0.1:19431")
    monkeypatch.setattr(sandbox_manager, "get_sandbox_manager", lambda: MagicMock())
    captured = []

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"data: [DONE]\n\n"

    async def upstream(request):
        captured.append(request)
        return httpx.Response(200, stream=Stream())

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as target:
        monkeypatch.setattr(provider, "get_proxy_client", lambda: target)
        app = FastAPI()
        app.include_router(provider.router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gateway"
        ) as client:
            for uid, status in [("bob", 404), ("alice", 200)]:
                response = await client.post(
                    "/provider/" + model_id + "/v1/messages",
                    headers={"Authorization": "Bearer " + provider_token(uid)},
                    json={"model": "custom-model"},
                )
                assert response.status_code == status, response.text
            wrong = await client.post(
                "/provider/" + model_id + "/v1/messages",
                headers={"Authorization": "Bearer " + provider_token("alice")},
                json={"model": "other-model"},
            )
            assert wrong.status_code == 400
    assert len(captured) == 1
    assert captured[0].headers["x-api-key"] == "personal-secret"
    assert "platform-secret" not in str(captured[0].headers)


def test_empty_global_credentials_still_inject_runtime_relay(setup_models, monkeypatch):
    from app.gateway.sandbox_manager import SandboxManager

    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", SecretStr(""))
    monkeypatch.setattr(settings, "ANTHROPIC_AUTH_TOKEN", SecretStr(""))
    env = SandboxManager(mode="local")._build_user_env("alice")
    assert env["ANTHROPIC_AUTH_TOKEN"] == provider_token("alice")
    assert env["EIDO_MODEL_CONFIG_URL"].endswith("/api/v1/models/runtime")
    assert "CLAUDE_MODEL_CATALOG_JSON" not in env
    assert "ANTHROPIC_API_KEY" not in env
