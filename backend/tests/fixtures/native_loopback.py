"""Script only model decisions; Agent, Read, Bash and task management are native."""

import asyncio
import json
import re
import shlex
import socket
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import claude_agent_sdk as sdk
from aiohttp import web

WRITE_DELAY = 3
PARALLEL_GAP = 1.0


def parallel_reply(messages: list[dict]) -> dict | list[dict]:
    # No file access, shared result cache, or injected tokens: only the parent's history.
    history = json.dumps(messages)
    visible = sorted(set(re.findall(r"PROBE_[0-9a-f]{32}", history)))
    if visible:
        return {"type": "text", "text": "parent " + " ".join(visible)}
    if '"tool_result"' in history:
        return {"type": "text", "text": "waiting"}
    return [
        {
            "type": "tool_use",
            "id": side,
            "name": "Agent",
            "input": {
                "description": side,
                "prompt": "probe-child",
                "subagent_type": "probe_" + side,
            },
        }
        for side in ("left", "right")
    ]


def choose(body: dict, root: Path, mode: str) -> dict | list[dict]:
    messages = body["messages"]
    last = json.dumps(messages[-1]["content"])
    system = json.dumps(body.get("system"))
    child = "probe-child-system" in system
    side = re.search(r"probe-child-system (left|right)", system)
    token = re.search(r"PROBE_[0-9a-f]{32}", last)
    if not child and "probe-fence" in last:
        return {"type": "text", "text": "fence"}
    if not child and mode.startswith("parallel"):
        return parallel_reply(messages)
    if token:
        return {"type": "text", "text": ("child " if child else "parent ") + token[0]}
    if child and mode == "stop":
        name, args = "Bash", {"command": f"touch started; sleep {WRITE_DELAY}; touch late"}
    elif child:
        name, args = "Read", {"file_path": str(root / (side[1] if side else "value"))}
    elif "tool_result" in last or "task-notification" in last:
        return {"type": "text", "text": "waiting"}
    else:
        name, args = "Agent", {
            "description": "loopback",
            "prompt": "probe-child",
            "subagent_type": "probe",
            **({} if mode == "background" else {"run_in_background": mode == "stop"}),
        }
    return {"type": "tool_use", "id": "tool_" + name.lower(), "name": name, "input": args}


def response(body: dict, block: dict | list[dict]) -> bytes:
    blocks = block if isinstance(block, list) else [block]
    tool = any(item["type"] == "tool_use" for item in blocks)
    usage = {"input_tokens": 10, "output_tokens": 1}
    reason = "tool_use" if tool else "end_turn"
    msg = {
        "id": "msg_" + uuid.uuid4().hex,
        "role": "assistant",
        "type": "message",
        "model": body["model"],
        "usage": usage,
        "content": blocks,
        "stop_reason": reason,
        "stop_sequence": None,
    }
    if not body.get("stream"):
        return json.dumps(msg).encode()
    events = [{"type": "message_start", "message": {**msg, "content": [], "stop_reason": None}}]
    for index, item in enumerate(blocks):
        events.append(
            {
                "type": "content_block_start",
                "index": index,
                "content_block": (
                    {**item, "input": {}}
                    if item["type"] == "tool_use"
                    else {"type": "text", "text": ""}
                ),
            }
        )
        delta = (
            {"type": "input_json_delta", "partial_json": json.dumps(item["input"])}
            if item["type"] == "tool_use"
            else {"type": "text_delta", "text": item["text"]}
        )
        events += [
            {"type": "content_block_delta", "index": index, "delta": delta},
            {"type": "content_block_stop", "index": index},
        ]
    events += [
        {
            "type": "message_delta",
            "delta": {"stop_reason": reason, "stop_sequence": None},
            "usage": usage,
        },
        {"type": "message_stop"},
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def provider(root: Path, mode: str) -> web.Application:
    both_children = asyncio.Barrier(2)
    partial_request = asyncio.Event()

    async def messages(request: web.Request) -> web.Response:
        if request.headers.get("x-eido-api-key") != "loopback-only":
            raise web.HTTPUnauthorized()
        body = await request.json()
        child = "probe-child-system" in json.dumps(body.get("system"))
        last = json.dumps(body["messages"][-1])
        if mode.startswith("parallel") and child and "PROBE_" not in last:
            await both_children.wait()  # both children have started; make it observable
            if mode == "parallel" and "probe-child-system left" in json.dumps(body.get("system")):
                await partial_request.wait()  # let "right" report first
                await asyncio.sleep(PARALLEL_GAP)  # let the parent consume a one-sided reply
        if mode.startswith("parallel") and not child and "PROBE_" in last:
            partial_request.set()
        mime = "text/event-stream" if body.get("stream") else "application/json"
        return web.Response(body=response(body, choose(body, root, mode)), content_type=mime)

    app = web.Application()
    app.router.add_post("/v1/messages", messages)
    return app


def options(root: Path, port: int, mode: str) -> sdk.ClaudeAgentOptions:
    cli = Path(sdk.__file__).parent / "_bundled/claude"
    policy = f'(version 1)(allow default)(deny network*)(allow network-outbound (remote tcp "localhost:{port}"))'
    policy += (
        f"(deny file-read-data (subpath {json.dumps(str(Path.home()))}))"
        f"(allow file-read-data (literal {json.dumps(str(cli))}))"
        '(deny file-write* (subpath "/"))'
        f'(allow file-write* (subpath {json.dumps(str(root))}) (literal "/dev/null"))'
        '(deny mach-lookup (global-name "com.apple.securityd"))'
    )
    wrapper = root / "native"
    wrapper.write_text(
        f'#!/bin/sh\nexec /usr/bin/sandbox-exec -p {shlex.quote(policy)} {shlex.quote(str(cli))} "$@"\n'
    )
    wrapper.chmod(0o700)
    return sdk.ClaudeAgentOptions(
        cwd=root,
        cli_path=wrapper,
        setting_sources=[],
        strict_mcp_config=True,
        tools=["Agent", "Read", "Bash"],
        allowed_tools=["Agent", "Read", "Bash"],
        agents={
            "probe": sdk.AgentDefinition(
                description="probe child",
                prompt="probe-child-system",
                tools=["Read", "Bash"],
                background=mode == "background",
            ),
            **{
                "probe_"
                + side: sdk.AgentDefinition(
                    description="probe " + side,
                    prompt="probe-child-system " + side,
                    tools=["Read"],
                    background=True,
                )
                for side in ("left", "right")
            },
        },
        max_turns=5,
        model="claude-sonnet-4-5",
        system_prompt="probe-parent-system",
        env={
            "HOME": str(root),
            "TMPDIR": str(root),
            "CLAUDE_CODE_TMPDIR": str(root / "scratch"),
            "CLAUDE_CONFIG_DIR": str(root / "config"),
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}",
            "ANTHROPIC_API_KEY": "loopback-only",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_TELEMETRY": "1",
            "CLAUDE_CODE_ENABLE_TELEMETRY": "0",
            "DISABLE_ERROR_REPORTING": "1",
            "PATH": "/usr/bin:/bin",
        },
    )


async def collect(client, root: Path, mode: str) -> list:
    frames = []
    fenced = False
    await client.query("probe-parent")
    async for m in client.receive_messages():
        frames.append(m)
        name = type(m).__name__
        if name in ("AssistantMessage", "UserMessage", "ResultMessage") or name.startswith("Task"):
            print(name, json.dumps(asdict(m), ensure_ascii=False), flush=True)
        if mode == "stop" and name == "TaskStartedMessage":
            while not (root / "started").exists():
                await asyncio.sleep(0.02)
            await client.stop_task(m.task_id)
        if mode == "stop" and not fenced and getattr(m, "status", None) in ("stopped", "killed"):
            await asyncio.sleep(WRITE_DELAY + 0.3)  # do not let client teardown stop the write
            fenced = True
            await client.query("probe-fence")  # drain buffered events through a known result
        if name == "ResultMessage" and (
            mode == "foreground"
            or (mode == "background" and m.origin)
            or m.result == "fence"
            or m.is_error
        ):
            break
    return frames


async def collect_app(opts: sdk.ClaudeAgentOptions) -> list[dict]:
    from app.services.claude.session_pool import ClaudeSessionPool
    from app.services.claude.turn import stream_turn

    return [
        event
        async for event in stream_turn(
            ClaudeSessionPool(),
            "probe-parent",
            options=opts,
            signature=(),
            user_id=None,
            session_id=None,
            save_session=lambda _: None,
            runtime_mode="probe",
            skill_count=0,
        )
    ]


@asynccontextmanager
async def loopback(root: Path, mode: str) -> AsyncIterator[sdk.ClaudeAgentOptions]:
    runner = web.AppRunner(provider(root, mode))
    await runner.setup()
    try:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            opts = options(root, sock.getsockname()[1], mode)
            await web.SockSite(runner, sock.dup()).start()
            with patch.dict("os.environ", {"CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK": "1"}, clear=True):
                async with asyncio.timeout(35):
                    yield opts
    finally:
        await runner.cleanup()


async def run_native(root: Path, mode: str, *, via_turn: bool = False) -> list:
    async with loopback(root, mode) as opts:
        if via_turn:
            return await collect_app(opts)
        async with sdk.ClaudeSDKClient(opts) as client:
            return await collect(client, root, mode)
