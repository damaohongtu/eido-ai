import asyncio
import json
import logging
import sys
import types
from pathlib import Path

import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.core.logging_context import reset_session_id, set_session_id
from app.services.claude.event_adapter import ClaudeEventAdapter
from app.services.claude.prompt import auth_error, auth_summary, build_agent_env, build_prompt
from app.services.claude.runtime import ClaudeRuntime
from app.services.projects.context import ProjectContext


def test_sdk_message_logging_keeps_complete_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    class AssistantMessage:
        pass

    class ResultMessage:
        pass

    class SystemMessage:
        pass

    class TextBlock:
        pass

    class ThinkingBlock:
        pass

    class ToolResultBlock:
        pass

    class ToolUseBlock:
        pass

    class UserMessage:
        pass

    sdk_module = types.ModuleType("claude_agent_sdk")
    sdk_module.__path__ = []
    sdk_types = types.ModuleType("claude_agent_sdk.types")
    for message_type in (
        AssistantMessage,
        ResultMessage,
        SystemMessage,
        TextBlock,
        ThinkingBlock,
        ToolResultBlock,
        ToolUseBlock,
        UserMessage,
    ):
        setattr(sdk_types, message_type.__name__, message_type)
    sdk_module.types = sdk_types
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", sdk_module)
    monkeypatch.setitem(sys.modules, "claude_agent_sdk.types", sdk_types)

    long_tail = "完整日志结尾"
    text_block = TextBlock()
    text_block.text = "正文" + "x" * 300 + "\n" + long_tail
    tool_block = ToolUseBlock()
    tool_block.name = "Bash"
    tool_block.input = {"command": "echo " + "y" * 300 + long_tail}
    assistant = AssistantMessage()
    assistant.content = [text_block, tool_block]

    session_token = set_session_id("session-log-test")
    try:
        with caplog.at_level(logging.DEBUG, logger="app.services.claude.event_adapter"):
            ClaudeEventAdapter().log_message(assistant)
    finally:
        reset_session_id(session_token)

    messages = [record.getMessage() for record in caplog.records]
    assert any("[Assistant/Text]" in message and long_tail in message for message in messages)
    assert any("[Tool/Call]" in message and long_tail in message for message in messages)
    assert not any("…" in message for message in messages)


def _write_skill(root: Path, skill_id: str, *, name: str, description: str) -> Path:
    skill_dir = root / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n",
        encoding="utf-8",
    )
    return skill_dir


def test_skill_scan_caches_parsed_metadata_and_refreshes_on_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    skills_root = tmp_path / "skills"
    skill_dir = _write_skill(skills_root / "system", "demo", name="Demo", description="first")
    service = ClaudeRuntime(skills_root, tmp_path)
    original = service.catalog.read_metadata
    calls = 0

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(service.catalog, "read_metadata", counted)

    assert service.catalog.scan_skills()[0].description == "first"
    assert calls == 1
    assert service.catalog.scan_skills()[0].description == "first"
    assert calls == 1

    # TTL 到期但 stat 指纹未变化时，仍不重新读取正文。
    service.catalog._skill_cache[""].expires_at = 0
    assert service.catalog.scan_skills()[0].description == "first"
    assert calls == 1

    (skill_dir / "SKILL.md").write_text(
        "---\nname: Demo\ndescription: second and longer\n---\n",
        encoding="utf-8",
    )
    service.catalog._skill_cache[""].expires_at = 0
    assert service.catalog.scan_skills()[0].description == "second and longer"
    assert calls == 2


def test_native_skill_mapping_preserves_user_override(tmp_path: Path):
    skills_root = tmp_path / "skills"
    system_demo = _write_skill(
        skills_root / "system", "demo", name="System Demo", description="system"
    )
    other = _write_skill(skills_root / "system", "other", name="Other", description="other")
    private_demo = _write_skill(
        skills_root / "users" / "u1",
        "demo",
        name="Private Demo",
        description="private",
    )
    cwd = tmp_path / "session"
    service = ClaudeRuntime(skills_root, tmp_path)

    revision, count = service.catalog.materialize_native_view(cwd, user_id="u1")

    native_root = cwd / ".claude" / "skills"
    assert count == 2
    assert len(revision) == 2
    assert (native_root / "demo").is_symlink()
    assert (native_root / "demo").resolve() == private_demo.resolve()
    assert (native_root / "other").resolve() == other.resolve()
    manifest = json.loads(
        (cwd / ".claude" / ".eido-native-skills.json").read_text(encoding="utf-8")
    )
    assert manifest["demo"] == str(private_demo.resolve())
    manifest_path = cwd / ".claude" / ".eido-native-skills.json"
    manifest_mtime = manifest_path.stat().st_mtime_ns
    assert service.catalog.materialize_native_view(cwd, user_id="u1") == (revision, count)
    assert manifest_path.stat().st_mtime_ns == manifest_mtime

    (private_demo / "SKILL.md").unlink()
    service.catalog.invalidate_skill_cache(user_id="u1")
    service.catalog.materialize_native_view(cwd, user_id="u1")
    assert (native_root / "demo").resolve() == system_demo.resolve()


def test_resume_prompt_does_not_repeat_project_or_skill_catalog(tmp_path: Path):
    service = ClaudeRuntime(tmp_path / "skills", tmp_path)
    project = ProjectContext(
        id="p1",
        name="Project Alpha",
        description="project description",
        instructions="repeat-me " * 100,
        context_revision=3,
        applied_context_revision=3,
        files=(),
    )

    first = build_prompt(
        skills_dir=service.catalog.skills_dir,
        fallback_skills_index="",
        cwd=tmp_path,
        latest_user_text="first request",
        context=None,
        resume=False,
        project_context=project,
        conversation_history="old history",
        native_skills=True,
    )
    resumed = build_prompt(
        skills_dir=service.catalog.skills_dir,
        fallback_skills_index="",
        cwd=tmp_path,
        latest_user_text="follow up",
        context="pipeline output",
        resume=True,
        project_context=project,
        conversation_history="old history",
        native_skills=True,
    )

    assert "Project Alpha" in first
    assert "old history" in first
    assert "原生 Skills" in first
    assert "可用技能列表" not in first
    assert "Project Alpha" not in resumed
    assert "repeat-me" not in resumed
    assert "old history" not in resumed
    assert "follow up" in resumed
    assert "pipeline output" in resumed


def test_client_pool_reuses_connection_and_reset_disconnects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    clients = []

    class FakeClient:
        def __init__(self, options):
            self.options = options
            self.connected = False
            self.disconnected = False
            clients.append(self)

        async def connect(self):
            self.connected = True

        async def disconnect(self):
            self.disconnected = True

    fake_sdk = types.ModuleType("claude_agent_sdk")
    fake_sdk.ClaudeSDKClient = FakeClient
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", fake_sdk)
    service = ClaudeRuntime(tmp_path / "skills", tmp_path)

    async def exercise():
        first, warm, _ = await service.sessions.acquire(
            options=object(),
            user_id="u1",
            session_id="s1",
            signature=("rev1",),
        )
        assert not warm
        assert first.client.sdk.connected
        await service.sessions.release(first, healthy=True)

        second, warm, _ = await service.sessions.acquire(
            options=object(),
            user_id="u1",
            session_id="s1",
            signature=("rev1",),
        )
        assert warm
        assert second is first
        await service.sessions.release(second, healthy=True)

        service.reset_session("s1")
        if service.sessions._cleanup_tasks:
            await next(iter(service.sessions._cleanup_tasks))
        assert clients[0].disconnected
        assert not service.sessions.entries

    asyncio.run(exercise())


def test_reset_user_evicts_only_that_users_clients(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    clients = []

    class FakeClient:
        def __init__(self, options):
            self.disconnected = False
            clients.append(self)

        async def connect(self):
            pass

        async def disconnect(self):
            self.disconnected = True

    fake_sdk = types.ModuleType("claude_agent_sdk")
    fake_sdk.ClaudeSDKClient = FakeClient
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", fake_sdk)
    service = ClaudeRuntime(tmp_path / "skills", tmp_path)

    async def exercise():
        first, _, _ = await service.sessions.acquire(
            options=object(), user_id="u1", session_id="s1", signature=("rev",)
        )
        second, _, _ = await service.sessions.acquire(
            options=object(), user_id="u2", session_id="s2", signature=("rev",)
        )
        await service.sessions.release(first, healthy=True)
        await service.sessions.release(second, healthy=True)

        service.reset_user("u1")
        if service.sessions._cleanup_tasks:
            await asyncio.gather(*tuple(service.sessions._cleanup_tasks))
        assert clients[0].disconnected
        assert not clients[1].disconnected
        assert list(service.sessions.entries) == [("u2", "s2")]
        await service.shutdown()

    asyncio.run(exercise())


def test_agent_env_passes_settings_credentials_and_isolates_auto_memory(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        "app.core.user_token.create_user_token", lambda user_id: f"token-for-{user_id}"
    )
    monkeypatch.setattr(settings, "ANTHROPIC_BASE_URL", "https://api.example.test")
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", SecretStr("test-api-key"))
    monkeypatch.setattr(settings, "ANTHROPIC_AUTH_TOKEN", SecretStr(""))
    env = build_agent_env("u1", "s1", "p1")
    assert env["ANTHROPIC_BASE_URL"] == "https://api.example.test"
    assert env["ANTHROPIC_API_KEY"] == "test-api-key"
    assert "ANTHROPIC_AUTH_TOKEN" not in env
    assert env["API_TIMEOUT_MS"] == str(settings.API_TIMEOUT_MS)
    assert "CLAUDE_CODE_DISABLE_AUTO_MEMORY" not in env
    assert env["CLAUDE_CODE_SIMPLE_SYSTEM_PROMPT"] == "1"
    assert env["CLAUDE_CONFIG_DIR"]
    assert {"127.0.0.1", "localhost", "::1"}.issubset(set(env["NO_PROXY"].split(",")))
    assert env["no_proxy"] == env["NO_PROXY"]
    assert env["EIDO_USER_TOKEN"] == "token-for-u1"
    assert env["EIDO_SESSION_ID"] == "s1"
    assert env["EIDO_PROJECT_ID"] == "p1"


def test_agent_env_injects_langfuse_tracing_headers(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        "app.core.user_token.create_user_token", lambda user_id: f"token-for-{user_id}"
    )

    env = build_agent_env("u1", "s1")
    assert env["ANTHROPIC_CUSTOM_HEADERS"] == (
        "langfuse_session_id: s1\nlangfuse_trace_user_id: u1"
    )

    # 只有 user_id 时仅注入 trace_user_id。
    env = build_agent_env("u1", None)
    assert env["ANTHROPIC_CUSTOM_HEADERS"] == "langfuse_trace_user_id: u1"

    # 只有 session_id 时仅注入 session_id。
    env = build_agent_env(None, "s1")
    assert env["ANTHROPIC_CUSTOM_HEADERS"] == "langfuse_session_id: s1"

    # 两者都缺失时不设置该变量。
    env = build_agent_env(None, None)
    assert "ANTHROPIC_CUSTOM_HEADERS" not in env


def test_agent_auth_requires_noninteractive_credential():
    assert auth_error({}) is not None
    assert auth_error({"ANTHROPIC_API_KEY": "key"}) is None
    assert auth_error({"CLAUDE_CODE_USE_BEDROCK": "1"}) is None
    assert auth_summary(
        {
            "ANTHROPIC_API_KEY": "must-not-appear-in-summary",
            "ANTHROPIC_BASE_URL": "https://gateway.example.test/anthropic",
        }
    ) == ("api_key", "gateway.example.test")
