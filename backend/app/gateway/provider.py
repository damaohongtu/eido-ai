"""Anthropic-compatible streaming relay. Only the gateway holds provider credentials."""

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.core.auth import ensure_user_allowed
from app.core.config import settings
from app.core.tenant_credentials import verify_provider_token
from app.gateway.proxy import get_proxy_client

router = APIRouter()
_ALLOWED = {("POST", "v1/messages"), ("POST", "v1/messages/count_tokens"), ("GET", "v1/models")}


@router.api_route("/provider/{path:path}", methods=["GET", "POST"])
async def relay_provider(path: str, request: Request):
    authorization = request.headers.get("authorization", "")
    token = authorization.removeprefix("Bearer ") or request.headers.get("x-eido-api-key", "")
    try:
        user_id = ensure_user_allowed(verify_provider_token(token))
    except ValueError as exc:
        raise HTTPException(401, "Invalid provider credential") from exc
    from app.services.model_settings import effective_catalog

    catalog = effective_catalog(user_id)
    model_id, separator, api_path = path.partition("/")
    if path.startswith("v1/"):
        model_id, api_path = None, path
    try:
        model_spec = catalog.find(model_id)
    except ValueError as exc:
        raise HTTPException(404, "Unknown model provider") from exc
    if (request.method, api_path) not in _ALLOWED:
        raise HTTPException(404, "Unsupported provider endpoint")
    headers = {
        key: value
        for key, value in request.headers.items()
        if key.startswith("anthropic-")
        or key in {
            "content-type",
            "accept",
            "langfuse_session_id",
            "langfuse_trace_user_id",
        }
    }
    headers["accept-encoding"] = "identity"
    from app.gateway.sandbox_manager import get_sandbox_manager
    from app.services.model_network import provider_request

    manager = get_sandbox_manager()
    manager.retain(user_id)
    try:
        client = get_proxy_client()
        body = await request.body()
        if body and request.method == "POST":
            import json

            try:
                payload = json.loads(body)
            except ValueError as exc:
                raise HTTPException(400, "Invalid provider request") from exc
            fast_model = model_spec.provider.apply(settings.claude_agent_env).get(
                "ANTHROPIC_SMALL_FAST_MODEL"
            )
            permitted = {
                fast_model,
                model_spec.model,
                model_spec.provider.small_fast_model or model_spec.model,
            }
            if not isinstance(payload, dict) or (
                payload.get("model") is not None and payload["model"] not in permitted
            ):
                raise HTTPException(400, "模型不属于当前配置")
        try:
            outgoing = await provider_request(
                client,
                model_spec,
                request.method,
                api_path + ("?" + request.url.query if request.url.query else ""),
                headers=headers,
                content=body,
                legacy_key_header=model_spec.source == "platform",
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        upstream = await client.send(outgoing, stream=True)
    except BaseException:
        manager.release(user_id)
        raise

    async def stream():
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()
            manager.release(user_id)

    # Preserve rate-limit/reset headers so native Claude Code can honor backoff.
    response_headers = {
        key: value
        for key, value in upstream.headers.items()
        if key.startswith(("anthropic-", "x-ratelimit-", "ratelimit-"))
        or key in {"content-type", "retry-after", "request-id", "content-encoding"}
    }
    response_headers["X-Accel-Buffering"] = "no"
    return StreamingResponse(stream(), status_code=upstream.status_code, headers=response_headers)
