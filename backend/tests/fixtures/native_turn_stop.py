"""Whole-turn probe: real ASGI router, SQLite, guard, runtime, pool and CLI."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from claude_agent_sdk import ClaudeAgentOptions
from fastapi import FastAPI

from app.api.v1.endpoints import chat
from app.core.config import settings
from app.services.chat import execution_guard, session_store, session_workspace
from app.services.claude import runtime
from app.services.mcp import config_store

from .native_loopback import WRITE_DELAY

USER, SESSION = "probe-user", "probe-session"
KEY = (USER, SESSION)


def configure(root: Path, opts: ClaudeAgentOptions, mp: pytest.MonkeyPatch):
    store = session_store.ChatSessionStore(root / "probe.sqlite")
    store.connect()
    store.create_session(USER, title="probe", session_id=SESSION)
    ws = session_workspace.SessionWorkspaceManager(root / "workspaces")
    agent = ws.session_root(SESSION) / ".claude/agents/probe.md"
    agent.parent.mkdir(parents=True)
    agent.write_text(
        "---\nname: probe\ndescription: probe child\ntools: Bash\n---\nprobe-child-system\n"
    )
    service = runtime.ClaudeRuntime(root / "skills", root)
    guard = execution_guard.ChatExecutionGuard()
    for module, instance in (
        (runtime, service),
        (session_store, store),
        (session_workspace, ws),
        (execution_guard, guard),
    ):
        mp.setattr(module, "_instance", instance)
    mp.setattr(settings, "CLAUDE_CLI_PATH", str(opts.cli_path))
    mp.setattr(settings, "EIDO_DATA_ROOT", str(root / "data"))
    mp.setattr(
        settings,
        "CLAUDE_MODEL_CATALOG_JSON",
        json.dumps({"default": "probe", "models": [{"id": "probe", "model": opts.model}]}),
    )
    mp.setattr(runtime, "build_agent_env", lambda *a, **kw: opts.env)
    mp.setattr(config_store, "_instance", None)  # resolve only the temporary MCP db
    return service, store, guard, agent.parents[2]


def payload(prompt: str, reply: str) -> dict:
    return {
        "session_id": SESSION,
        "runtime_mode": "agent",
        "assistant_message_id": reply,
        "messages": [{"role": "user", "content": prompt}],
    }


async def check_stop_route(root: Path, opts: ClaudeAgentOptions, mp: pytest.MonkeyPatch) -> None:
    service, store, guard, cwd = configure(root, opts, mp)
    app = FastAPI()
    app.include_router(chat.router, prefix="/chat")
    app.dependency_overrides[chat.get_current_user_id] = lambda: USER
    proc = None

    async def observe(scope, receive, send):
        async def checked_send(message):
            if b'"type": "turn_stopped"' in message.get("body", b""):
                assert proc is not None and proc.returncode is not None
                assert (
                    KEY not in service.sessions.entries
                    and guard.active_assistant_id(SESSION) is None
                )
                assert store.list_messages(SESSION, user_id=USER)[-1]["extra"]["stopped"]
            await send(message)

        await app(scope, receive, checked_send)

    transport = httpx.ASGITransport(app=observe)
    try:
        async with (
            httpx.AsyncClient(transport=transport, base_url="http://test") as http,
            asyncio.TaskGroup() as tg,
        ):
            first = tg.create_task(http.post("/chat/chat", json=payload("probe-parent", "first")))
            while not (cwd / "started").exists():
                if first.done():
                    pytest.fail(first.result().text)
                await asyncio.sleep(0.02)
            entry = service.sessions.entries[KEY]
            assert entry.active_task_ids
            proc = entry.client.sdk._transport._process  # retained handle, even after pool eviction
            assert proc.returncode is None
            for reply, expected in [("stale", "not_running"), ("first", "stopping")]:
                r = await http.post(
                    "/chat/stop", json={"session_id": SESSION, "assistant_message_id": reply}
                )
                assert r.raise_for_status().json() == {"status": expected}
            body = (await first).raise_for_status().text
            assert body.count('"type": "turn_stopped"') == 1
            assert not any(f'"type": "{t}"' in body for t in ("error", "workflow_complete"))
            next_body = (
                (await http.post("/chat/chat", json=payload("probe-fence", "second")))
                .raise_for_status()
                .text
            )
            await asyncio.sleep(WRITE_DELAY + 0.3)
            assert not (cwd / "late").exists()
            assert (
                '"content": "fence"' in next_body and '"type": "workflow_complete"' in next_body
            ), next_body
    finally:
        await service.shutdown()
        if config_store._instance:
            config_store._instance.close()
        store.close()
