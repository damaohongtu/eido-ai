"""Reconnectable interactive chat contract against the real ASGI router and SQLite."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
import pytest_asyncio
from fastapi import FastAPI

from app.api.v1.endpoints import chat, sessions
from app.core.auth import get_current_user_id
from app.core.config import settings
from app.services.chat import execution_guard, execution_queue, session_store, session_workspace
from app.services.chat import turn as chat_turn
from app.services.chat.events import ChatEvent, StreamSignal
from app.services.claude import runtime as runtime_module

USER = "reconnect-user"
SESSION = "reconnect-session"
REPLY = "reconnect-reply"
PREFIX = "/api/v1/chat"
TIMEOUT = 2


class PausedRuntime:
    """Emit one partial response, then wait until the test completes or stops it."""

    def __init__(self) -> None:
        self.calls = 0
        self.release = asyncio.Event()
        self.finish_stop = asyncio.Event()
        self.closed = asyncio.Event()

    def reset_session(self, session_id: str) -> None:
        pass

    async def stream_events(
        self, messages: list, context: str | None = None, **kwargs: Any
    ) -> AsyncGenerator[ChatEvent, None]:
        self.calls += 1
        stop = kwargs["stop"]
        try:
            yield {"type": "thinking", "content": "working"}
            yield {"type": "content", "content": "Hello "}
            producer = asyncio.create_task(self.release.wait())
            stop.producer = producer
            try:
                await producer
            except asyncio.CancelledError:
                if not stop.requested:
                    raise
            finally:
                stop.producer = None
            if stop.requested:
                await self.finish_stop.wait()
                yield {"type": "turn_stopped"}
            else:
                yield {"type": "content", "content": "world 🌍"}
                yield {"type": "workflow_complete", "data": {"references": []}}
            yield StreamSignal.DONE
        finally:
            self.closed.set()


@dataclass
class Exchange:
    app: FastAPI
    store: session_store.ChatSessionStore
    method: str
    path: str
    payload: dict | None = None
    query: dict = field(default_factory=dict)
    incoming: asyncio.Queue = field(default_factory=asyncio.Queue)
    outgoing: asyncio.Queue = field(default_factory=asyncio.Queue)
    task: asyncio.Task | None = None
    buffer: bytes = b""

    async def start(self) -> None:
        body = json.dumps(self.payload).encode() if self.payload is not None else b""
        await self.incoming.put({"type": "http.request", "body": body, "more_body": False})
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.0"},
            "http_version": "1.1",
            "method": self.method,
            "scheme": "http",
            "path": self.path,
            "raw_path": self.path.encode(),
            "query_string": urlencode(self.query).encode(),
            "root_path": "",
            "headers": [(b"content-type", b"application/json")],
            "client": ("test", 1234),
            "server": ("test", 80),
        }

        async def send(message: dict) -> None:
            saved = self.store.list_messages(SESSION, user_id=USER)
            await self.outgoing.put((message, saved))

        self.task = asyncio.create_task(self.app(scope, self.incoming.get, send))

    async def next_message(self) -> tuple[dict, list]:
        assert self.task is not None
        get_message = asyncio.create_task(self.outgoing.get())
        done, _ = await asyncio.wait(
            {get_message, self.task}, timeout=TIMEOUT, return_when=asyncio.FIRST_COMPLETED
        )
        if get_message in done:
            return get_message.result()
        get_message.cancel()
        await asyncio.gather(get_message, return_exceptions=True)
        if self.task in done:
            await self.task
            pytest.fail("ASGI response ended before the expected message")
        pytest.fail("Timed out waiting for ASGI response")

    async def status(self) -> int:
        message, _ = await self.next_message()
        assert message["type"] == "http.response.start"
        return message["status"]

    async def event(self) -> tuple[dict | str, list]:
        while True:
            message, saved = await self.next_message()
            assert message["type"] == "http.response.body"
            self.buffer += message.get("body", b"")
            while b"\n\n" in self.buffer:
                frame, self.buffer = self.buffer.split(b"\n\n", 1)
                data = b"\n".join(
                    line[5:].strip() for line in frame.splitlines() if line.startswith(b"data:")
                )
                if data:
                    return ("[DONE]" if data == b"[DONE]" else json.loads(data)), saved
            if not message.get("more_body", False):
                pytest.fail("SSE response ended before the expected event")

    async def disconnect(self) -> None:
        if self.task and not self.task.done():
            await self.incoming.put({"type": "http.disconnect"})
            await asyncio.wait_for(self.task, TIMEOUT)
        elif self.task:
            await self.task


@dataclass
class Harness:
    app: FastAPI
    store: session_store.ChatSessionStore
    runtime: PausedRuntime
    identity: dict[str, str]
    exchanges: list[Exchange] = field(default_factory=list)

    async def request(self, method: str, path: str, **kwargs: Any) -> Exchange:
        exchange = Exchange(self.app, self.store, method, PREFIX + path, **kwargs)
        self.exchanges.append(exchange)
        await exchange.start()
        return exchange

    async def observe(self, *, session: str = SESSION, reply: str = REPLY) -> Exchange:
        return await self.request(
            "GET",
            "/stream",
            query={
                "session_id": session,
                "assistant_message_id": reply,
            },
        )

    async def start_chat(self) -> Exchange:
        return await self.request(
            "POST",
            "/chat",
            payload={
                "session_id": SESSION,
                "assistant_message_id": REPLY,
                "messages": [{"id": "user-message", "role": "user", "content": "hi"}],
                "runtime_mode": "qa",
                "reconnectable": True,
            },
        )


@pytest_asyncio.fixture
async def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Harness]:
    store = session_store.ChatSessionStore(tmp_path / "sessions.sqlite")
    store.connect()
    store.create_session(USER, session_id=SESSION, title="Reconnect", runtime_mode="qa")
    workspace = session_workspace.SessionWorkspaceManager(tmp_path / "workspaces")
    runtime = PausedRuntime()
    monkeypatch.setattr(session_store, "_instance", store)
    monkeypatch.setattr(execution_guard, "_instance", execution_guard.ChatExecutionGuard())
    monkeypatch.setattr(execution_queue, "_instance", execution_queue.ChatExecutionQueue())
    monkeypatch.setattr(chat_turn, "get_session_workspace_manager", lambda: workspace)
    monkeypatch.setattr(runtime_module, "get_claude_runtime", lambda: runtime)
    monkeypatch.setattr(settings, "EIDO_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setattr(
        settings,
        "CLAUDE_MODEL_CATALOG_JSON",
        json.dumps(
            {
                "default": "fake",
                "models": [{"id": "fake", "model": "fake"}],
            }
        ),
    )
    identity = {"user_id": USER}
    app = FastAPI()
    app.include_router(chat.router, prefix=PREFIX)
    app.include_router(sessions.router, prefix=f"{PREFIX}/sessions")
    app.dependency_overrides[get_current_user_id] = lambda: identity["user_id"]
    result = Harness(app, store, runtime, identity)
    try:
        yield result
    finally:
        runtime.release.set()
        runtime.finish_stop.set()
        for exchange in result.exchanges:
            if exchange.task and not exchange.task.done():
                await exchange.incoming.put({"type": "http.disconnect"})
        for exchange in result.exchanges:
            if exchange.task:
                try:
                    await asyncio.wait_for(exchange.task, TIMEOUT)
                except asyncio.CancelledError:
                    pass
        store.close()


def assistant(saved: list) -> dict:
    matches = [message for message in saved if message["id"] == REPLY]
    assert len(matches) == 1, f"Expected one persisted assistant message, got {matches!r}"
    return matches[0]


async def start_and_disconnect(harness: Harness) -> None:
    post = await harness.start_chat()
    assert await post.status() == 200
    assert (await post.event())[0] == {"type": "thinking", "content": "working"}
    assert (await post.event())[0] == {"type": "content", "content": "Hello "}
    await post.disconnect()


async def test_disconnect_does_not_cancel_the_producer(harness: Harness) -> None:
    await start_and_disconnect(harness)
    assert not harness.runtime.closed.is_set(), "Disconnect cancelled the running producer"
    harness.runtime.release.set()
    await asyncio.wait_for(harness.runtime.closed.wait(), TIMEOUT)

    async def wait_for_persistence() -> list:
        while True:
            saved = harness.store.list_messages(SESSION, user_id=USER)
            if any(message["id"] == REPLY for message in saved):
                return saved
            await asyncio.sleep(0.01)

    saved = await asyncio.wait_for(wait_for_persistence(), TIMEOUT)
    assert assistant(saved)["content"] == "Hello world 🌍"
    assert harness.runtime.calls == 1


async def test_detached_turn_is_observed_and_persisted_once(harness: Harness) -> None:
    await start_and_disconnect(harness)
    active = await harness.observe()
    assert await active.status() == 200
    snapshot, _ = await active.event()
    assert snapshot["type"] == "turn_snapshot"
    # The snapshot must preserve the trailing space so a later delta can be appended losslessly.
    assert snapshot["data"]["content"] == "Hello "
    assert snapshot["data"]["extra"]["thinking"] == "working"
    assert harness.runtime.calls == 1

    harness.runtime.release.set()
    delta, _ = await active.event()
    assert delta == {"type": "content", "content": "world 🌍"}
    terminal, saved_at_send = await active.event()
    assert terminal["type"] == "turn_snapshot"
    assert terminal["data"]["terminal"] == "completed"
    assert assistant(saved_at_send)["content"] == "Hello world 🌍"
    await active.disconnect()

    fresh = await harness.observe()
    assert await fresh.status() == 200
    snapshot, saved_at_send = await fresh.event()
    assert snapshot["type"] in {"turn_snapshot", "workflow_complete"}
    assert snapshot["data"]["content"] == "Hello world 🌍"
    assert snapshot["data"]["extra"] == assistant(saved_at_send)["extra"]
    assert harness.runtime.calls == 1
    messages = harness.store.list_messages(SESSION, user_id=USER)
    assert [(m["id"], m["role"]) for m in messages] == [
        ("user-message", "user"),
        (REPLY, "assistant"),
    ]
    await fresh.disconnect()


async def test_save_failure_does_not_confirm_completion(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    await start_and_disconnect(harness)
    observer = await harness.observe()
    assert await observer.status() == 200
    assert (await observer.event())[0]["type"] == "turn_snapshot"

    def fail_save(*args: Any, **kwargs: Any) -> None:
        raise OSError("internal storage detail")

    monkeypatch.setattr(harness.store, "append_message", fail_save)
    harness.runtime.release.set()
    assert (await observer.event())[0]["type"] == "content"
    terminal, saved = await observer.event()
    assert terminal["data"]["terminal"] == "failed"
    assert "无法保存轮次结果" in terminal["data"]["extra"]["thinking"]
    assert "internal storage detail" not in json.dumps(terminal)
    assert not any(row["id"] == REPLY for row in saved)
    assert not execution_guard.get_chat_execution_guard().is_active(SESSION)
    await observer.disconnect()


async def test_manual_messages_cannot_set_or_replace_terminal_state(harness: Harness) -> None:
    path = f"/sessions/{SESSION}/messages"
    forged = await harness.request("POST", path, payload={
        "id": REPLY, "role": "assistant", "content": "manual", "extra": {"turnOutcome": "completed"},
    })
    assert await forged.status() == 400
    await forged.disconnect()
    await start_and_disconnect(harness)
    observer = await harness.observe()
    assert await observer.status() == 200
    assert (await observer.event())[0]["type"] == "turn_snapshot"
    harness.runtime.release.set()
    assert (await observer.event())[0]["type"] == "content"
    assert (await observer.event())[0]["data"]["terminal"] == "completed"
    await observer.disconnect()

    duplicate = await harness.request("POST", path, payload={
        "id": REPLY, "role": "assistant", "content": "manual",
    })
    assert await duplicate.status() == 409
    await duplicate.disconnect()
    assert assistant(harness.store.list_messages(SESSION, user_id=USER))["content"] == "Hello world 🌍"

    user_message = {"id": REPLY, "role": "user", "content": "another turn"}
    for path, input_fields in [
        ("/chat", {"messages": [user_message], "reconnectable": True}),
        ("/control", {"message": user_message, "mode": "queue"}),
    ]:
        conflict = await harness.request("POST", path, payload={
            "session_id": SESSION, "assistant_message_id": "new-reply", **input_fields,
        })
        assert await conflict.status() == 409
        await conflict.disconnect()
    replay = await harness.observe()
    assert await replay.status() == 200
    assert (await replay.event())[0]["data"]["content"] == "Hello world 🌍"
    assert harness.runtime.calls == 1
    await replay.disconnect()


async def test_shutdown_stops_detached_turn_without_starting_the_queue(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    await start_and_disconnect(harness)
    kicked = []
    monkeypatch.setattr(execution_queue.get_chat_execution_queue(), "kick", lambda *args: kicked.append(args))
    harness.runtime.finish_stop.set()

    await asyncio.wait_for(chat.reconnectable_turns.shutdown(), TIMEOUT)

    saved = assistant(harness.store.list_messages(SESSION, user_id=USER))
    assert saved["extra"]["turnOutcome"] == "stopped"
    assert not kicked
    assert not execution_guard.get_chat_execution_guard().is_active(SESSION)


async def test_reconnectable_post_keeps_existing_wire_deltas(harness: Harness) -> None:
    post = await harness.start_chat()
    assert await post.status() == 200
    assert (await post.event())[0] == {"type": "thinking", "content": "working"}
    assert (await post.event())[0] == {"type": "content", "content": "Hello "}
    harness.runtime.release.set()
    assert (await post.event())[0] == {"type": "content", "content": "world 🌍"}
    terminal, saved_at_send = await post.event()
    assert terminal["type"] == "turn_snapshot"
    assert terminal["data"]["terminal"] == "completed"
    assert assistant(saved_at_send)["content"] == "Hello world 🌍"
    assert (await post.event())[0] == "[DONE]"
    assert harness.runtime.calls == 1
    await post.disconnect()


async def test_exact_stop_while_detached_is_persisted_before_notification(harness: Harness) -> None:
    await start_and_disconnect(harness)
    # No GET observer exists when either stop request arrives.
    for reply, expected in [("stale-reply", "not_running"), (REPLY, "stopping")]:
        stop = await harness.request(
            "POST",
            "/stop",
            payload={
                "session_id": SESSION,
                "assistant_message_id": reply,
            },
        )
        assert await stop.status() == 200
        message, _ = await stop.next_message()
        assert json.loads(message["body"]) == {"status": expected}
        await stop.disconnect()

    # Attach while the fake runtime is still handling the accepted stop.
    active = await harness.observe()
    assert await active.status() == 200
    assert (await active.event())[0]["type"] == "turn_snapshot"
    harness.runtime.finish_stop.set()
    terminal, saved_at_send = await active.event()
    assert terminal["type"] == "turn_snapshot"
    assert terminal["data"]["terminal"] == "stopped"
    assert assistant(saved_at_send)["content"] == "Hello"
    assert assistant(saved_at_send)["extra"]["stopped"] is True
    assert harness.runtime.calls == 1
    await active.disconnect()

    fresh = await harness.observe()
    assert await fresh.status() == 200
    snapshot, saved_at_send = await fresh.event()
    assert snapshot["type"] in {"turn_snapshot", "turn_stopped"}
    assert snapshot["data"]["content"] == "Hello"
    assert snapshot["data"]["extra"] == assistant(saved_at_send)["extra"]
    assert snapshot["data"]["extra"]["stopped"] is True
    await fresh.disconnect()


@pytest.mark.parametrize(
    "session,reply,owner",
    [
        (SESSION, "unknown-reply", USER),
        ("unknown-session", REPLY, USER),
        (SESSION, REPLY, "other-user"),
    ],
)
async def test_observe_unknown_or_foreign_turn_returns_404(
    harness: Harness,
    session: str,
    reply: str,
    owner: str,
) -> None:
    await start_and_disconnect(harness)
    harness.identity["user_id"] = owner
    observer = await harness.observe(session=session, reply=reply)
    assert await observer.status() == 404
    assert harness.runtime.calls == 1
    await observer.disconnect()
