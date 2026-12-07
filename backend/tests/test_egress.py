"""egress 正向代理：白名单解析、精确匹配与拒绝/放行的 in-process 测试。"""

import asyncio
import socket

import pytest

from app.core.config import parse_egress_allowlist
from app.gateway.egress import (
    EgressProxy,
    admit,
    deny_body,
    parse_absolute_target,
    parse_connect_target,
    parse_request_line,
)


# ------------------------- 纯函数 ------------------------- #


def test_parse_egress_allowlist_valid() -> None:
    allow = parse_egress_allowlist("10.0.0.5:8080,api.example.com:443")
    assert allow == {("10.0.0.5", 8080), ("api.example.com", 443)}


def test_parse_egress_allowlist_normalizes_host_and_dedups() -> None:
    allow = parse_egress_allowlist(" API.Example.COM:443 , api.example.com:443 ")
    assert allow == {("api.example.com", 443)}


def test_parse_egress_allowlist_empty() -> None:
    assert parse_egress_allowlist("") == frozenset()
    assert parse_egress_allowlist("  , ") == frozenset()


def test_parse_egress_allowlist_allow_all() -> None:
    assert parse_egress_allowlist("*") == {("*", 0)}
    assert parse_egress_allowlist(" *:* ") == {("*", 0)}
    assert parse_egress_allowlist("*,api.example.com:443") == {
        ("*", 0),
        ("api.example.com", 443),
    }


def test_admit_allow_all_matches_any_target() -> None:
    allow = parse_egress_allowlist("*")
    assert admit(allow, "evil.example.com", 443)
    assert admit(allow, "8.134.83.141", 33333)
    assert admit(allow, "any.host", 1)


def test_parse_egress_allowlist_missing_port() -> None:
    with pytest.raises(ValueError, match="缺少端口"):
        parse_egress_allowlist("api.example.com")


def test_parse_egress_allowlist_bad_port() -> None:
    with pytest.raises(ValueError, match="端口"):
        parse_egress_allowlist("api.example.com:http")
    with pytest.raises(ValueError, match="越界"):
        parse_egress_allowlist("api.example.com:70000")


def test_admit_exact_host_and_port() -> None:
    allow = parse_egress_allowlist("10.0.0.5:8080,API.example.com:443")
    assert admit(allow, "10.0.0.5", 8080)
    assert admit(allow, "api.example.com", 443)
    assert not admit(allow, "10.0.0.5", 8081)  # 端口不同
    assert not admit(allow, "10.0.0.6", 8080)  # host 不同
    assert not admit(allow, "api.example.com", 80)


def test_deny_body_includes_target() -> None:
    body = deny_body("api.example.com", 443).decode("utf-8")
    assert "api.example.com:443" in body
    assert "不在" in body


def test_parse_request_line_and_targets() -> None:
    assert parse_request_line(b"CONNECT api.example.com:443 HTTP/1.1\r\n") == (
        "CONNECT",
        "api.example.com:443",
        "HTTP/1.1",
    )
    assert parse_connect_target("api.example.com:443") == ("api.example.com", 443)
    assert parse_absolute_target("http://10.0.0.5:8080/path?q=1") == (
        "http",
        "10.0.0.5",
        8080,
        "/path?q=1",
    )
    assert parse_absolute_target("https://api.example.com/") == (
        "https",
        "api.example.com",
        443,
        "/",
    )


# ------------------------- 集成：in-process 代理 ------------------------- #


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _start_echo_server() -> tuple[asyncio.AbstractServer, int]:
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                line = await reader.readline()
                if line in (b"\r\n", b"\n", b""):
                    break
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/plain\r\n"
                b"Content-Length: 5\r\n"
                b"Connection: close\r\n"
                b"\r\n"
                b"hello"
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def _read_all(reader: asyncio.StreamReader) -> bytes:
    data = b""
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            data += chunk
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    return data


async def test_connect_denied_returns_403() -> None:
    proxy = EgressProxy(
        host="127.0.0.1",
        port=_free_port(),
        allowlist=frozenset({("api.example.com", 443)}),
    )
    await proxy.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy._port)
        writer.write(
            b"CONNECT evil.example.com:443 HTTP/1.1\r\n"
            b"Host: evil.example.com:443\r\n\r\n"
        )
        await writer.drain()
        data = await _read_all(reader)
        assert b"403 Forbidden" in data
        assert b"X-Eido-Egress-Denied: 1" in data
        assert b"evil.example.com:443" in data
        writer.close()
        await writer.wait_closed()
    finally:
        await proxy.stop()


async def test_plain_http_denied() -> None:
    proxy = EgressProxy(
        host="127.0.0.1",
        port=_free_port(),
        allowlist=frozenset({("api.example.com", 443)}),
    )
    await proxy.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy._port)
        writer.write(
            b"GET http://evil.example.com:8080/ HTTP/1.1\r\n"
            b"Host: evil.example.com:8080\r\n\r\n"
        )
        await writer.drain()
        data = await _read_all(reader)
        assert b"403 Forbidden" in data
        assert b"X-Eido-Egress-Denied: 1" in data
        writer.close()
        await writer.wait_closed()
    finally:
        await proxy.stop()


async def test_connect_allowed_establishes_tunnel() -> None:
    echo, echo_port = await _start_echo_server()
    proxy = EgressProxy(
        host="127.0.0.1",
        port=_free_port(),
        allowlist=frozenset({("127.0.0.1", echo_port)}),
    )
    await proxy.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy._port)
        writer.write(
            f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{echo_port}\r\n\r\n".encode()
        )
        await writer.drain()
        status = await reader.readuntil(b"\r\n\r\n")
        assert b"200 Connection Established" in status
        writer.close()
        await writer.wait_closed()
    finally:
        await proxy.stop()
        echo.close()
        await echo.wait_closed()


async def test_connect_allowed_with_allow_all() -> None:
    echo, echo_port = await _start_echo_server()
    proxy = EgressProxy(
        host="127.0.0.1",
        port=_free_port(),
        allowlist=parse_egress_allowlist("*"),
    )
    await proxy.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy._port)
        writer.write(
            f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{echo_port}\r\n\r\n".encode()
        )
        await writer.drain()
        status = await reader.readuntil(b"\r\n\r\n")
        assert b"200 Connection Established" in status
        writer.close()
        await writer.wait_closed()
    finally:
        await proxy.stop()
        echo.close()
        await echo.wait_closed()


async def test_plain_http_allowed_forwards() -> None:
    echo, echo_port = await _start_echo_server()
    proxy = EgressProxy(
        host="127.0.0.1",
        port=_free_port(),
        allowlist=frozenset({("127.0.0.1", echo_port)}),
    )
    await proxy.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy._port)
        writer.write(
            f"GET http://127.0.0.1:{echo_port}/ HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{echo_port}\r\n\r\n".encode()
        )
        await writer.drain()
        data = await _read_all(reader)
        assert b"200 OK" in data
        assert data.endswith(b"hello")
        writer.close()
        await writer.wait_closed()
    finally:
        await proxy.stop()
        echo.close()
        await echo.wait_closed()
