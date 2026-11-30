"""Behavioral regression tests; no paid API or real user data."""

import asyncio
import json

import pytest
from claude_agent_sdk.types import (
    AssistantMessage,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TextBlock,
)
from pydantic import SecretStr

from app.core.config import settings
from app.schemas.chat import Message
from app.services.chat.session_store import ChatSessionStore
from app.services.chat.session_workspace import SessionWorkspaceManager
from app.services.claude.context import format_recent_conversation, prepare_recovery_context
from app.services.claude.event_adapter import ClaudeEventAdapter
from app.services.claude.prompt import build_prompt, build_qa_prompt
from app.services.claude.runtime import ClaudeRuntime


def payloads(events):
    return [event for event in events if isinstance(event, dict)]


def result(error=False, **kwargs):
    return ResultMessage(
        subtype="success",
        duration_ms=12,
        duration_api_ms=10,
        is_error=error,
        num_turns=1,
        session_id="native-session",
        **kwargs,
    )


def delta(text, parent=None):
    return StreamEvent(
        uuid="event",
        session_id="native-session",
        parent_tool_use_id=parent,
        event={"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}},
    )


def test_partial_text_is_immediate_and_full_message_is_not_duplicated():
    converter = ClaudeEventAdapter()
    assert converter.events(delta("first")) == [{"type": "content", "content": "first"}]
    assert converter.events(delta("child", "tool-1")) == []
    assert converter.events(AssistantMessage(content=[TextBlock("first")], model="sonnet")) == []
    assert converter.events(AssistantMessage(content=[TextBlock("second")], model="sonnet")) == [
        {"type": "content", "content": "second"}
    ]
    assert converter.events(result(True, result="failed"))[0]["type"] == "error"


def test_recovery_keeps_early_goal_and_retrieves_old_evidence(tmp_path):
    history = [{"role": "user", "content": "原始目标：分析所有行业，保持精确数字。"}]
    history += [{"role": "assistant", "content": f"中间工作 {i}"} for i in range(110)]
    history[10]["content"] = "关键参考：净利润为 987654321 元。"
    history += [{"role": "user", "content": "确认之前净利润的精确数字"}]
    text = format_recent_conversation(history)
    assert "原始目标" in text and "987654321" in text
    assert len(text) <= 12000
    prepare_recovery_context(tmp_path, None, None, history)
    archive = tmp_path / ".eido-context/conversation.jsonl"
    assert len(archive.read_text().splitlines()) == len(history)
    assert "中间工作 80" in archive.read_text()


def test_large_context_keeps_the_tail_on_disk(tmp_path):
    service = ClaudeRuntime(tmp_path / "skills", tmp_path)
    context = "网页正文 " * 5000 + "TAIL-IMPORTANT"
    prompt = build_prompt(
        skills_dir=service.catalog.skills_dir,
        fallback_skills_index="",
        cwd=tmp_path,
        latest_user_text="分析",
        context=context,
        resume=True,
    )
    assert len(prompt) < 2000
    assert next((tmp_path / ".eido-context").glob("*.md")).read_text().endswith("TAIL-IMPORTANT")


def test_qa_prompt_truncates_context_without_unreadable_file_reference(tmp_path):
    prompt = build_qa_prompt(
        cwd=tmp_path,
        latest_user_text="概括网页",
        context="网页正文 " * 5000,
        resume=False,
    )
    assert len(prompt) < 5000
    assert "问答模式已截断" in prompt
    assert not (tmp_path / ".eido-context").exists()


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    from app.services.chat import session_store as chat_session_store
    from app.services.chat import session_workspace
    from app.services.mcp import config_store as mcp_config_store

    store = ChatSessionStore(tmp_path / "db.sqlite")
    store.connect()
    store.create_session("u1", title="Test", session_id="session1")
    monkeypatch.setattr(chat_session_store, "_instance", store)
    monkeypatch.setattr(
        session_workspace, "_instance", SessionWorkspaceManager(tmp_path / "workspaces")
    )

    class MCP:
        def sdk_servers(self, user):
            return {}, 0

    monkeypatch.setattr(mcp_config_store, "get_mcp_config_store", lambda: MCP())
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", SecretStr("test-not-a-real-key"))
    monkeypatch.setattr(settings, "EIDO_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setattr(settings, "ANTHROPIC_MODEL", "")
    monkeypatch.setattr(
        settings,
        "CLAUDE_MODEL_CATALOG_JSON",
        '{"default":"sonnet","models":['
        '{"id":"sonnet","model":"sonnet"},'
        '{"id":"opus","model":"opus"}]}',
    )
    service = ClaudeRuntime(tmp_path / "skills", tmp_path)
    yield service, store
    store.close()


def test_runtime_uses_native_options_persists_init_and_switches_model(runtime, monkeypatch):
    import claude_agent_sdk

    service, store = runtime
    clients = []

    class Client:
        def __init__(self, options):
            self.options = options
            self.prompts = []
            clients.append(self)

        async def connect(self):
            self.owner = asyncio.current_task()

        async def disconnect(self):
            assert self.owner is asyncio.current_task()

        async def query(self, prompt):
            self.prompts.append(prompt)

        async def receive_messages(self):
            yield SystemMessage(subtype="init", data={"session_id": "native-session"})
            # SID is durable before any text/tool output.
            assert store.get_claude_session_id("u1", "session1") == "native-session"
            yield delta("hello")
            yield AssistantMessage(content=[TextBlock("hello")], model=self.options.model)
            yield result()

    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", Client)

    async def exercise():
        for i, model in enumerate(["sonnet", "sonnet", "opus"]):
            text = f"question {i}"
            store.append_message("u1", "session1", message_id=f"u{i}", role="user", content=text)
            events = [
                e
                async for e in service.stream_events(
                    [Message(role="user", content=text)],
                    user_id="u1",
                    session_id="session1",
                    model=model,
                )
            ]
            assert (
                "".join(p["content"] for p in payloads(events) if p["type"] == "content") == "hello"
            )
            assert not [p for p in payloads(events) if p["type"] == "error"]
        assert len(clients) == 2
        assert len(clients[0].prompts) == 2
        assert clients[1].options.resume == "native-session"
        assert clients[1].options.model == "opus"
        assert clients[0].options.include_partial_messages
        assert "PreCompact" in clients[0].options.hooks
        assert json.loads(clients[0].options.settings)["autoMemoryEnabled"]
        await service.shutdown()

    asyncio.run(exercise())


def test_qa_profile_is_one_turn_text_only(runtime, monkeypatch):
    import claude_agent_sdk

    service, _ = runtime
    clients = []

    class Client:
        def __init__(self, options):
            self.options = options
            clients.append(self)

        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def query(self, prompt):
            self.prompt = prompt

        async def receive_messages(self):
            yield SystemMessage(subtype="init", data={"session_id": "qa-native-session"})
            yield AssistantMessage(content=[TextBlock("你好")], model="sonnet")
            yield result()

    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", Client)

    async def exercise():
        events = [
            event
            async for event in service.stream_events(
                [Message(role="user", content="hi")],
                user_id="u1",
                session_id="session1",
                model="sonnet",
                runtime_mode="qa",
            )
        ]
        assert any(item.get("content") == "你好" for item in payloads(events))
        options = clients[0].options
        assert options.max_turns == 1
        assert options.effort == "low"
        assert options.tools == []
        assert options.allowed_tools == []
        assert options.mcp_servers == {}
        assert options.setting_sources == []
        assert options.skills is None
        assert options.hooks == {}
        assert options.permission_mode == "dontAsk"
        assert not json.loads(options.settings)["autoMemoryEnabled"]
        assert isinstance(options.system_prompt, str)
        await service.shutdown()

    asyncio.run(exercise())


@pytest.mark.parametrize("mode", ["agent", "qa"])
def test_system_instructions_land_in_system_prompt(runtime, monkeypatch, mode):
    import claude_agent_sdk

    service, _ = runtime
    clients = []

    class Client:
        def __init__(self, options):
            self.options = options
            clients.append(self)

        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def query(self, prompt):
            pass

        async def receive_messages(self):
            yield SystemMessage(subtype="init", data={"session_id": "native-session"})
            yield AssistantMessage(content=[TextBlock("ok")], model="sonnet")
            yield result()

    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", Client)

    async def exercise():
        events = [
            e
            async for e in service.stream_events(
                [Message(role="user", content="hi")],
                user_id="u1",
                session_id="session1",
                runtime_mode=mode,
                system_instructions="先输出时间",
            )
        ]
        assert not any(p["type"] == "error" for p in payloads(events))
        system_prompt = clients[0].options.system_prompt
        if mode == "agent":
            assert "先输出时间" in system_prompt["append"]
        else:
            assert "先输出时间" in system_prompt
        await service.shutdown()

    asyncio.run(exercise())


def test_prepare_chat_turn_extracts_system_instructions(runtime, monkeypatch):
    from app.schemas.chat import ChatRequest
    from app.services.chat.execution_guard import get_chat_execution_guard
    from app.services.chat.turn import prepare_chat_turn
    from app.services.claude import runtime as runtime_module

    service, _ = runtime
    monkeypatch.setattr(runtime_module, "get_claude_runtime", lambda: service)
    turn = prepare_chat_turn(
        "u1",
        ChatRequest(
            session_id="session1",
            assistant_message_id="reply",
            messages=[
                Message(role="system", content="先输出时间"),
                Message(role="system", content="再输出目录"),
                Message(role="user", content="开始"),
            ],
        ),
    )
    try:
        assert turn.system_instructions == "先输出时间\n\n再输出目录"
    finally:
        get_chat_execution_guard().release("session1")


def test_rate_limit_resumes_without_replaying_the_original_task(runtime, monkeypatch):
    import claude_agent_sdk
    from claude_agent_sdk.types import RateLimitEvent, RateLimitInfo

    service, store = runtime
    clients = []

    class Client:
        def __init__(self, options):
            self.options = options
            self.prompts = []
            clients.append(self)

        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def query(self, prompt):
            self.prompts.append(prompt)

        async def receive_messages(self):
            yield SystemMessage(subtype="init", data={"session_id": "native-session"})
            if len(clients) == 1:
                yield RateLimitEvent(
                    rate_limit_info=RateLimitInfo(status="rejected", resets_at=1),
                    uuid="limit",
                    session_id="native-session",
                )
                yield result(True, api_error_status=429)
            else:
                yield AssistantMessage(content=[TextBlock("finished")], model="sonnet")
                yield result()

    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", Client)

    async def exercise():
        store.append_message("u1", "session1", message_id="u1", role="user", content="执行唯一任务")
        events = [
            e
            async for e in service.stream_events(
                [Message(role="user", content="执行唯一任务")], user_id="u1", session_id="session1"
            )
        ]
        data = payloads(events)
        assert len(clients) == 2
        assert clients[1].options.resume == "native-session"
        assert "执行唯一任务" not in clients[1].prompts[0]
        assert "继续尚未完成" in clients[1].prompts[0]
        assert not any(p["type"] == "error" for p in data)
        assert any("模型额度受限" in p.get("content", "") for p in data)
        assert any(p["type"] == "workflow_complete" for p in data)
        await service.shutdown()

    asyncio.run(exercise())


@pytest.mark.parametrize("phase", ["connect", "running", "quota"])
async def test_explicit_stop_confirms_teardown_without_retry_or_completion(
    runtime, monkeypatch, phase
):
    import claude_agent_sdk

    from app.services.chat.execution_guard import TurnStop

    runtime, _ = runtime
    stop = TurnStop("reply")
    ready, closing, allow_close = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls, events = [], []

    class Client:
        def __init__(self, options):
            calls.append("client")

        async def connect(self):
            if phase == "connect":
                ready.set()
                await asyncio.Event().wait()

        async def query(self, prompt):
            calls.append("query")

        async def receive_messages(self):
            yield SystemMessage(subtype="init", data={"session_id": "native"})
            if phase == "quota":
                yield result(True, api_error_status=429)
            else:
                yield delta("partial")
                await asyncio.Event().wait()

        async def interrupt(self):
            calls.append("interrupt")

        async def stop_task(self, task_id):
            calls.append(task_id)

        async def disconnect(self):
            closing.set()
            if phase != "quota":
                await allow_close.wait()
            calls.append("closed")

    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", Client)

    async def drain():
        async for event in runtime.stream_events(
            [Message(role="user", content="hi")], user_id="u1", session_id="session1", stop=stop
        ):
            events.append(event)
            if isinstance(event, dict) and (
                event.get("content") == "partial" or "额度受限" in event.get("content", "")
            ):
                ready.set()

    task = asyncio.create_task(drain())
    try:
        await asyncio.wait_for(ready.wait(), 1)
        if phase == "running":
            runtime.sessions.entries["u1", "session1"].active_task_ids.add("delegated-active")
        assert stop.request()
        await asyncio.wait_for(closing.wait(), 1)
        if phase != "quota":
            assert {"type": "turn_stopped"} not in events
        allow_close.set()
        await asyncio.wait_for(task, 1)
        assert events.count({"type": "turn_stopped"}) == 1
        assert not {"error", "workflow_complete"} & {e["type"] for e in payloads(events)}
        assert not runtime.sessions.entries and calls.count("closed") == calls.count("client") == 1
        if phase == "running":
            assert calls.count("interrupt") == calls.count("delegated-active") == 1
        if phase == "connect":
            assert "query" not in calls
    finally:
        allow_close.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_disconnect_after_explicit_stop_unblocks_full_event_queue(runtime, monkeypatch):
    import claude_agent_sdk

    from app.services.chat.execution_guard import TurnStop

    service, _ = runtime
    stop = TurnStop("reply")
    stopped = asyncio.Event()
    fill = asyncio.Event()

    class Client:
        def __init__(self, options):
            pass

        async def connect(self):
            pass

        async def query(self, prompt):
            pass

        async def receive_messages(self):
            yield delta("ready")
            await fill.wait()
            for _ in range(500):
                yield delta("buffered")

        async def interrupt(self):
            pass

        async def disconnect(self):
            stopped.set()

    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", Client)
    events = service.stream_events(
        [Message(role="user", content="hi")], user_id="u1", session_id="session1", stop=stop
    )
    async for event in events:
        if isinstance(event, dict) and event.get("content") == "ready":
            break
    fill.set()
    await asyncio.sleep(0)  # let producer run until its queue put blocks
    stop.request()
    await asyncio.wait_for(stopped.wait(), 1)
    async with asyncio.timeout(1):
        while not stop.finished:
            await asyncio.sleep(0)
    await asyncio.wait_for(events.aclose(), 1)
    assert not service.sessions.entries


@pytest.mark.parametrize("during_connect", [True, False])
async def test_teardown_failure_quarantines_turn_instead_of_confirming_stop(
    runtime, monkeypatch, during_connect
):
    import claude_agent_sdk

    from app.schemas.chat import ChatRequest
    from app.services.chat.execution_guard import get_chat_execution_guard
    from app.services.chat.turn import prepare_chat_turn
    from app.services.claude import runtime as runtime_module

    service, store = runtime
    ready = asyncio.Event()

    class Client:
        def __init__(self, options):
            pass

        async def connect(self):
            if during_connect:
                ready.set()
                await asyncio.Event().wait()

        async def query(self, prompt):
            pass

        async def interrupt(self):
            raise RuntimeError("already terminating")

        async def receive_messages(self):
            yield delta("partial")
            ready.set()
            await asyncio.Event().wait()

        async def disconnect(self):
            raise RuntimeError("teardown failed")

    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", Client)
    monkeypatch.setattr(runtime_module, "get_claude_runtime", lambda: service)
    turn = prepare_chat_turn(
        "u1",
        ChatRequest(
            session_id="session1",
            assistant_message_id="reply",
            messages=[Message(role="user", content="hi")],
        ),
    )
    guard = get_chat_execution_guard()

    async def drain():
        return [e async for e in turn.events()]

    task = asyncio.create_task(drain())
    try:
        await asyncio.wait_for(ready.wait(), 2)
        assert guard.request_stop("session1", "reply")
        data = payloads(await asyncio.wait_for(task, 2))
        assert "error" in {e["type"] for e in data}
        assert not {"turn_stopped", "workflow_complete"} & {e["type"] for e in data}
        assert guard.is_active("session1")
        assert not store.list_messages("session1", user_id="u1")[-1]["extra"].get("stopped")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        guard.release("session1")


def test_cancelling_a_stream_closes_the_client_and_releases_pool(runtime, monkeypatch):
    import claude_agent_sdk

    service, store = runtime
    disconnected = []

    class Client:
        def __init__(self, options):
            pass

        async def connect(self):
            self.owner = asyncio.current_task()

        async def disconnect(self):
            assert self.owner is asyncio.current_task()
            disconnected.append(True)

        async def query(self, prompt):
            pass

        async def receive_messages(self):
            yield SystemMessage(subtype="init", data={"session_id": "native-session"})
            yield delta("started")
            await asyncio.Event().wait()

    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", Client)

    async def exercise():
        stream = service.stream_events(
            [Message(role="user", content="test")], user_id="u1", session_id="session1"
        )
        async for event in stream:
            if isinstance(event, dict) and event["type"] == "content":
                break
        await asyncio.wait_for(stream.aclose(), 2)
        assert disconnected and not service.sessions.entries
        assert store.get_claude_session_id("u1", "session1") == "native-session"
        await service.shutdown()

    asyncio.run(exercise())
