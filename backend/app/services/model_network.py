"""Validate and pin personal-provider destinations before sending any credentials."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

import httpx

from app.core.config import settings


def validate_base_url(value: str):
    url = urlsplit(value)
    try:
        port = url.port
    except ValueError as exc:
        raise ValueError("Base URL 端口无效") from exc
    if (
        url.scheme not in {"https", "http"}
        or not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
        or port == 0
    ):
        raise ValueError("Base URL 必须是无账号、查询参数及片段的 HTTP(S) 地址")
    return url


async def provider_request(
    client: httpx.AsyncClient,
    spec,
    method: str,
    path: str,
    *,
    headers=None,
    content=None,
    json=None,
    legacy_key_header: bool = False,
):
    env = spec.provider.apply(settings.claude_agent_env)
    base = env.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com"
    target = httpx.URL(base.rstrip("/") + "/" + path)
    request_headers = dict(headers or {})
    for name in ("authorization", "x-api-key", "x-eido-api-key"):
        request_headers.pop(name, None)
    # Existing administrator/platform endpoints are deployment-trusted. Only
    # personal URLs need DNS/IP restrictions; pin the checked IP to prevent rebinding.
    extensions = {}
    if spec.source == "personal":
        url = validate_base_url(base)
        port = url.port or (443 if url.scheme == "https" else 80)
        allowed = {
            v.strip().lower() for v in settings.EIDO_MODEL_ALLOWED_HOSTS.split(",") if v.strip()
        }
        host = url.hostname
        try:
            addresses = await asyncio.get_running_loop().getaddrinfo(
                host, port, type=socket.SOCK_STREAM
            )
        except OSError as exc:
            raise ValueError("模型地址无法解析") from exc
        ips = {entry[4][0] for entry in addresses}
        if not ips or (
            f"{host}:{port}".lower() not in allowed
            and any(not ipaddress.ip_address(ip).is_global for ip in ips)
        ):
            raise ValueError("个人模型地址指向受限网络；请管理员配置精确的 host:port 放行")
        request_headers["host"] = target.netloc.decode()
        target = target.copy_with(host=sorted(ips)[0])
        extensions["sni_hostname"] = host
        # The pool keys connections by pinned IP; never reuse TLS across two
        # different personal hostnames sharing that address.
        request_headers["connection"] = "close"
    # Never forward caller authentication or fall back to platform credentials
    # for a personal/assigned provider (ProviderSpec.inherit_global=False).
    if env.get("ANTHROPIC_API_KEY"):
        # Gateway platform relays keep the deployment's historical header;
        # direct SDK providers and user-entered models use Anthropic's header.
        key_header = "x-eido-api-key" if legacy_key_header else "x-api-key"
        request_headers[key_header] = env["ANTHROPIC_API_KEY"]
    elif env.get("ANTHROPIC_AUTH_TOKEN"):
        request_headers["authorization"] = "Bearer " + env["ANTHROPIC_AUTH_TOKEN"]
    else:
        raise ValueError("该模型尚未配置密钥")
    request_headers.setdefault("anthropic-version", "2023-06-01")
    return client.build_request(
        method, target, headers=request_headers, content=content, json=json, extensions=extensions
    )
