"""Project API contract tests.

Every fixture uses a temporary SQLite database and temporary workspace roots.
The repository's ``.eido`` directory must never be opened by this module.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient as FastAPITestClient

from app.api.v1.endpoints import chat, projects, sessions, workspace
from app.core.auth import get_current_user_id
from app.core.config import settings
from app.services.chat import session_store as store_module
from app.services.chat import turn as chat_turn
from app.services.chat.events import StreamSignal
from app.services.chat.execution_guard import get_chat_execution_guard
from app.services.chat.session_store import ChatSessionStore
from app.services.chat.session_workspace import SessionWorkspaceManager
from app.services.claude import runtime as claude_runtime_module
from app.services.projects import context as project_context_module
from app.services.projects import workspace as project_workspace_module
from app.services.projects.context import ProjectContext
from app.services.projects.workspace import (
    ProjectWorkspaceManager,
    retry_pending_storage_cleanup,
)


class CapturingChatService:
    """Minimal streaming harness that records the trusted Project snapshot."""

    def __init__(self):
        self.project_context: ProjectContext | None = None
        self.reset_sessions: list[str] = []
        self.messages: list = []
        self.model: str | None = None
        self.runtime_mode: str | None = None
        self.steerable_sessions: set[tuple[str, str]] = set()
        self.steered_messages: list[tuple[str, str, str]] = []
        self.interrupted_sessions: list[tuple[str, str]] = []

    def reset_session(self, session_id: str) -> None:
        self.reset_sessions.append(session_id)

    def can_steer_session(self, user_id: str, session_id: str) -> bool:
        return (user_id, session_id) in self.steerable_sessions

    async def interrupt_session(self, user_id: str, session_id: str) -> bool:
        if not self.can_steer_session(user_id, session_id):
            return False
        self.interrupted_sessions.append((user_id, session_id))
        return True

    async def steer_session(self, user_id: str, session_id: str, content: str) -> bool:
        if not self.can_steer_session(user_id, session_id):
            return False
        self.steered_messages.append((user_id, session_id, content))
        return True

    async def stream_events(
        self,
        messages: list,
        context: str | None = None,
        *,
        user_id: str | None = None,
        session_id: str | None = None,
        project_context: ProjectContext | None = None,
        project_id: str | None = None,
        system_instructions: str = "",
        model: str | None = None,
        runtime_mode: str = "agent",
        stop=None,
    ):
        self.project_context = project_context
        self.messages = list(messages)
        self.model = model
        self.runtime_mode = runtime_mode
        yield {"type": "content", "content": "context received"}
        yield StreamSignal.DONE


@dataclass
class ProjectApiHarness:
    client: FastAPITestClient
    identity: dict[str, str]
    store: ChatSessionStore
    session_workspaces: SessionWorkspaceManager
    project_workspaces: ProjectWorkspaceManager
    chat_service: CapturingChatService

    def login_as(self, user_id: str) -> None:
        self.identity["user_id"] = user_id


@pytest.fixture
def project_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Build only the Project/Session routers around isolated dependencies."""
    store = ChatSessionStore(tmp_path / "chat_sessions.db")
    store.connect()
    session_workspaces = SessionWorkspaceManager(tmp_path / "workspaces")
    project_workspaces = ProjectWorkspaceManager(tmp_path / "projects")
    chat_service = CapturingChatService()

    # get_chat_session_store() resolves this module singleton at request time.
    monkeypatch.setattr(store_module, "_instance", store)
    monkeypatch.setattr(sessions, "get_session_workspace_manager", lambda: session_workspaces)
    monkeypatch.setattr(projects, "get_session_workspace_manager", lambda: session_workspaces)
    monkeypatch.setattr(projects, "get_project_workspace_manager", lambda: project_workspaces)
    monkeypatch.setattr(chat, "get_session_workspace_manager", lambda: session_workspaces)
    monkeypatch.setattr(chat_turn, "get_session_workspace_manager", lambda: session_workspaces)
    monkeypatch.setattr(workspace, "get_session_workspace_manager", lambda: session_workspaces)
    monkeypatch.setattr(
        project_context_module,
        "get_project_workspace_manager",
        lambda: project_workspaces,
    )
    monkeypatch.setattr(claude_runtime_module, "get_claude_runtime", lambda: chat_service)

    identity = {"user_id": "user-a"}
    app = FastAPI()
    app.include_router(projects.router, prefix="/api/v1/projects")
    app.include_router(sessions.router, prefix="/api/v1/sessions")
    app.include_router(chat.router, prefix="/api/v1/chat")
    app.include_router(workspace.router, prefix="/api/v1/workspace")
    app.dependency_overrides[get_current_user_id] = lambda: identity["user_id"]

    with FastAPITestClient(app) as client:
        yield ProjectApiHarness(
            client=client,
            identity=identity,
            store=store,
            session_workspaces=session_workspaces,
            project_workspaces=project_workspaces,
            chat_service=chat_service,
        )
    store.close()


def _create_project(harness: ProjectApiHarness, name: str = "Research") -> dict:
    response = harness.client.post(
        "/api/v1/projects/",
        json={
            "name": name,
            "description": "Quarterly research",
            "instructions": "Prefer primary sources.",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _create_session(
    harness: ProjectApiHarness,
    *,
    title: str,
    project_id: str | None = None,
) -> dict:
    payload: dict[str, str | None] = {"title": title}
    if project_id is not None:
        payload["project_id"] = project_id
    response = harness.client.post("/api/v1/sessions/", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def _assert_restricted_active_preview(response) -> None:
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    csp = response.headers["content-security-policy"]
    directives = {directive.strip() for directive in csp.split(";")}
    assert "sandbox allow-scripts" in directives
    assert "allow-same-origin" not in csp
    assert "script-src 'unsafe-inline' https:" in directives
    assert "connect-src 'none'" in directives
    assert "form-action 'none'" in directives
    assert "object-src 'none'" in directives
    assert "frame-src 'none'" in directives
    assert "base-uri 'none'" in directives


def test_project_upload_openapi_declares_binary_multipart_file(
    project_api: ProjectApiHarness,
):
    operation = project_api.client.get("/openapi.json").json()["paths"][
        "/api/v1/projects/{project_id}/files"
    ]["post"]
    request_body = operation["requestBody"]
    assert request_body["required"] is True
    schema = request_body["content"]["multipart/form-data"]["schema"]
    assert schema["required"] == ["file"]
    assert schema["properties"]["file"] == {
        "type": "string",
        "format": "binary",
    }


def test_project_crud_filters_and_cross_user_isolation(project_api: ProjectApiHarness):
    project = _create_project(project_api)
    project_id = project["id"]
    assert project["user_id"] == "user-a"
    assert project["session_count"] == 0
    # Empty Projects are metadata-only; the shared-files directory is created lazily.
    assert not (project_api.project_workspaces.root / project_id).exists()

    assigned = _create_session(project_api, title="Assigned", project_id=project_id)
    unassigned = _create_session(project_api, title="Unassigned")

    by_project = project_api.client.get("/api/v1/sessions/", params={"project_id": project_id})
    assert by_project.status_code == 200, by_project.text
    assert {item["id"] for item in by_project.json()} == {assigned["id"]}

    without_project = project_api.client.get("/api/v1/sessions/", params={"unassigned": "true"})
    assert without_project.status_code == 200, without_project.text
    assert {item["id"] for item in without_project.json()} == {unassigned["id"]}

    invalid_filter = project_api.client.get(
        "/api/v1/sessions/",
        params={"project_id": project_id, "unassigned": "true"},
    )
    assert invalid_filter.status_code == 400

    patched = project_api.client.patch(
        f"/api/v1/projects/{project_id}",
        json={"name": "Renamed", "archived": True},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["name"] == "Renamed"
    assert patched.json()["archived_at"] is not None
    assert project_api.client.get("/api/v1/projects/").json() == []
    archived = project_api.client.get("/api/v1/projects/", params={"include_archived": "true"})
    assert [item["id"] for item in archived.json()] == [project_id]
    assert (
        project_api.client.post(
            "/api/v1/sessions/",
            json={"title": "Archived", "project_id": project_id},
        ).status_code
        == 409
    )
    assert (
        project_api.client.post(
            f"/api/v1/projects/{project_id}/files",
            files={"file": ("blocked.md", b"blocked", "text/markdown")},
        ).status_code
        == 409
    )

    assert project_api.client.post("/api/v1/projects/", json={"name": "   "}).status_code == 400
    assert (
        project_api.client.patch(f"/api/v1/projects/{project_id}", json={"name": None}).status_code
        == 400
    )
    assert (
        project_api.client.patch(
            f"/api/v1/projects/{project_id}", json={"archived": None}
        ).status_code
        == 400
    )
    assert (
        project_api.client.post(
            "/api/v1/sessions/", json={"title": "Invalid", "project_id": ""}
        ).status_code
        == 400
    )

    project_api.login_as("user-b")
    assert project_api.client.get(f"/api/v1/projects/{project_id}").status_code == 404
    assert (
        project_api.client.patch(
            f"/api/v1/projects/{project_id}", json={"name": "stolen"}
        ).status_code
        == 404
    )
    assert project_api.client.delete(f"/api/v1/projects/{project_id}").status_code == 404
    assert (
        project_api.client.post(
            "/api/v1/sessions/",
            json={"title": "Foreign project", "project_id": project_id},
        ).status_code
        == 404
    )


def test_project_freeze_blocks_chat_and_new_or_moved_sessions(
    project_api: ProjectApiHarness,
):
    project = _create_project(project_api)
    assigned = _create_session(project_api, title="Assigned", project_id=project["id"])
    unassigned = _create_session(project_api, title="Unassigned")
    guard = get_chat_execution_guard()
    freeze = guard.try_acquire_project_exclusive(project["id"])
    assert freeze is not None

    try:
        create = project_api.client.post(
            "/api/v1/sessions/",
            json={"title": "Blocked", "project_id": project["id"]},
        )
        assert create.status_code == 409

        move = project_api.client.patch(
            f"/api/v1/sessions/{unassigned['id']}",
            json={"project_id": project["id"]},
        )
        assert move.status_code == 409

        chat_response = _send_context_chat(project_api, assigned["id"])
        assert chat_response.status_code == 409
    finally:
        guard.release_project(freeze)


def test_workspace_delete_respects_session_execution_guard(
    project_api: ProjectApiHarness,
):
    session = _create_session(project_api, title="Busy workspace")
    session_id = session["id"]
    output = project_api.session_workspaces.outputs_dir(session_id) / "result.csv"
    output.write_text("value\n42\n", encoding="utf-8")
    guard = get_chat_execution_guard()
    assert guard.try_acquire(session_id)

    try:
        blocked = project_api.client.delete(
            "/api/v1/workspace/file",
            params={"session_id": session_id, "path": "outputs/result.csv"},
        )
        assert blocked.status_code == 409, blocked.text
        assert output.is_file()
    finally:
        guard.release(session_id)

    deleted = project_api.client.delete(
        "/api/v1/workspace/file",
        params={"session_id": session_id, "path": "outputs/result.csv"},
    )
    assert deleted.status_code == 200, deleted.text
    assert not output.exists()


@pytest.mark.parametrize(
    "filename",
    [
        "report.html",
        "report.xht",
        "diagram.svg",
        "diagram.svgz",
        "transform.xsl",
        "transform.xslt",
    ],
)
def test_workspace_active_file_preview_is_inline_and_sandboxed(
    project_api: ProjectApiHarness,
    filename: str,
):
    session = _create_session(project_api, title=f"Preview {filename}")
    session_id = session["id"]
    output = project_api.session_workspaces.outputs_dir(session_id) / filename
    output.write_text(
        "<html><script>fetch('https://example.com')</script><p>preview</p></html>",
        encoding="utf-8",
    )
    params = {"session_id": session_id, "path": f"outputs/{filename}"}

    ordinary = project_api.client.get("/api/v1/workspace/file", params=params)
    assert ordinary.status_code == 200, ordinary.text
    assert ordinary.headers["content-disposition"].startswith("attachment")
    assert "content-security-policy" not in ordinary.headers

    previewed = project_api.client.get(
        "/api/v1/workspace/file", params={**params, "preview": "true"}
    )
    assert previewed.status_code == 200, previewed.text
    assert previewed.headers["content-disposition"].startswith("inline")
    _assert_restricted_active_preview(previewed)

    downloaded = project_api.client.get(
        "/api/v1/workspace/file",
        params={**params, "preview": "true", "download": "true"},
    )
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.headers["content-disposition"].startswith("attachment")
    assert "content-security-policy" not in downloaded.headers

    project_api.login_as("user-b")
    unauthorized = project_api.client.get(
        "/api/v1/workspace/file", params={**params, "preview": "true"}
    )
    assert unauthorized.status_code == 404


def test_workspace_display_filename_cannot_override_real_media_type(
    project_api: ProjectApiHarness,
):
    session = _create_session(project_api, title="MIME confusion")
    session_id = session["id"]
    output = project_api.session_workspaces.outputs_dir(session_id) / "report.txt"
    output.write_text("<script>document.title='executed'</script>", encoding="utf-8")

    response = project_api.client.get(
        "/api/v1/workspace/file",
        params={
            "session_id": session_id,
            "path": "outputs/report.txt",
            "filename": "report.html",
            "preview": "true",
        },
    )

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/plain")
    assert response.headers["content-disposition"].startswith("inline")
    assert "content-security-policy" not in response.headers


def test_workspace_markdown_preview_is_rendered_and_inert(
    project_api: ProjectApiHarness,
):
    session = _create_session(project_api, title="Markdown preview")
    session_id = session["id"]
    output = project_api.session_workspaces.outputs_dir(session_id) / "report.md"
    output.write_text(
        "# Report\n\n| Item | Value |\n| --- | ---: |\n| Revenue | 42 |\n\n"
        "<script>document.title='unsafe'</script>\n",
        encoding="utf-8",
    )
    params = {"session_id": session_id, "path": "outputs/report.md"}

    ordinary = project_api.client.get("/api/v1/workspace/file", params=params)
    assert ordinary.headers["content-type"].startswith("text/markdown")
    assert ordinary.text.startswith("# Report")

    previewed = project_api.client.get(
        "/api/v1/workspace/file", params={**params, "preview": "true"}
    )
    assert previewed.status_code == 200, previewed.text
    assert previewed.headers["content-type"].startswith("text/html")
    assert previewed.headers["content-disposition"] == "inline"
    assert "script-src 'none'" in previewed.headers["content-security-policy"]
    assert "<h1>Report</h1>" in previewed.text
    assert "<table>" in previewed.text
    assert "<script>document.title='unsafe'</script>" not in previewed.text
    assert "&lt;script&gt;" in previewed.text


def test_delete_project_unbinds_but_preserves_session_messages_and_workspace(
    project_api: ProjectApiHarness,
):
    project = _create_project(project_api)
    session = _create_session(project_api, title="Keep me", project_id=project["id"])
    session_id = session["id"]
    sentinel = project_api.session_workspaces.outputs_dir(session_id) / "keep.txt"
    sentinel.write_text("session artifact", encoding="utf-8")

    message = project_api.client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json={"id": "same-client-id", "role": "user", "content": "hello"},
    )
    assert message.status_code == 200, message.text
    assert project_api.store.set_claude_session_id("user-a", session_id, "claude-1")

    response = project_api.client.delete(f"/api/v1/projects/{project['id']}")
    assert response.status_code == 200, response.text
    assert response.json() == {
        "deleted": True,
        "sessions_preserved": True,
        "cleanup_pending": False,
    }

    detail = project_api.client.get(f"/api/v1/sessions/{session_id}")
    assert detail.status_code == 200, detail.text
    retained = detail.json()
    assert retained["project_id"] is None
    assert retained["applied_context_revision"] is None
    assert retained["claude_session_id"] is None
    assert [item["content"] for item in retained["messages"]] == ["hello"]
    assert sentinel.read_text(encoding="utf-8") == "session artifact"
    assert project_api.chat_service.reset_sessions == [session_id]


def _send_context_chat(
    project_api: ProjectApiHarness,
    session_id: str,
    *,
    assistant_message_id: str = "assistant-context",
    model: str = "glm",
    runtime_mode: str | None = None,
    messages: list[dict[str, str]] | None = None,
):
    request_messages = messages or [
        {"id": "user-context", "role": "user", "content": "Use the facts"}
    ]
    return project_api.client.post(
        "/api/v1/chat/chat",
        json={
            "messages": request_messages,
            "session_id": session_id,
            "assistant_message_id": assistant_message_id,
            "model": model,
            **({"runtime_mode": runtime_mode} if runtime_mode else {}),
        },
    )


def test_chat_completions_creates_external_session_and_reuses_it(project_api: ProjectApiHarness):
    payload = {
        "session_id": "external-order-123",
        "model": "glm",
        "runtime_mode": "qa",
        "messages": [{"role": "user", "content": "first"}],
    }
    first = project_api.client.post("/api/v1/chat/completions", json=payload)
    assert first.status_code == 200, first.text
    assert first.headers["x-session-id"] == payload["session_id"]
    assert "data: [DONE]" in first.text
    session = project_api.store.get_session("user-a", payload["session_id"])
    project_api.store.update_session("user-a", session["id"], title="Retained title")

    second = project_api.client.post(
        "/api/v1/chat/completions",
        json={"session_id": session["id"], "messages": [{"role": "user", "content": "second"}]},
    )
    assert second.status_code == 200, second.text
    retained = project_api.store.get_session("user-a", session["id"])
    assert retained["created_at"] == session["created_at"]
    assert retained["title"] == "Retained title"
    assert retained["runtime_mode"] == "qa"
    assert retained["model"] == "glm"
    assert len(project_api.store.list_sessions("user-a")) == 1
    messages = project_api.store.list_messages(session["id"], user_id="user-a")
    assert [message["content"] for message in messages] == [
        "first",
        "context received",
        "second",
        "context received",
    ]
    assert len({message["id"] for message in messages}) == 4


def test_chat_completions_generates_session_id(project_api: ProjectApiHarness):
    response = project_api.client.post(
        "/api/v1/chat/completions", json={"messages": [{"role": "user", "content": "hello"}]}
    )
    assert response.status_code == 200, response.text
    session_id = response.headers["x-session-id"]
    session = project_api.store.get_session("user-a", session_id)
    assert session["runtime_mode"] == settings.CLAUDE_DEFAULT_RUNTIME_MODE
    assert project_api.session_workspaces.session_root(session_id, create=False).is_dir()


def test_chat_completions_rejects_foreign_and_busy_sessions(project_api: ProjectApiHarness):
    session = project_api.store.create_session("user-b", session_id="foreign-session")
    payload = {"session_id": session["id"], "messages": [{"role": "user", "content": "hello"}]}
    response = project_api.client.post("/api/v1/chat/completions", json=payload)
    assert response.status_code == 404
    assert project_api.store.list_sessions("user-a") == []
    assert project_api.store.list_messages(session["id"], user_id="user-b") == []

    project_api.login_as("user-b")
    guard = get_chat_execution_guard()
    assert guard.try_acquire(session["id"])
    try:
        response = project_api.client.post("/api/v1/chat/completions", json=payload)
        assert response.status_code == 409
        assert project_api.store.list_messages(session["id"], user_id="user-b") == []
    finally:
        guard.release(session["id"])


@pytest.mark.parametrize(
    "payload",
    [
        {"session_id": "../escape", "messages": [{"role": "user", "content": "hello"}]},
        {"session_id": "empty-input", "messages": []},
    ],
)
def test_chat_completions_rejects_bad_input_without_creating_sessions(
    project_api: ProjectApiHarness, payload: dict
):
    response = project_api.client.post("/api/v1/chat/completions", json=payload)
    assert response.status_code == 400
    assert project_api.store.list_sessions("user-a") == []


def _chat_control_payload(
    session_id: str,
    *,
    mode: str = "queue",
    message_id: str = "queued-user",
) -> dict:
    return {
        "mode": mode,
        "session_id": session_id,
        "message": {"id": message_id, "role": "user", "content": "follow up"},
        "assistant_message_id": f"assistant-{message_id}",
        "model": "glm",
    }


def test_chat_control_queues_for_owned_active_session_and_reports_status(
    project_api: ProjectApiHarness,
):
    session = _create_session(project_api, title="Queue control")
    guard = get_chat_execution_guard()
    assert guard.try_acquire(session["id"])

    try:
        response = project_api.client.post(
            "/api/v1/chat/control",
            json=_chat_control_payload(session["id"]),
        )
        assert response.status_code == 200, response.text
        assert response.json() == {
            "ok": True,
            "mode": "queue",
            "status": "queued",
            "position": 1,
        }

        status = project_api.client.get(f"/api/v1/chat/queue/{session['id']}")
        assert status.status_code == 200, status.text
        assert status.json() == {
            "active": True,
            "active_assistant_message_id": None,
            "active_reconnectable": False,
            "steer_available": False,
            "count": 1,
            "items": [
                {
                    "message_id": "queued-user",
                    "content": "follow up",
                    "mode": "queue",
                    "position": 1,
                }
            ],
        }
    finally:
        from app.services.chat.execution_queue import get_chat_execution_queue

        get_chat_execution_queue().remove("user-a", session["id"], "queued-user")
        guard.release(session["id"])


def test_stop_is_owned_idempotent_and_cannot_target_a_replacement(project_api):
    from app.gateway.router_user import router as gateway
    from app.schemas.chat import ChatRequest

    sid = _create_session(project_api, title="Stop")["id"]
    url = "/api/v1/chat/stop"
    assert any(route.path == "/chat/stop" and "POST" in route.methods for route in gateway.routes)

    def stop(assistant):
        return project_api.client.post(
            url, json={"session_id": sid, "assistant_message_id": assistant}
        )

    def prepare(assistant):
        return chat_turn.prepare_chat_turn(
            "user-a",
            ChatRequest(
                session_id=sid,
                assistant_message_id=assistant,
                messages=[{"role": "user", "content": "hi"}],
            ),
        )

    turn = prepare("assistant-one")
    try:
        project_api.login_as("user-b")
        assert stop("assistant-one").status_code == 404
        project_api.login_as("user-a")
        assert (
            project_api.client.get(f"/api/v1/chat/queue/{sid}").json()[
                "active_assistant_message_id"
            ]
            == "assistant-one"
        )
        assert stop("assistant-two").json() == {"status": "not_running"}
        assert stop("assistant-one").json() == {"status": "stopping"}
        assert stop("assistant-one").json() == {"status": "stopping"}
        import asyncio

        async def drain():
            return [e async for e in turn.events()]

        assert {"type": "turn_stopped"} in asyncio.run(drain())
        saved = project_api.store.list_messages(sid, user_id="user-a")[-1]
        assert saved["content"] == "" and saved["extra"]["stopped"]
    finally:
        turn.close()
    replacement = prepare("assistant-two")
    try:
        assert stop("assistant-one").json() == {"status": "not_running"}
    finally:
        replacement.close()


def test_turn_ids_cannot_be_reused_across_duplicate_interactive_or_queue_admissions(project_api):
    sid = _create_session(project_api, title="Turn IDs")["id"]
    chat = {
        "session_id": sid,
        "messages": [{"role": "user", "content": "hi"}],
        "assistant_message_id": "first",
    }
    post = project_api.client.post
    assert post("/api/v1/chat/chat", json=chat).status_code == 200
    assert post("/api/v1/chat/chat", json=chat).status_code == 409
    control = _chat_control_payload(sid) | {"assistant_message_id": "first"}
    assert post("/api/v1/chat/control", json=control).status_code == 409
    assert (
        post("/api/v1/chat/chat", json=chat | {"assistant_message_id": "../bad"}).status_code == 400
    )

    from app.services.chat.execution_queue import get_chat_execution_queue

    guard = get_chat_execution_guard()
    assert guard.try_acquire(sid)
    try:
        queued = control | {"assistant_message_id": "second"}
        assert post("/api/v1/chat/control", json=queued).status_code == 200
        assert post("/api/v1/chat/control", json=queued).status_code == 409
        guard.release(sid)
        assert (
            post("/api/v1/chat/chat", json=chat | {"assistant_message_id": "second"}).status_code
            == 409
        )
    finally:
        get_chat_execution_queue().remove("user-a", sid, "queued-user")
        guard.release(sid)


def test_chat_control_rejects_foreign_session(project_api: ProjectApiHarness):
    session = _create_session(project_api, title="Private queue")
    project_api.login_as("user-b")
    response = project_api.client.post(
        "/api/v1/chat/control",
        json=_chat_control_payload(session["id"]),
    )
    assert response.status_code == 404


def test_chat_control_steer_injects_without_interrupting_and_persists_instruction(
    project_api: ProjectApiHarness,
):
    session = _create_session(project_api, title="Steer control")
    session_id = session["id"]
    guard = get_chat_execution_guard()
    assert guard.try_acquire(session_id)
    project_api.chat_service.steerable_sessions.add(("user-a", session_id))

    try:
        response = project_api.client.post(
            "/api/v1/chat/control",
            json=_chat_control_payload(session_id, mode="steer", message_id="steer-user"),
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "applied"
        assert project_api.chat_service.steered_messages == [("user-a", session_id, "follow up")]
        assert project_api.chat_service.interrupted_sessions == []

        status = project_api.client.get(f"/api/v1/chat/queue/{session_id}").json()
        assert status["items"] == []
        messages = project_api.store.list_messages(session_id, user_id="user-a")
        assert messages[-1]["content"] == "follow up"
        assert messages[-1]["extra"] == {
            "deliveryMode": "steer",
            "deliveryStatus": "applied",
        }
    finally:
        from app.services.chat.execution_queue import get_chat_execution_queue

        get_chat_execution_queue().remove("user-a", session_id, "steer-user")
        guard.release(session_id)


def test_chat_queue_message_can_be_deleted(project_api: ProjectApiHarness):
    session = _create_session(project_api, title="Delete queue item")
    guard = get_chat_execution_guard()
    assert guard.try_acquire(session["id"])
    try:
        queued = project_api.client.post(
            "/api/v1/chat/control",
            json=_chat_control_payload(session["id"]),
        )
        assert queued.status_code == 200, queued.text
        deleted = project_api.client.delete(f"/api/v1/chat/queue/{session['id']}/queued-user")
        assert deleted.status_code == 200, deleted.text
        status = project_api.client.get(f"/api/v1/chat/queue/{session['id']}").json()
        assert status["count"] == 0
    finally:
        guard.release(session["id"])


def test_project_context_snapshot_includes_owned_shared_files(
    project_api: ProjectApiHarness,
):
    project = _create_project(project_api, name="Context project")
    project_id = project["id"]
    upload = project_api.client.post(
        f"/api/v1/projects/{project_id}/files",
        files={"file": ("facts.md", b"verified facts", "text/markdown")},
    )
    assert upload.status_code == 200, upload.text
    session = _create_session(project_api, title="Context session", project_id=project_id)

    captured = project_context_module.load_project_context("user-a", session["id"])
    assert captured is not None
    assert captured.id == project_id
    assert captured.name == "Context project"
    assert captured.description == "Quarterly research"
    assert captured.instructions == "Prefer primary sources."
    assert [(name, path.read_bytes()) for name, path in captured.files] == [
        ("facts.md", b"verified facts")
    ]


def test_chat_derives_context_from_session_and_persists_stream_result(
    project_api: ProjectApiHarness,
):
    project = _create_project(project_api, name="Context project")
    session = _create_session(project_api, title="Context session", project_id=project["id"])

    response = _send_context_chat(project_api, session["id"])
    assert response.status_code == 200, response.text
    assert "context received" in response.text

    captured = project_api.chat_service.project_context
    assert captured is not None
    assert captured.id == project["id"]
    assert captured.name == "Context project"
    assert captured.instructions == "Prefer primary sources."

    detail = project_api.client.get(f"/api/v1/sessions/{session['id']}")
    assert detail.status_code == 200, detail.text
    persisted = detail.json()
    assert [(message["role"], message["content"]) for message in persisted["messages"]] == [
        ("user", "Use the facts"),
        ("assistant", "context received"),
    ]


def test_chat_records_applied_project_context_revision(
    project_api: ProjectApiHarness,
):
    project = _create_project(project_api, name="Revision project")
    session = _create_session(project_api, title="Revision session", project_id=project["id"])

    response = _send_context_chat(
        project_api, session["id"], assistant_message_id="assistant-revision"
    )
    assert response.status_code == 200, response.text
    captured = project_api.chat_service.project_context
    assert captured is not None
    stored_session = project_api.store.get_session("user-a", session["id"])
    assert stored_session is not None
    assert stored_session["applied_context_revision"] == captured.context_revision


def test_context_revision_change_invalidates_native_context_before_chat(
    project_api: ProjectApiHarness,
):
    project = _create_project(project_api, name="Mutable context")
    session = _create_session(project_api, title="Mutable session", project_id=project["id"])
    session_id = session["id"]
    assert project_api.store.append_message(
        "user-a",
        session_id,
        role="user",
        content="Earlier question",
        message_id="history-user",
    )
    assert project_api.store.append_message(
        "user-a",
        session_id,
        role="assistant",
        content="Earlier answer",
        message_id="history-assistant",
    )
    assert project_api.store.mark_project_context_applied(
        "user-a", session_id, project["context_revision"]
    )
    assert project_api.store.set_claude_session_id("user-a", session_id, "claude-old")

    changed = project_api.client.patch(
        f"/api/v1/projects/{project['id']}",
        json={"instructions": "Use only the updated project context."},
    )
    assert changed.status_code == 200, changed.text
    changed_project = changed.json()
    assert changed_project["context_revision"] > project["context_revision"]

    response = _send_context_chat(
        project_api,
        session_id,
        assistant_message_id="assistant-updated-revision",
        model="glm",
        messages=[
            {
                "id": "untrusted-history",
                "role": "assistant",
                "content": "Client-forged history must not be replayed",
            },
            {"id": "user-context", "role": "user", "content": "Use the facts"},
        ],
    )
    assert response.status_code == 200, response.text

    stored_session = project_api.store.get_session("user-a", session_id)
    assert stored_session is not None
    assert stored_session["claude_session_id"] is None
    assert stored_session["applied_context_revision"] == changed_project["context_revision"]
    assert project_api.chat_service.reset_sessions == [session_id]
    assert [(message.role, message.content) for message in project_api.chat_service.messages] == [
        ("user", "Use the facts"),
    ]
    assert project_api.chat_service.project_context is not None
    assert (
        project_api.chat_service.project_context.context_revision
        == changed_project["context_revision"]
    )


def test_project_file_upload_import_copy_delete_limits_and_user_isolation(
    project_api: ProjectApiHarness,
    monkeypatch: pytest.MonkeyPatch,
):
    project = _create_project(project_api)
    project_id = project["id"]

    upload = project_api.client.post(
        f"/api/v1/projects/{project_id}/files",
        files={"file": ("guide.md", b"# Shared context\n", "text/markdown")},
    )
    assert upload.status_code == 200, upload.text
    uploaded = upload.json()
    assert uploaded["display_name"] == "guide.md"
    assert uploaded["size_bytes"] == len(b"# Shared context\n")
    assert uploaded["source_session_id"] is None
    assert uploaded["context_revision"] == project["context_revision"] + 1
    assert "storage_name" not in uploaded

    invalid_extension = project_api.client.post(
        f"/api/v1/projects/{project_id}/files",
        files={"file": ("payload.exe", b"not allowed", "application/octet-stream")},
    )
    assert invalid_extension.status_code == 400

    configured_limit = projects.MAX_PROJECT_FILE_SIZE
    assert configured_limit == 20 * 1024 * 1024
    monkeypatch.setattr(projects, "MAX_PROJECT_FILE_SIZE", 8)
    too_large = project_api.client.post(
        f"/api/v1/projects/{project_id}/files",
        files={"file": ("large.md", b"123456789", "text/markdown")},
    )
    assert too_large.status_code == 413
    monkeypatch.setattr(projects, "MAX_PROJECT_FILE_SIZE", configured_limit)

    fetched = project_api.client.get(f"/api/v1/projects/{project_id}/files/{uploaded['id']}")
    assert fetched.status_code == 200, fetched.text
    assert fetched.content == b"# Shared context\n"
    assert fetched.headers["content-type"].startswith("text/markdown")
    assert fetched.headers["x-content-type-options"] == "nosniff"

    previewed_markdown = project_api.client.get(
        f"/api/v1/projects/{project_id}/files/{uploaded['id']}",
        params={"preview": "true"},
    )
    assert previewed_markdown.status_code == 200, previewed_markdown.text
    assert previewed_markdown.headers["content-type"].startswith("text/html")
    assert "<h1>Shared context</h1>" in previewed_markdown.text
    assert "script-src 'none'" in previewed_markdown.headers["content-security-policy"]

    session = _create_session(project_api, title="Source session", project_id=project_id)
    source = project_api.session_workspaces.outputs_dir(session["id"]) / "source.csv"
    source.write_bytes(b"period,revenue\nQ1,42\n")
    imported_response = project_api.client.post(
        f"/api/v1/projects/{project_id}/files/import",
        json={
            "session_id": session["id"],
            # Agents commonly report an absolute path; it is accepted only when
            # it resolves inside this exact session's outputs directory.
            "path": str(source),
            "display_name": "source.csv",
        },
    )
    assert imported_response.status_code == 200, imported_response.text
    imported = imported_response.json()
    assert imported["source_session_id"] == session["id"]
    assert imported["context_revision"] == uploaded["context_revision"] + 1

    # Import is a copy: removing the source must not invalidate Project context.
    source.unlink()
    copied = project_api.client.get(f"/api/v1/projects/{project_id}/files/{imported['id']}")
    assert copied.status_code == 200, copied.text
    assert copied.content == b"period,revenue\nQ1,42\n"

    traversal = project_api.client.post(
        f"/api/v1/projects/{project_id}/files/import",
        json={"session_id": session["id"], "path": "../../outside.csv"},
    )
    assert traversal.status_code == 403

    uploaded_source = project_api.session_workspaces.uploads_dir(session["id"]) / "input.csv"
    uploaded_source.write_text("not a generated result", encoding="utf-8")
    from_uploads = project_api.client.post(
        f"/api/v1/projects/{project_id}/files/import",
        json={"session_id": session["id"], "path": "uploads/input.csv"},
    )
    assert from_uploads.status_code == 403

    output_link = project_api.session_workspaces.outputs_dir(session["id"]) / "link.csv"
    output_link.symlink_to(uploaded_source)
    symlink_escape = project_api.client.post(
        f"/api/v1/projects/{project_id}/files/import",
        json={"session_id": session["id"], "path": "outputs/link.csv"},
    )
    assert symlink_escape.status_code == 403

    other_project = _create_project(project_api, name="Other")
    other_session = _create_session(
        project_api, title="Other source", project_id=other_project["id"]
    )
    other_output = project_api.session_workspaces.outputs_dir(other_session["id"]) / "other.csv"
    other_output.write_text("other", encoding="utf-8")
    cross_project = project_api.client.post(
        f"/api/v1/projects/{project_id}/files/import",
        json={"session_id": other_session["id"], "path": "outputs/other.csv"},
    )
    assert cross_project.status_code == 409
    assert "不属于目标项目" in cross_project.json()["detail"]

    project_api.login_as("user-b")
    assert (
        project_api.client.get(
            f"/api/v1/projects/{project_id}/files/{uploaded['id']}",
            params={"preview": "true"},
        ).status_code
        == 404
    )

    project_api.login_as("user-a")
    private_record = project_api.store.get_project_file(
        "user-a", project_id, uploaded["id"], include_storage=True
    )
    assert private_record is not None
    stored_path = project_api.project_workspaces.file_path(
        project_id, private_record["storage_name"]
    )
    assert stored_path.is_file()
    deleted = project_api.client.delete(f"/api/v1/projects/{project_id}/files/{uploaded['id']}")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {"deleted": True, "cleanup_pending": False}
    assert not stored_path.exists()
    assert (
        project_api.client.get(f"/api/v1/projects/{project_id}/files/{uploaded['id']}").status_code
        == 404
    )


@pytest.mark.parametrize(
    ("filename", "media_type"),
    [
        ("notes.txt", "text/plain"),
        ("service.log", "text/plain"),
        ("brief.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        ("dataset.jsonl", "application/x-ndjson"),
        ("analysis.py", "text/x-python"),
        ("bundle.zip", "application/zip"),
    ],
)
def test_rich_file_formats_are_supported_by_chat_and_project_uploads(
    project_api: ProjectApiHarness,
    filename: str,
    media_type: str,
):
    session = _create_session(project_api, title=f"Upload {filename}")
    chat_upload = project_api.client.post(
        "/api/v1/chat/upload",
        data={"session_id": session["id"]},
        files={"file": (filename, b"sample content", "application/octet-stream")},
    )
    assert chat_upload.status_code == 200, chat_upload.text
    assert Path(chat_upload.json()["path"]).read_bytes() == b"sample content"

    project = _create_project(project_api, name=f"Project {filename}")
    project_upload = project_api.client.post(
        f"/api/v1/projects/{project['id']}/files",
        files={"file": (filename, b"sample content", "application/octet-stream")},
    )
    assert project_upload.status_code == 200, project_upload.text
    assert project_upload.json()["media_type"].startswith(media_type)


def test_chat_upload_rejects_executables_with_full_supported_format_hint(
    project_api: ProjectApiHarness,
):
    session = _create_session(project_api, title="Reject executable")
    response = project_api.client.post(
        "/api/v1/chat/upload",
        data={"session_id": session["id"]},
        files={"file": ("payload.exe", b"MZ", "application/octet-stream")},
    )
    assert response.status_code == 400
    assert ".txt" in response.json()["detail"]
    assert ".log" in response.json()["detail"]
    assert ".docx" in response.json()["detail"]


def test_project_file_import_rejects_symlinked_workspace_roots(
    project_api: ProjectApiHarness,
):
    project = _create_project(project_api, name="Symlink roots")
    source_session = _create_session(project_api, title="Source", project_id=project["id"])
    sibling_session = _create_session(project_api, title="Sibling", project_id=project["id"])
    source_root = project_api.session_workspaces.root / source_session["id"]
    source_uploads = source_root / "uploads"
    source_outputs = source_root / "outputs"
    uploaded = source_uploads / "input.csv"
    uploaded.write_text("not generated", encoding="utf-8")

    source_outputs.rmdir()
    source_outputs.symlink_to(source_uploads, target_is_directory=True)
    linked_outputs = project_api.client.post(
        f"/api/v1/projects/{project['id']}/files/import",
        json={"session_id": source_session["id"], "path": "outputs/input.csv"},
    )
    assert linked_outputs.status_code == 403, linked_outputs.text

    source_outputs.unlink()
    source_outputs.mkdir()
    sibling_output = (
        project_api.session_workspaces.outputs_dir(sibling_session["id"]) / "sibling.csv"
    )
    sibling_output.write_text("other session", encoding="utf-8")
    shutil.rmtree(source_root)
    source_root.symlink_to(sibling_output.parent.parent, target_is_directory=True)
    linked_session = project_api.client.post(
        f"/api/v1/projects/{project['id']}/files/import",
        json={"session_id": source_session["id"], "path": "outputs/sibling.csv"},
    )
    assert linked_session.status_code == 403, linked_session.text


@pytest.mark.parametrize(
    ("filename", "media_type", "force_attachment"),
    [
        ("report.html", "text/html", True),
        ("diagram.svg", "image/svg+xml", True),
        ("report.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", True),
        ("notes.txt", "text/plain", False),
        ("data.json", "application/json", False),
        ("chart.png", "image/png", False),
        (
            "deck.pptx",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            True,
        ),
    ],
)
def test_generated_result_formats_and_active_content_download_policy(
    project_api: ProjectApiHarness,
    filename: str,
    media_type: str,
    force_attachment: bool,
):
    project = _create_project(project_api, name=f"Formats {filename}")
    uploaded = project_api.client.post(
        f"/api/v1/projects/{project['id']}/files",
        files={"file": (filename, b"generated", "application/octet-stream")},
    )
    assert uploaded.status_code == 200, uploaded.text
    fetched = project_api.client.get(
        f"/api/v1/projects/{project['id']}/files/{uploaded.json()['id']}"
    )
    assert fetched.status_code == 200, fetched.text
    assert fetched.headers["content-type"].startswith(media_type)
    disposition = fetched.headers["content-disposition"]
    assert disposition.startswith("attachment" if force_attachment else "inline")
    assert fetched.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("filename", ["report.html", "diagram.svg"])
def test_project_active_file_preview_is_inline_and_sandboxed(
    project_api: ProjectApiHarness,
    filename: str,
):
    project = _create_project(project_api, name=f"Preview {filename}")
    uploaded = project_api.client.post(
        f"/api/v1/projects/{project['id']}/files",
        files={
            "file": (
                filename,
                b"<script>top.location='//example.com'</script>",
                "text/plain",
            )
        },
    )
    assert uploaded.status_code == 200, uploaded.text
    url = f"/api/v1/projects/{project['id']}/files/{uploaded.json()['id']}"

    ordinary = project_api.client.get(url)
    assert ordinary.status_code == 200, ordinary.text
    assert ordinary.headers["content-disposition"].startswith("attachment")
    assert "content-security-policy" not in ordinary.headers

    previewed = project_api.client.get(url, params={"preview": "true"})
    assert previewed.status_code == 200, previewed.text
    assert previewed.headers["content-disposition"].startswith("inline")
    _assert_restricted_active_preview(previewed)

    downloaded = project_api.client.get(url, params={"preview": "true", "download": "true"})
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.headers["content-disposition"].startswith("attachment")
    assert "content-security-policy" not in downloaded.headers

    project_api.login_as("user-b")
    unauthorized = project_api.client.get(url, params={"preview": "true"})
    assert unauthorized.status_code == 404


def test_promoted_output_is_in_next_project_context_and_resets_provider_memory(
    project_api: ProjectApiHarness,
):
    project = _create_project(project_api, name="Promotion context")
    session = _create_session(
        project_api,
        title="Generate and promote",
        project_id=project["id"],
    )
    session_id = session["id"]
    assert project_api.store.mark_project_context_applied(
        "user-a", session_id, project["context_revision"]
    )
    assert project_api.store.set_claude_session_id("user-a", session_id, "claude-old")

    result = project_api.session_workspaces.outputs_dir(session_id) / "result.json"
    result.write_text('{"answer": 42}', encoding="utf-8")
    promoted_response = project_api.client.post(
        f"/api/v1/projects/{project['id']}/files/import",
        json={"session_id": session_id, "path": "outputs/result.json"},
    )
    assert promoted_response.status_code == 200, promoted_response.text
    promoted = promoted_response.json()
    assert promoted["context_revision"] == project["context_revision"] + 1

    before_chat = project_api.store.get_session("user-a", session_id)
    assert before_chat is not None
    assert before_chat["applied_context_revision"] == project["context_revision"]

    chat_response = _send_context_chat(
        project_api,
        session_id,
        assistant_message_id="assistant-after-promotion",
        model="glm",
    )
    assert chat_response.status_code == 200, chat_response.text
    captured = project_api.chat_service.project_context
    assert captured is not None
    assert captured.context_revision == promoted["context_revision"]
    assert [(name, path.read_text(encoding="utf-8")) for name, path in captured.files] == [
        ("result.json", '{"answer": 42}')
    ]
    assert project_api.chat_service.reset_sessions == [session_id]
    after_chat = project_api.store.get_session("user-a", session_id)
    assert after_chat is not None
    assert after_chat["applied_context_revision"] == promoted["context_revision"]
    assert after_chat["claude_session_id"] is None


def test_cumulative_project_quota_returns_413_without_orphaning_file(
    project_api: ProjectApiHarness,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "EIDO_PROJECT_MAX_BYTES", 4)
    project = _create_project(project_api)
    project_id = project["id"]

    accepted = project_api.client.post(
        f"/api/v1/projects/{project_id}/files",
        files={"file": ("accepted.md", b"1234", "text/markdown")},
    )
    assert accepted.status_code == 200, accepted.text
    rejected = project_api.client.post(
        f"/api/v1/projects/{project_id}/files",
        files={"file": ("rejected.md", b"5", "text/markdown")},
    )
    assert rejected.status_code == 413, rejected.text
    assert rejected.json()["detail"] == "项目共享资料总容量已达上限"

    records = project_api.store.list_project_files("user-a", project_id, include_storage=True)
    assert [record["id"] for record in records] == [accepted.json()["id"]]
    assert {
        path.name for path in project_api.project_workspaces.files_dir(project_id).iterdir()
    } == {records[0]["storage_name"]}
    assert project_api.store.list_storage_cleanup_jobs() == []


@pytest.mark.parametrize(
    ("headers", "content"),
    [
        ({}, b"not multipart"),
        (
            {"Content-Type": "multipart/form-data; boundary=invalid"},
            b"not multipart",
        ),
    ],
    ids=["missing-content-type", "malformed-body"],
)
def test_malformed_upload_returns_400_and_releases_guards(
    project_api: ProjectApiHarness,
    headers: dict[str, str],
    content: bytes,
):
    project = _create_project(project_api)
    response = project_api.client.post(
        f"/api/v1/projects/{project['id']}/files",
        headers=headers,
        content=content,
    )
    assert response.status_code == 400, response.text

    guard = get_chat_execution_guard()
    assert guard.try_acquire_user_upload("user-a")
    guard.release_user_upload("user-a")
    exclusive = guard.try_acquire_project_exclusive(project["id"])
    assert exclusive is not None
    guard.release_project(exclusive)


@pytest.mark.parametrize(
    ("range_header", "expected_status"),
    [("items=0-1", 400), ("bytes=999-1000", 416)],
    ids=["malformed", "unsatisfiable"],
)
def test_invalid_file_range_releases_project_lease(
    project_api: ProjectApiHarness,
    range_header: str,
    expected_status: int,
):
    project = _create_project(project_api)
    upload = project_api.client.post(
        f"/api/v1/projects/{project['id']}/files",
        files={"file": ("range.md", b"content", "text/markdown")},
    )
    assert upload.status_code == 200, upload.text

    response = project_api.client.get(
        f"/api/v1/projects/{project['id']}/files/{upload.json()['id']}",
        headers={"Range": range_header},
    )
    assert response.status_code == expected_status, response.text

    guard = get_chat_execution_guard()
    exclusive = guard.try_acquire_project_exclusive(project["id"])
    assert exclusive is not None
    guard.release_project(exclusive)


def test_file_delete_reports_pending_cleanup_and_retry_removes_the_file(
    project_api: ProjectApiHarness,
    monkeypatch: pytest.MonkeyPatch,
):
    project = _create_project(project_api)
    project_id = project["id"]
    upload = project_api.client.post(
        f"/api/v1/projects/{project_id}/files",
        files={"file": ("cleanup.md", b"cleanup", "text/markdown")},
    )
    assert upload.status_code == 200, upload.text
    record = project_api.store.get_project_file(
        "user-a", project_id, upload.json()["id"], include_storage=True
    )
    assert record is not None
    destination = project_api.project_workspaces.file_path(project_id, record["storage_name"])
    real_remove_file = project_api.project_workspaces.remove_file

    def fail_remove_file(_project_id: str, _storage_name: str) -> bool:
        raise OSError("injected file delete failure")

    monkeypatch.setattr(project_api.project_workspaces, "remove_file", fail_remove_file)
    deleted = project_api.client.delete(f"/api/v1/projects/{project_id}/files/{record['id']}")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {"deleted": True, "cleanup_pending": True}
    assert project_api.store.get_project_file("user-a", project_id, record["id"]) is None
    assert destination.is_file()
    jobs = project_api.store.list_storage_cleanup_jobs()
    assert [(job["resource_type"], job["storage_name"]) for job in jobs] == [
        ("file", record["storage_name"])
    ]

    monkeypatch.setattr(project_api.project_workspaces, "remove_file", real_remove_file)
    monkeypatch.setattr(project_workspace_module, "_instance", project_api.project_workspaces)
    assert retry_pending_storage_cleanup(project_api.store) == {
        "completed": 1,
        "failed": 0,
        "missing": 0,
    }
    assert not destination.exists()
    assert project_api.store.list_storage_cleanup_jobs() == []


def test_project_delete_reports_pending_cleanup_and_retry_removes_the_directory(
    project_api: ProjectApiHarness,
    monkeypatch: pytest.MonkeyPatch,
):
    project = _create_project(project_api)
    project_id = project["id"]
    upload = project_api.client.post(
        f"/api/v1/projects/{project_id}/files",
        files={"file": ("cleanup.md", b"cleanup", "text/markdown")},
    )
    assert upload.status_code == 200, upload.text
    project_root = project_api.project_workspaces.project_root(project_id, create=False)
    assert project_root.is_dir()
    real_remove_project = project_api.project_workspaces.remove_project

    def fail_remove_project(_project_id: str) -> bool:
        raise OSError("injected project delete failure")

    monkeypatch.setattr(project_api.project_workspaces, "remove_project", fail_remove_project)
    deleted = project_api.client.delete(f"/api/v1/projects/{project_id}")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {
        "deleted": True,
        "sessions_preserved": True,
        "cleanup_pending": True,
    }
    assert project_api.store.get_project("user-a", project_id) is None
    assert project_root.is_dir()
    jobs = project_api.store.list_storage_cleanup_jobs()
    assert [(job["resource_type"], job["project_id"]) for job in jobs] == [("project", project_id)]

    monkeypatch.setattr(project_api.project_workspaces, "remove_project", real_remove_project)
    monkeypatch.setattr(project_workspace_module, "_instance", project_api.project_workspaces)
    assert retry_pending_storage_cleanup(project_api.store) == {
        "completed": 1,
        "failed": 0,
        "missing": 0,
    }
    assert not project_root.exists()
    assert project_api.store.list_storage_cleanup_jobs() == []


def test_model_catalog_and_rejection_do_not_start_a_run(project_api, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "ANTHROPIC_MODEL", "")
    monkeypatch.setattr(
        settings,
        "CLAUDE_MODEL_CATALOG_JSON",
        '{"default":"custom","models":['
        '{"id":"custom","label":"Custom","model":"custom-model"},'
        '{"id":"sonnet","label":"Claude Sonnet","model":"sonnet"}]}',
    )
    response = project_api.client.get("/api/v1/chat/models")
    assert response.status_code == 200
    assert response.json() == {
        "default": "custom",
        "models": [
            {"id": "custom", "label": "Custom", "model": "custom-model", "description": ""},
            {"id": "sonnet", "label": "Claude Sonnet", "model": "sonnet", "description": ""},
        ],
    }
    session = _create_session(project_api, title="Model test")
    response = _send_context_chat(project_api, session["id"], model="unconfigured")
    assert response.status_code == 400
    assert not project_api.store.list_messages(session["id"], user_id="user-a")


def test_session_model_switch_is_persisted_and_resets_native_session(project_api):
    session = _create_session(project_api, title="Model switch")
    assert project_api.store.set_claude_session_id("user-a", session["id"], "native-old")

    response = project_api.client.patch(
        f"/api/v1/sessions/{session['id']}", json={"model": "deepseek"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["model"] == "deepseek"
    assert response.json()["claude_session_id"] is None
    assert project_api.chat_service.reset_sessions == [session["id"]]

    chat = _send_context_chat(
        project_api,
        session["id"],
        assistant_message_id="assistant-deepseek",
        model="deepseek",
    )
    assert chat.status_code == 200, chat.text
    assert project_api.chat_service.model == "deepseek"


def test_session_runtime_mode_defaults_to_agent(project_api):
    generic = _create_session(project_api, title="Quick question")
    assert generic["runtime_mode"] == "agent"

    skill = project_api.client.post(
        "/api/v1/sessions/", json={"title": "Skill", "skill_id": "research"}
    )
    assert skill.status_code == 200, skill.text
    assert skill.json()["runtime_mode"] == "agent"

    project = _create_project(project_api, name="Agent project")
    assigned = _create_session(project_api, title="Project", project_id=project["id"])
    assert assigned["runtime_mode"] == "agent"


def test_runtime_mode_switch_persists_clears_native_session_and_reaches_runtime(project_api):
    session = _create_session(project_api, title="Mode switch")
    assert project_api.store.set_claude_session_id("user-a", session["id"], "native-old")

    changed = project_api.client.patch(
        f"/api/v1/sessions/{session['id']}", json={"runtime_mode": "qa"}
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["runtime_mode"] == "qa"
    assert changed.json()["claude_session_id"] is None
    assert project_api.chat_service.reset_sessions == [session["id"]]

    response = _send_context_chat(
        project_api,
        session["id"],
        assistant_message_id="assistant-qa",
        runtime_mode="qa",
    )
    assert response.status_code == 200, response.text
    assert project_api.chat_service.runtime_mode == "qa"


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect_on", ["http.response.start", "http.response.body"])
async def test_chat_disconnect_releases_execution_and_saves_partial_output(
    project_api, disconnect_on
):
    from starlette.requests import ClientDisconnect, Request

    from app.schemas.chat import ChatRequest

    owner = project_api.identity["user_id"]
    session_id = project_api.store.create_session(owner)["id"]
    scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
    request = ChatRequest(
        session_id=session_id,
        assistant_message_id="assistant-test",
        messages=[{"id": "user-test", "role": "user", "content": "hello"}],
    )
    response = await chat.chat_completion(request, Request(scope), owner)
    assert get_chat_execution_guard().is_active(session_id)

    async def send(message):
        if message["type"] == disconnect_on:
            raise OSError("client disconnected")

    async def receive():
        return {"type": "http.disconnect"}

    with pytest.raises(ClientDisconnect):
        await response(scope, receive, send)

    assert not get_chat_execution_guard().is_active(session_id)
    messages = project_api.store.list_messages(session_id, user_id=owner)
    assistant = [item["content"] for item in messages if item["role"] == "assistant"]
    assert assistant == (["context received"] if disconnect_on == "http.response.body" else [])
