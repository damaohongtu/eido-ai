"""
受控 egress 正向代理。

user 容器将 http_proxy / https_proxy 指向本代理，代理仅放行白名单内的
host:port，其余请求直接返回 403 并提示「不在白名单内」，避免静默超时。

支持两种协议：
- 明文 HTTP（http_proxy）：请求行为绝对 URI，校验后转发并流式回传
- HTTPS（https_proxy / CONNECT）：建立隧道，仅做白名单校验与双向透传

CONNECT 是 socket 级隧道，无法走 FastAPI 路由，因此本代理是一个独立
asyncio server，由 lifecycle 在 gateway 角色下启动/关闭。
"""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlsplit

import httpx

from app.core.config import EGRESS_ALLOW_ALL_ENTRY, settings

logger = logging.getLogger(__name__)

_DENY_STATUS = "403 Forbidden"
_DENY_HEADER = "X-Eido-Egress-Denied"
_DEFAULT_HTTP_PORT = 80
_DEFAULT_HTTPS_PORT = 443
_MAX_HEADER_BYTES = 64 * 1024
_REQUEST_TIMEOUT = 30.0

# 逐跳头：代理转发时必须剥离，避免把上游连接元数据错当成内容透传。
_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}


def deny_body(host: str, port: int) -> bytes:
    """白名单外目标的拒绝响应 body：明确提示，而非静默失败。"""
    return f"访问被拒绝：目标地址 {host}:{port} 不在允许访问的白名单内。\n".encode("utf-8")


def admit(allowlist: frozenset[tuple[str, int]], host: str, port: int) -> bool:
    """精确匹配 (host, port)，host 忽略大小写；白名单含 ``*`` 时放行全部。"""
    if EGRESS_ALLOW_ALL_ENTRY in allowlist:
        return True
    return (host.strip().lower(), port) in allowlist


def parse_request_line(line: bytes) -> tuple[str, str, str]:
    """解析请求行 ``METHOD TARGET VERSION``，返回 (method, target, version)。"""
    parts = line.rstrip(b"\r\n").split(b" ", 2)
    if len(parts) != 3 or not parts[0] or not parts[1]:
        raise ValueError(f"非法请求行: {line!r}")
    return (
        parts[0].decode("latin-1"),
        parts[1].decode("latin-1"),
        parts[2].decode("latin-1"),
    )


def parse_connect_target(target: str) -> tuple[str, int]:
    """解析 CONNECT 目标 ``host:port``。"""
    host, sep, port_str = target.rpartition(":")
    if not sep or not host:
        raise ValueError(f"CONNECT 目标缺少端口: {target!r}")
    try:
        port = int(port_str)
    except ValueError as exc:
        raise ValueError(f"CONNECT 目标端口非法: {target!r}") from exc
    return host, port


def parse_absolute_target(target: str) -> tuple[str, str, int, str]:
    """解析明文代理的绝对 URI ``scheme://host[:port]/path[?query]``。

    返回 (scheme, host, port, path)；端口省略时按协议取默认值。
    """
    parts = urlsplit(target)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"非绝对 URI: {target!r}")
    port = parts.port or (_DEFAULT_HTTPS_PORT if parts.scheme == "https" else _DEFAULT_HTTP_PORT)
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    return parts.scheme, parts.hostname, port, path


class EgressProxy:
    """白名单正向代理：asyncio TCP server，仅 gateway 角色使用。"""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int | None = None,
        allowlist: frozenset[tuple[str, int]] | None = None,
    ) -> None:
        self._host = host
        self._port = port if port is not None else settings.EIDO_USER_EGRESS_PORT
        self._allowlist: frozenset[tuple[str, int]] = (
            allowlist if allowlist is not None else settings.egress_allowlist
        )
        self._server: asyncio.AbstractServer | None = None
        self._client: httpx.AsyncClient | None = None

    @property
    def allowlist(self) -> frozenset[tuple[str, int]]:
        return self._allowlist

    async def start(self) -> None:
        self._client = httpx.AsyncClient(trust_env=False, follow_redirects=False)
        self._server = await asyncio.start_server(self._handle_client, self._host, self._port)
        logger.info(
            "egress 正向代理已启动 %s:%d，白名单 %d 项",
            self._host,
            self._port,
            len(self._allowlist),
        )

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await self._serve(reader, writer)
        except (asyncio.IncompleteReadError, ConnectionError, ValueError, TimeoutError):
            pass
        except Exception:
            logger.exception("egress 代理处理异常")
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request_line = await asyncio.wait_for(reader.readuntil(b"\n"), timeout=_REQUEST_TIMEOUT)
        method, target, version = parse_request_line(request_line)
        headers = await self._read_headers(reader)
        if method.upper() == "CONNECT":
            await self._handle_connect(reader, writer, target)
        else:
            await self._handle_plain(reader, writer, method, target, headers)

    async def _read_headers(self, reader: asyncio.StreamReader) -> list[tuple[str, str]]:
        headers: list[tuple[str, str]] = []
        total = 0
        while True:
            line = await asyncio.wait_for(reader.readuntil(b"\n"), timeout=_REQUEST_TIMEOUT)
            total += len(line)
            if total > _MAX_HEADER_BYTES:
                raise ValueError("请求头过大")
            if line in (b"\r\n", b"\n"):
                break
            name, _, value = line.rstrip(b"\r\n").partition(b":")
            headers.append((name.decode("latin-1").strip().lower(), value.decode("latin-1").strip()))
        return headers

    async def _handle_connect(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, target: str
    ) -> None:
        host, port = parse_connect_target(target)
        if not admit(self._allowlist, host, port):
            logger.info("egress 拒绝 CONNECT %s:%s", host, port)
            await self._write_deny(writer, host, port)
            return
        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=_REQUEST_TIMEOUT
            )
        except OSError as exc:
            logger.warning("egress 连接目标失败 %s:%s: %s", host, port, exc)
            await self._write_status(writer, "502 Bad Gateway")
            return
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        await self._pipe(reader, writer, upstream_reader, upstream_writer)

    async def _handle_plain(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        method: str,
        target: str,
        headers: list[tuple[str, str]],
    ) -> None:
        scheme, host, port, path = parse_absolute_target(target)
        if not admit(self._allowlist, host, port):
            logger.info("egress 拒绝 %s %s:%s", method, host, port)
            await self._write_deny(writer, host, port)
            return
        if any(name == "transfer-encoding" and "chunked" in value for name, value in headers):
            await self._write_status(writer, "501 Not Implemented", "仅支持 Content-Length 或无请求体\n")
            return
        body = await self._read_body(reader, headers)
        out_headers = {name: value for name, value in headers if name not in _HOP_BY_HOP}
        out_headers["host"] = f"{host}:{port}"
        url = f"{scheme}://{host}:{port}{path}"
        assert self._client is not None
        try:
            req = self._client.build_request(
                method, url, headers=out_headers, content=body if body else None
            )
            upstream = await self._client.send(req, stream=True)
        except httpx.HTTPError as exc:
            logger.warning("egress 转发失败 %s: %s", url, exc)
            await self._write_status(writer, "502 Bad Gateway")
            return
        await self._write_response(writer, upstream)

    async def _read_body(self, reader: asyncio.StreamReader, headers: list[tuple[str, str]]) -> bytes:
        for name, value in headers:
            if name == "content-length":
                try:
                    length = int(value)
                except ValueError:
                    return b""
                if length <= 0:
                    return b""
                return await asyncio.wait_for(reader.readexactly(length), timeout=_REQUEST_TIMEOUT)
        return b""

    async def _write_response(self, writer: asyncio.StreamWriter, upstream: httpx.Response) -> None:
        writer.write(f"HTTP/1.1 {upstream.status_code} {upstream.reason_phrase}\r\n".encode("latin-1"))
        for name, value in upstream.headers.items():
            if name.lower() in _HOP_BY_HOP:
                continue
            writer.write(f"{name}: {value}\r\n".encode("latin-1"))
        writer.write(b"\r\n")
        await writer.drain()
        try:
            async for chunk in upstream.aiter_raw():
                writer.write(chunk)
                await writer.drain()
        finally:
            await upstream.aclose()

    @staticmethod
    async def _pipe(
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        upstream_reader: asyncio.StreamReader,
        upstream_writer: asyncio.StreamWriter,
    ) -> None:
        async def pump(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
            try:
                while True:
                    data = await src.read(65536)
                    if not data:
                        break
                    dst.write(data)
                    await dst.drain()
            except (ConnectionError, asyncio.IncompleteReadError):
                pass
            finally:
                dst.close()
                try:
                    await dst.wait_closed()
                except ConnectionError:
                    pass

        await asyncio.gather(
            pump(client_reader, upstream_writer),
            pump(upstream_reader, client_writer),
        )

    @staticmethod
    async def _write_deny(writer: asyncio.StreamWriter, host: str, port: int) -> None:
        body = deny_body(host, port)
        writer.write(
            f"HTTP/1.1 {_DENY_STATUS}\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n"
            f"{_DENY_HEADER}: 1\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n"
            "\r\n".encode("latin-1")
            + body
        )
        await writer.drain()

    @staticmethod
    async def _write_status(writer: asyncio.StreamWriter, status: str, message: str = "") -> None:
        data = message.encode("utf-8")
        writer.write(
            f"HTTP/1.1 {status}\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(data)}\r\n"
            "Connection: close\r\n"
            "\r\n".encode("latin-1")
            + data
        )
        await writer.drain()
