"""User model management stays in the gateway, including its encrypted secrets."""

from __future__ import annotations

from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.auth import ensure_user_allowed, get_current_user_id
from app.core.config import settings
from app.core.tenant_credentials import verify_provider_token
from app.services import model_settings as models

router = APIRouter()


class PersonalModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = Field(min_length=1, max_length=100)
    model: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=500)
    base_url: str = Field(min_length=1, max_length=2048)
    api_key: str = Field(default="", max_length=8192, repr=False)
    auth_mode: Literal["api_key", "bearer"] = "api_key"
    small_fast_model: str = Field(default="", max_length=200)
    enabled: bool = True

    @field_validator("label", "model", "base_url", "api_key", "small_fast_model")
    @classmethod
    def strip_values(cls, value, info):
        value = value.strip()
        if not value and info.field_name in {"label", "model", "base_url"}:
            raise ValueError("不能为空")
        return value


class DefaultModel(BaseModel):
    model: str | None = Field(default=None, max_length=64)


def translate_error(exc):
    if isinstance(exc, KeyError):
        raise HTTPException(404, "模型不存在") from exc
    raise HTTPException(400, str(exc)) from exc


@router.get("/runtime")
async def runtime_catalog(request: Request):
    token = request.headers.get("authorization", "").removeprefix("Bearer ")
    try:
        user_id = ensure_user_allowed(verify_provider_token(token))
    except ValueError as exc:
        raise HTTPException(401, "无效的用户运行时凭据") from exc
    return models.effective_catalog(user_id).sandbox()


@router.get("/settings")
async def read_settings(user_id: str = Depends(get_current_user_id)):
    return models.settings_view(user_id)


@router.put("/default")
async def update_default(body: DefaultModel, user_id: str = Depends(get_current_user_id)):
    try:
        models.set_default(user_id, body.model or None)
        return models.settings_view(user_id)
    except ValueError as exc:
        translate_error(exc)


@router.post("")
async def create_model(body: PersonalModel, user_id: str = Depends(get_current_user_id)):
    try:
        model_id = models.save_personal(user_id, body.model_dump())
        return {"id": model_id, "settings": models.settings_view(user_id)}
    except ValueError as exc:
        translate_error(exc)


@router.put("/{model_id}")
async def update_model(
    model_id: str, body: PersonalModel, user_id: str = Depends(get_current_user_id)
):
    try:
        models.save_personal(user_id, body.model_dump(), model_id)
        return models.settings_view(user_id)
    except (KeyError, ValueError) as exc:
        translate_error(exc)


@router.delete("/{model_id}")
async def delete_model(model_id: str, user_id: str = Depends(get_current_user_id)):
    try:
        models.delete_personal(user_id, model_id)
        return models.settings_view(user_id)
    except KeyError as exc:
        translate_error(exc)


@router.post("/{model_id}/test")
async def test_model(model_id: str, user_id: str = Depends(get_current_user_id)):
    from app.services.model_network import provider_request

    try:
        spec = models.effective_catalog(user_id).find(model_id)
        async with httpx.AsyncClient(timeout=20, trust_env=False, follow_redirects=False) as client:
            request = await provider_request(
                client,
                spec,
                "POST",
                "v1/messages",
                json={
                    "model": spec.model,
                    "max_tokens": 16,
                    "messages": [{"role": "user", "content": "Reply OK."}],
                },
                legacy_key_header=settings.is_gateway_role and spec.source == "platform",
            )
            # Discard upstream content/errors: a provider may echo credentials.
            response = await client.send(request, stream=True)
            try:
                if not response.is_success:
                    raise HTTPException(400, f"连接测试失败，上游状态码 {response.status_code}")
                raw = b""
                async for part in response.aiter_bytes():
                    raw += part
                    if len(raw) > 128 * 1024:
                        raise HTTPException(400, "上游测试响应过大")
                import json

                result = json.loads(raw)
                if (
                    not isinstance(result, dict)
                    or result.get("type") != "message"
                    or not isinstance(result.get("content"), list)
                ):
                    raise HTTPException(400, "上游未返回 Anthropic Messages 格式")
            finally:
                await response.aclose()
        return {
            "ok": True,
            "message": "Anthropic Messages 连接成功；工具调用与 Agent 能力需另行验证",
        }
    except (KeyError, ValueError) as exc:
        translate_error(exc)
    except httpx.HTTPError as exc:
        raise HTTPException(502, "模型连接失败，请检查地址、网络和密钥") from exc
