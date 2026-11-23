"""Session-scoped queued chat execution.

Queued prompts are kept separate from persisted chat history until their turn
starts.  This preserves the natural user/assistant ordering while still letting
the UI accept more work during an active response.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import deque
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class QueuedChatRun:
    user_id: str
    session_id: str
    message_id: str
    content: str
    assistant_message_id: str
    model: str | None = None
    runtime_mode: str = "agent"
    context: str | None = None
    delivery_mode: str = "queue"


class ChatExecutionQueue:
    """Run one FIFO queue per session while allowing different sessions in parallel."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._queues: dict[tuple[str, str], deque[QueuedChatRun]] = {}
        self._drainers: dict[tuple[str, str], asyncio.Task[None]] = {}

    @staticmethod
    def _key(user_id: str, session_id: str) -> tuple[str, str]:
        return user_id, session_id

    def enqueue(
        self,
        run: QueuedChatRun,
        *,
        start: bool = True,
        front: bool = False,
    ) -> int:
        key = self._key(run.user_id, run.session_id)
        with self._lock:
            queue = self._queues.setdefault(key, deque())
            if front:
                queue.appendleft(run)
                position = 1
            else:
                queue.append(run)
                position = len(queue)
        if start:
            self.kick(run.user_id, run.session_id)
        return position

    def pending(self, user_id: str, session_id: str) -> list[dict[str, Any]]:
        key = self._key(user_id, session_id)
        with self._lock:
            return [
                {
                    "message_id": item.message_id,
                    "content": item.content,
                    "mode": item.delivery_mode,
                    "position": index + 1,
                }
                for index, item in enumerate(self._queues.get(key, ()))
            ]

    def has_pending_assistant(self, user_id: str, session_id: str, assistant_id: str) -> bool:
        with self._lock:
            return any(
                run.assistant_message_id == assistant_id
                for run in self._queues.get(self._key(user_id, session_id), ())
            )

    def count(self, user_id: str, session_id: str) -> int:
        key = self._key(user_id, session_id)
        with self._lock:
            return len(self._queues.get(key, ()))

    def remove(self, user_id: str, session_id: str, message_id: str) -> bool:
        return self.take(user_id, session_id, message_id) is not None

    def take(
        self,
        user_id: str,
        session_id: str,
        message_id: str,
    ) -> QueuedChatRun | None:
        """Atomically remove and return a pending run, preserving queue order."""
        key = self._key(user_id, session_id)
        with self._lock:
            queue = self._queues.get(key)
            if not queue:
                return None
            removed = next((item for item in queue if item.message_id == message_id), None)
            if removed is None:
                return None
            kept = deque(item for item in queue if item.message_id != message_id)
            if kept:
                self._queues[key] = kept
            else:
                self._queues.pop(key, None)
            return removed

    def kick(self, user_id: str, session_id: str) -> None:
        """Start a drainer when the session is idle; otherwise completion retries it."""
        from app.services.chat.execution_guard import get_chat_execution_guard

        key = self._key(user_id, session_id)
        with self._lock:
            if not self._queues.get(key):
                return
            current = self._drainers.get(key)
            if current is not None and not current.done():
                return
            if get_chat_execution_guard().is_active(session_id):
                return
            try:
                task = asyncio.create_task(self._drain(key))
            except RuntimeError:
                logger.exception("无法启动会话队列 session=%s", session_id)
                return
            self._drainers[key] = task
            task.add_done_callback(
                lambda completed, queue_key=key: self._finish(queue_key, completed)
            )

    def _finish(self, key: tuple[str, str], task: asyncio.Task[None]) -> None:
        with self._lock:
            if self._drainers.get(key) is task:
                self._drainers.pop(key, None)
        try:
            task.result()
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("会话队列执行器异常 session=%s", key[1])
        self.kick(*key)

    async def _drain(self, key: tuple[str, str]) -> None:
        while True:
            with self._lock:
                queue = self._queues.get(key)
                run = queue.popleft() if queue else None
                if queue is not None and not queue:
                    self._queues.pop(key, None)
            if run is None:
                return
            completed = await _execute_queued_run(run)
            if not completed:
                # A short Project-level write may temporarily block the shared
                # chat lease. Keep one drainer alive and retry without spinning.
                with self._lock:
                    self._queues.setdefault(key, deque()).appendleft(run)
                await asyncio.sleep(0.25)
                continue


async def _execute_queued_run(run: QueuedChatRun) -> bool:
    """Execute one queued prompt and persist it as a normal conversation turn."""
    from app.services.chat.events import ChatStreamState
    from app.services.chat.execution_guard import TurnStop, get_chat_execution_guard
    from app.services.chat.session_store import get_chat_session_store
    from app.services.chat.session_workspace import get_session_workspace_manager
    from app.services.claude.runtime import get_claude_runtime
    from app.services.projects.context import prepare_turn_context

    store = get_chat_session_store()
    session = store.get_session(run.user_id, run.session_id)
    if session is None:
        logger.warning("丢弃已删除会话的排队消息 session=%s", run.session_id)
        return True

    guard = get_chat_execution_guard()
    project_id = session.get("project_id")
    stop = TurnStop(run.assistant_message_id)
    if not guard.try_acquire(run.session_id, project_id=project_id, stop=stop):
        return False

    user_extra = {
        "deliveryMode": run.delivery_mode,
        "deliveryStatus": "running",
        "assistantMessageId": run.assistant_message_id,
    }
    try:
        service = get_claude_runtime()
        project_context = None
        if run.runtime_mode == "agent":
            project_context = prepare_turn_context(
                run.user_id, run.session_id, service.reset_session if service else None
            )

        store.append_message(
            run.user_id,
            run.session_id,
            message_id=run.message_id,
            role="user",
            content=run.content,
            extra=user_extra,
        )
        get_session_workspace_manager().session_root(run.session_id)

        from app.schemas.chat import Message as ChatMessage

        if service is None:
            raise RuntimeError("Claude Code 服务未初始化")
        execution_messages = [ChatMessage(id=run.message_id, role="user", content=run.content)]
        state = ChatStreamState()
        async for event in service.stream_events(
            execution_messages,
            run.context,
            user_id=run.user_id,
            session_id=run.session_id,
            project_context=project_context,
            project_id=project_id,
            model=run.model,
            runtime_mode=run.runtime_mode,
            stop=stop,
        ):
            if isinstance(event, dict):
                state.apply(event)

        store.append_message(
            run.user_id,
            run.session_id,
            message_id=run.assistant_message_id,
            role="assistant",
            content=state.content,
            extra=state.extra(),
        )
        store.append_message(
            run.user_id,
            run.session_id,
            message_id=run.message_id,
            role="user",
            content=run.content,
            extra={
                "deliveryMode": run.delivery_mode,
                "deliveryStatus": "stopped"
                if state.stopped
                else ("failed" if state.error else "completed"),
            },
        )
    except Exception as exc:
        logger.exception("排队消息执行失败 session=%s message=%s", run.session_id, run.message_id)
        store.append_message(
            run.user_id,
            run.session_id,
            message_id=run.message_id,
            role="user",
            content=run.content,
            extra={"deliveryMode": run.delivery_mode, "deliveryStatus": "failed"},
        )
        store.append_message(
            run.user_id,
            run.session_id,
            message_id=run.assistant_message_id,
            role="assistant",
            content=f"排队任务执行失败：{exc}",
            extra={},
        )
    finally:
        stop.finish()
        if not stop.cleanup_failed:
            guard.release(run.session_id)
    return True


_instance = ChatExecutionQueue()


def get_chat_execution_queue() -> ChatExecutionQueue:
    return _instance
