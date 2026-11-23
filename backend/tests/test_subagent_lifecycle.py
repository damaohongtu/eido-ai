"""A tool request, a running native task and a returned report are distinct."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from claude_agent_sdk.types import (
    AssistantMessage,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from app.services.chat.events import ChatStreamState
from app.services.claude.event_adapter import ClaudeEventAdapter
from app.services.claude.turn import stream_turn


def request(background=False):
    return AssistantMessage(
        [
            ToolUseBlock(
                "tool",
                "Agent",
                {
                    "description": "读取样本",
                    "run_in_background": background,
                },
            )
        ],
        "model",
    )


def native(subtype, **kwargs):
    return SystemMessage(subtype, {"task_id": "task", **kwargs})


def started():
    return native("task_started", task_type="local_agent", tool_use_id="tool")


def reply(text, **kwargs):
    return UserMessage([ToolResultBlock("tool", text)], **kwargs)


def rows(adapter, message):
    return [e["data"] for e in adapter.events(message) if e["type"] == "subagent"]


def test_foreground_tool_result_is_not_parent_answer():
    a = ClaudeEventAdapter()
    assert rows(a, request()) == [{"id": "tool", "title": "读取样本", "status": "requested"}]
    assert rows(a, started())[0]["status"] == "running"
    assert a.events(AssistantMessage([TextBlock("private child text")], "model", "tool")) == []
    (row,) = rows(a, reply([{"type": "text", "text": "the report"}]))
    assert (row["id"], row["status"], row["summary"]) == ("tool", "completed", "the report")
    assert not rows(a, started())  # late progress cannot reopen a terminal card


def test_terminal_patch_without_notification_and_non_agent_tasks():
    a = ClaudeEventAdapter()
    assert not rows(a, native("task_started", task_type="local_bash", description="server"))
    rows(a, request(True))
    rows(a, started())
    assert not rows(a, reply("launch receipt", tool_use_result={"status": "async_launched"}))
    (stopped,) = rows(a, native("task_updated", patch={"status": "killed"}))
    assert stopped["status"] == "stopped"
    assert not rows(a, native("task_updated", patch={"status": "killed"}))
    # A TaskStop may emit only this patch: no parent wake-up is guaranteed.
    assert not a.tasks.needs_continuation(None)


def test_native_receipt_not_requested_input_identifies_background_task():
    a = ClaudeEventAdapter()
    rows(a, request())
    rows(a, reply("launch receipt", tool_use_result={"isAsync": True, "agentId": "task"}))
    assert a.tasks.active_ids == {"task"} and a.tasks.needs_continuation(None)
    assert (
        rows(a, native("task_updated", patch={"status": "completed"}))[0]["status"] == "completed"
    )


def test_rejected_or_foreground_only_delegation_does_not_hold_the_turn_open():
    a = ClaudeEventAdapter()
    rows(a, request(True))
    assert not a.tasks.needs_continuation(None)  # A request alone does not spawn anything.
    failed = UserMessage([ToolResultBlock("tool", "not permitted", is_error=True)])
    assert rows(a, failed)[0]["status"] == "failed" and not a.tasks.needs_continuation(None)
    b = ClaudeEventAdapter()
    rows(b, request(True))
    (card,) = rows(
        b,
        reply(
            "tool statistics",
            tool_use_result={
                "status": "completed",
                "content": [{"type": "text", "text": "report"}],
            },
        ),
    )
    assert card["summary"] == "report"


@pytest.mark.parametrize("together", [True, False])
def test_two_notices_need_two_parent_results(together):
    a = ClaudeEventAdapter()
    for ident in ("a", "b"):
        a.events(AssistantMessage([ToolUseBlock(ident, "Agent", {})], "m"))
        a.events(
            native(
                "task_started",
                task_id=ident,
                tool_use_id=ident,
                task_type="local_agent",
                is_backgrounded=True,
            )
        )
    assert a.tasks.needs_continuation(None)

    def finish(ident):
        a.events(native("task_notification", task_id=ident, status="completed"))

    finish("a")
    if together:
        finish("b")
    a.events(SystemMessage("init", {}))
    if not together:
        finish("b")
    a.events(AssistantMessage([TextBlock("report a")], "m"))
    origin = {"kind": "task-notification"}
    assert a.tasks.needs_continuation(origin)
    a.events(AssistantMessage([TextBlock("report b")], "m"))
    assert not a.tasks.needs_continuation(origin)


@pytest.mark.parametrize("agent_notified_early", [False, True])
def test_background_shell_reply_cannot_acknowledge_agent_report(agent_notified_early):
    a = ClaudeEventAdapter()
    a.events(request())
    a.events(native("task_started", tool_use_id="tool", is_backgrounded=True))
    assert a.tasks.needs_continuation(None)
    a.events(native("task_updated", patch={"status": "completed"}))
    a.events(native("task_notification", task_id="shell", status="completed"))
    notice = native("task_notification", status="completed")
    if agent_notified_early:
        a.events(notice)
    a.events(AssistantMessage([TextBlock("shell output")], "m"))
    assert a.tasks.needs_continuation({"kind": "task-notification"})
    if not agent_notified_early:
        a.events(notice)
    a.events(AssistantMessage([TextBlock("agent report")], "m"))
    assert not a.tasks.needs_continuation({"kind": "task-notification"})


def test_unfinished_child_is_not_shown_as_running_in_final_history():
    state = ChatStreamState()
    state.apply({"type": "subagent", "data": {"id": "a", "title": "read", "status": "running"}})
    state.record_error("disconnected")
    assert state.extra()["childStatusUnknown"]


def test_terminal_status_and_partial_text_persist_on_stop():
    state = ChatStreamState()
    for key, status in [("a", "requested"), ("b", "running"), ("a", "completed")]:
        state.apply({"type": "subagent", "data": {"id": key, "title": key, "status": status}})
    state.apply({"type": "content", "content": "部分正文"})
    state.apply({"type": "turn_stopped"})
    assert state.content == "部分正文"
    assert state.extra()["stopped"]
    assert [row["status"] for row in state.extra()["subagents"]] == ["completed", "stopped"]


@pytest.mark.asyncio
@pytest.mark.parametrize("early", [True, False])
async def test_wait_for_parent_to_use_background_report_even_if_child_finished_first(early):
    def result(origin=None):
        return ResultMessage("success", 1, 1, False, 1, "s", origin=origin)

    terminal = native("task_notification", status="completed", summary="样本结果")
    frames = [
        request(True),
        started(),
        reply("launched", tool_use_result={"status": "async_launched"}),
    ]
    frames += [terminal, result()] if early else [result(), terminal]
    frames += [
        AssistantMessage([TextBlock("主会话汇总")], "model"),
        result({"kind": "task-notification"}),
    ]

    events = await replay(frames)
    assert [e["content"] for e in events if e["type"] == "content"] == ["主会话汇总"]
    assert [e["data"]["status"] for e in events if e["type"] == "subagent"] == [
        "requested",
        "running",
        "completed",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", [None, {"kind": "human"}])
async def test_prior_task_notification_does_not_finish_new_user_turn(origin):
    frames = [
        ResultMessage("success", 1, 1, False, 0, "s", origin={"kind": "task-notification"}),
        AssistantMessage([TextBlock("fence")], "model"),
        ResultMessage("success", 1, 1, False, 1, "s", origin=origin),
    ]
    events = await replay(frames)
    assert [e["content"] for e in events if e["type"] == "content"] == ["fence"]


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_no_parent_reply_after_child_completion_fails_instead_of_hanging(
    monkeypatch, partial
):
    from app.core.config import settings

    monkeypatch.setattr(settings, "API_TIMEOUT_MS", 20)
    frames = [
        request(),
        native("task_started", tool_use_id="tool", is_backgrounded=True),
        ResultMessage("success", 1, 1, False, 1, "s"),
        native("task_updated", patch={"status": "completed"}),
    ]
    if partial:
        frames.append(AssistantMessage([TextBlock("部分汇总")], "model"))
    with pytest.raises(RuntimeError, match="未收到主会话"):
        await replay(frames, idle=True)


@pytest.mark.asyncio
async def test_killed_child_after_user_result_does_not_require_notification():
    frames = [
        request(),
        native("task_started", tool_use_id="tool", is_backgrounded=True),
        ResultMessage("success", 1, 1, False, 1, "s"),
        native("task_updated", patch={"status": "killed"}),
    ]
    events = await replay(frames)
    assert events[-1]["data"]["status"] == "stopped"


async def replay(frames, *, idle=False):
    async def query(prompt):
        assert prompt == "test"

    async def receive_messages():
        for frame in frames:
            yield frame
        if idle:
            await asyncio.sleep(0.2)
        pytest.fail("read beyond this turn")

    turn = SimpleNamespace(
        client=SimpleNamespace(query=query, receive_messages=receive_messages),
        warm_hit=False,
        connect_ms=0,
        healthy=False,
        active_task_ids=set(),
    )

    @asynccontextmanager
    async def acquire(**kwargs):
        yield turn

    events = [
        e
        async for e in stream_turn(
            SimpleNamespace(turn=acquire),
            "test",
            options=SimpleNamespace(resume=None, tools=[], cwd=".", model="m"),
            signature=(),
            user_id="u",
            session_id="s",
            save_session=lambda _sid: None,
            runtime_mode="agent",
            skill_count=0,
        )
    ]
    assert turn.healthy and not turn.active_task_ids
    return events
