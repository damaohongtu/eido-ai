"""Opt-in native integration probe. Run with NATIVE_LOOPBACK=1 and pytest -s."""

import asyncio
import os
import secrets
import sys
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or os.environ.get("NATIVE_LOOPBACK") != "1",
    reason="requires opt-in and macOS sandbox-exec (no unconfined fallback)",
)


@pytest.mark.parametrize("mode", ["foreground", "background", "stop"])
def test_native_loopback(mode: str) -> None:
    from .fixtures.native_loopback import run_native

    with TemporaryDirectory(dir="/private/tmp") as tmp:
        root = Path(tmp)
        token = "PROBE_" + secrets.token_hex(16)
        (root / "value").write_text(token)
        frames = asyncio.run(run_native(root, mode))
        results = [m for m in frames if type(m).__name__ == "ResultMessage"]
        starts = [m for m in frames if type(m).__name__ == "TaskStartedMessage"]
        assert starts and starts[0].tool_use_id == "tool_agent"
        tid = starts[0].task_id
        assert starts[0].data["is_backgrounded"] == (mode != "foreground")
        assert all(not m.is_error for m in results)
        if mode == "stop":
            assert results[-1].result == "fence"
            assert (root / "started").exists() and not (root / "late").exists()
            assert any(
                getattr(m, "status", None) in ("killed", "stopped")
                and m.task_id == starts[0].task_id
                for m in frames
            )
            return
        assert any(
            m.parent_tool_use_id == "tool_agent"
            and any(
                getattr(b, "tool_use_id", None) == "tool_read" and token in b.content
                for b in m.content
            )
            for m in frames
            if type(m).__name__ == "UserMessage"
        )
        assert any(
            type(m).__name__ == "TaskUpdatedMessage"
            and m.task_id == tid
            and m.patch["status"] == "completed"
            for m in frames
        )
        assert any(
            type(m).__name__ == "TaskNotificationMessage"
            and m.task_id == tid
            and m.tool_use_id == "tool_agent"
            and m.summary == "child " + token
            and Path(m.output_file).is_relative_to(root)
            for m in frames
        )
        receipts = [
            m
            for m in frames
            if type(m).__name__ == "UserMessage"
            and any(getattr(b, "tool_use_id", None) == "tool_agent" for b in m.content)
        ]
        assert receipts and not receipts[0].parent_tool_use_id
        assert results[-1].result == "parent " + token and not results[-1].is_error
        if mode == "foreground":
            assert token in str(receipts[0].content) and results[-1].origin is None
            assert receipts[0].tool_use_result["status"] == "completed"
            assert receipts[0].tool_use_result["agentId"] == tid
            assert receipts[0].tool_use_result["content"] == [
                {"type": "text", "text": "child " + token}
            ]
        else:
            assert token not in str(receipts[0].content)
            assert results[-1].origin == {"kind": "task-notification"}
            assert receipts[0].tool_use_result["agentId"] == tid
            assert receipts[0].tool_use_result["status"] == "async_launched"
            assert receipts[0].tool_use_result["isAsync"] is True
            assert results[0].result == "waiting" and results[0].origin is None


def test_background_via_app(monkeypatch: pytest.MonkeyPatch) -> None:
    from .fixtures.native_loopback import run_native

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    with TemporaryDirectory(dir="/private/tmp") as tmp:
        root = Path(tmp)
        with chdir(root):  # app config resolves .env relative to cwd
            token = "PROBE_" + secrets.token_hex(16)
            (root / "value").write_text(token)
            events = asyncio.run(run_native(root, "background", via_turn=True))
        assert [e["content"] for e in events if e["type"] == "content"] == [
            "waiting",
            "parent " + token,
        ]
        cards = [e["data"] for e in events if e["type"] == "subagent"]
        assert cards[-1]["status"] == "completed" and cards[-1]["summary"] == "child " + token
        assert {c["id"] for c in cards} == {"tool_agent"}
        assert all(e["type"] != "error" for e in events)


@pytest.mark.parametrize("mode", ["parallel", "parallel_together"])
def test_parallel_background_via_app(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    from .fixtures.native_loopback import run_native

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    with TemporaryDirectory(dir="/private/tmp") as tmp, chdir(tmp):
        root = Path(tmp)
        values = {side: "PROBE_" + secrets.token_hex(16) for side in ("left", "right")}
        for side, value in values.items():
            (root / side).write_text(value)
        events = asyncio.run(run_native(root, mode, via_turn=True))

    assert not any(e["type"] == "error" for e in events), events
    cards = {e["data"]["id"]: e["data"] for e in events if e["type"] == "subagent"}
    assert {k: (c["status"], c.get("summary")) for k, c in cards.items()} == {
        side: ("completed", "child " + value) for side, value in values.items()
    }
    replies = [e["content"] for e in events if e["type"] == "content"]
    assert replies[-1] == "parent " + " ".join(sorted(values.values())), replies


def test_whole_turn_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    from .fixtures.native_loopback import loopback

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    with TemporaryDirectory(dir="/private/tmp") as tmp, chdir(tmp):
        root = Path(tmp)

        async def exercise() -> None:
            async with loopback(root, "stop") as opts:
                from .fixtures.native_turn_stop import check_stop_route

                await check_stop_route(root, opts, monkeypatch)

        asyncio.run(exercise())
