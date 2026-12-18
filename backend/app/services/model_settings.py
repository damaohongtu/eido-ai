"""Gateway-owned encrypted personal models and administrator-assigned defaults.

User runtimes obtain a fresh, credential-free catalog over the gateway API. They
never instantiate this store or persist the catalog in their data volume.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import uuid
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path

import httpx
import yaml
from cryptography.fernet import Fernet
from fastapi import Depends, HTTPException

from app.core.auth import get_current_user_id
from app.core.config import settings
from app.services.claude.models import (
    _MODEL_ID_RE,
    ModelCatalog,
    ModelSpec,
    ProviderSpec,
    _provider_spec,
    load_model_catalog,
    parse_model_catalog,
)


class ModelSettingsStore:
    def __init__(self, root: Path):
        root.mkdir(parents=True, exist_ok=True)
        secret = root / ".secrets" / "model-settings.key"
        secret.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(secret, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            key = secret.read_bytes()
        else:
            key = Fernet.generate_key()
            with os.fdopen(fd, "wb") as stream:
                stream.write(key)
        self.cipher = Fernet(key)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(root / "model_settings.db", check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS model_settings (user_id TEXT PRIMARY KEY, payload BLOB NOT NULL)"
        )
        self.conn.commit()

    def read(self, user_id: str) -> dict:
        with self.lock:
            row = self.conn.execute(
                "SELECT payload FROM model_settings WHERE user_id=?", (user_id,)
            ).fetchone()
            return (
                json.loads(self.cipher.decrypt(row[0]))
                if row
                else {"models": [], "default": None, "revision": 0}
            )

    def mutate(self, user_id: str, operation):
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                state = self.read(user_id)
                result = operation(state)
                state["revision"] += 1
                payload = self.cipher.encrypt(json.dumps(state).encode())
                self.conn.execute(
                    "INSERT INTO model_settings VALUES (?,?) ON CONFLICT(user_id) DO UPDATE SET payload=excluded.payload",
                    (user_id, payload),
                )
                self.conn.commit()
                return result
            except BaseException:
                self.conn.rollback()
                raise

    def close(self):
        self.conn.close()


_store: ModelSettingsStore | None = None
_context: ContextVar[tuple[str, ModelCatalog] | None] = ContextVar(
    "user_model_catalog", default=None
)


def get_model_settings_store() -> ModelSettingsStore:
    global _store
    if settings.EIDO_TRUST_GATEWAY:
        raise RuntimeError("用户沙盒不能保存模型配置")
    if _store is None:
        _store = ModelSettingsStore(settings.data_root)
    return _store


def close_model_settings_store():
    global _store
    if _store:
        _store.close()
        _store = None


def admin_config() -> dict:
    if not settings.EIDO_USER_MODELS_FILE:
        return {"version": 1, "users": {}}
    try:
        raw = yaml.safe_load(Path(settings.EIDO_USER_MODELS_FILE).expanduser().read_text())
    except yaml.YAMLError as exc:
        raise ValueError("用户模型文件格式无效") from exc
    if (
        not isinstance(raw, dict)
        or raw.get("version", 1) != 1
        or not isinstance(raw.get("users"), dict)
    ):
        raise ValueError("用户模型文件必须包含 version: 1 和 users 对象")
    return raw


def assigned_models(user_id: str) -> tuple[list[ModelSpec], str | None]:
    config = admin_config()["users"].get(user_id, {})
    if not isinstance(config, dict):
        raise ValueError("用户模型预置必须是对象")
    result = []
    ids = set()
    for item in config.get("models", []):
        if not isinstance(item, dict):
            raise ValueError("管理员预置模型必须是对象")
        model_id = str(item.get("id", ""))
        if (
            not _MODEL_ID_RE.fullmatch("assigned." + model_id)
            or model_id in ids
            or not str(item.get("model", "")).strip()
        ):
            raise ValueError("管理员预置模型 ID 无效、重复或缺少 model")
        ids.add(model_id)
        provider = replace(_provider_spec(item.get("provider")), inherit_global=False)
        if not provider.base_url or not (provider.api_key or provider.auth_token):
            raise ValueError("管理员用户模型必须提供独立的 Base URL 和密钥")
        revision = hashlib.sha256(
            repr((item, provider.base_url, provider.api_key, provider.auth_token)).encode()
        ).hexdigest()[:16]
        result.append(
            ModelSpec(
                id="assigned." + model_id,
                label=item.get("label") or model_id,
                model=item["model"],
                description=item.get("description", ""),
                provider=provider,
                source="assigned",
                revision=revision,
            )
        )
    default = config.get("default")
    if default in ids:
        default = "assigned." + default
    return result, default


def _personal_spec(item: dict, revision: int) -> ModelSpec:
    return ModelSpec(
        id=item["id"],
        label=item["label"],
        model=item["model"],
        description=item.get("description", ""),
        source="personal",
        revision=item.get("revision", str(revision)),
        provider=ProviderSpec(
            base_url=item["base_url"],
            api_key=item["api_key"] if item["auth_mode"] == "api_key" else "",
            auth_token=item["api_key"] if item["auth_mode"] == "bearer" else "",
            small_fast_model=item.get("small_fast_model") or item["model"],
            inherit_global=False,
        ),
    )


def effective_catalog(user_id: str) -> ModelCatalog:
    if settings.EIDO_TRUST_GATEWAY:
        current = _context.get()
        if current and current[0] == user_id:
            return current[1]
        raise ValueError("未能获取 Gateway 用户模型目录，请重试")
    platform = load_model_catalog()
    assigned, default = assigned_models(user_id)
    state = get_model_settings_store().read(user_id)
    personal = [_personal_spec(m, state["revision"]) for m in state["models"] if m["enabled"]]
    models = (*platform.models, *assigned, *personal)
    if len({m.id for m in models}) != len(models):
        raise ValueError("模型 ID 与保留命名空间冲突")
    inherited = default or platform.default
    if inherited not in {m.id for m in models}:
        raise ValueError("管理员指定的默认模型不存在")
    selected = state["default"] if state["default"] in {m.id for m in models} else inherited
    return ModelCatalog(default=selected, models=models)


async def fetch_catalog(user_id: str) -> ModelCatalog:
    if not settings.EIDO_TRUST_GATEWAY:
        return effective_catalog(user_id)
    if user_id != settings.EIDO_USER_ID or not settings.EIDO_MODEL_CONFIG_URL:
        raise ValueError("用户模型目录地址或身份配置无效")
    try:
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            response = await client.get(
                settings.EIDO_MODEL_CONFIG_URL,
                headers={
                    "Authorization": "Bearer " + settings.ANTHROPIC_AUTH_TOKEN.get_secret_value(),
                },
            )
            response.raise_for_status()
            return parse_model_catalog(response.json())
    except (httpx.HTTPError, ValueError) as exc:
        raise ValueError("无法获取 Gateway 模型配置，请稍后重试") from exc


async def prepare_model_context(user_id: str = Depends(get_current_user_id)):
    try:
        catalog = await fetch_catalog(user_id)
    except (ValueError, OSError) as exc:
        raise HTTPException(503, "模型配置暂不可用") from exc
    token = _context.set((user_id, catalog))
    try:
        yield
    finally:
        _context.reset(token)


def settings_view(user_id: str) -> dict:
    catalog = effective_catalog(user_id)
    state = get_model_settings_store().read(user_id)
    assigned, assigned_default = assigned_models(user_id)
    models = [m.public() for m in (*load_model_catalog().models, *assigned)]
    for item in state["models"]:
        value = {k: v for k, v in item.items() if k != "api_key"}
        value.update(source="personal", has_api_key=bool(item["api_key"]))
        models.append(value)
    return {
        "models": models,
        "default": catalog.default,
        "personal_default": state["default"],
        "inherited_default": assigned_default or load_model_catalog().default,
        "warning": (
            "个人默认模型已不可用，已恢复继承默认"
            if state["default"] and state["default"] != catalog.default
            else ""
        ),
    }


def save_personal(user_id: str, data: dict, model_id: str | None = None) -> str:
    from app.services.model_network import validate_base_url

    validate_base_url(data["base_url"])

    def save(state):
        old = next((m for m in state["models"] if m["id"] == model_id), None)
        if model_id and old is None:
            raise KeyError("模型不存在")
        secret = data.pop("api_key", "") or (old or {}).get("api_key", "")
        if not secret:
            raise ValueError("请填写独立的模型 API Key")
        if old and data["base_url"].rstrip("/") != old["base_url"] and not data.get("_new_key"):
            raise ValueError("修改 Base URL 时必须重新填写密钥")
        value = {k: v for k, v in data.items() if not k.startswith("_")}
        value.update(
            id=model_id or "user." + uuid.uuid4().hex,
            api_key=secret,
            base_url=data["base_url"].rstrip("/"),
            revision=uuid.uuid4().hex,
        )
        if old:
            state["models"].remove(old)
        state["models"].append(value)
        if not value["enabled"] and state["default"] == value["id"]:
            state["default"] = None
        return value["id"]

    data = dict(data, _new_key=bool(data.get("api_key")))
    return get_model_settings_store().mutate(user_id, save)


def set_default(user_id: str, model_id: str | None):
    if model_id:
        effective_catalog(user_id).find(model_id)
    get_model_settings_store().mutate(user_id, lambda state: state.update(default=model_id))


def delete_personal(user_id: str, model_id: str):
    def remove(state):
        model = next((m for m in state["models"] if m["id"] == model_id), None)
        if model is None:
            raise KeyError("模型不存在")
        state["models"].remove(model)
        if state["default"] == model_id:
            state["default"] = None

    get_model_settings_store().mutate(user_id, remove)


def validate_startup_models():
    load_model_catalog()
    for user_id in admin_config()["users"]:
        if not isinstance(user_id, str) or not re.fullmatch(r"[A-Za-z0-9._@-]{1,128}", user_id):
            raise ValueError("管理员用户模型必须使用有效的字符串 user_id")
        effective_catalog(user_id)
