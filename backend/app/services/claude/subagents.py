"""Project native Agent messages onto one card per parent tool call."""

from typing import Any

from claude_agent_sdk.types import SystemMessage, ToolResultBlock, ToolUseBlock

TERMINAL = {"completed", "failed", "stopped"}
SUMMARY_LIMIT = 500


def _preview(content: object) -> str:
    if isinstance(content, list):
        content = "\n".join(
            item["text"]
            for item in content
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        )
    return content.strip()[:SUMMARY_LIMIT] if isinstance(content, str) else ""


class SubagentTasks:
    def __init__(self, active_ids: set[str] | None = None) -> None:
        self.active_ids = active_ids if active_ids is not None else set()
        self.cards: dict[str, dict[str, str]] = {}
        self.calls: dict[str, str] = {}  # native task ID -> parent tool_use_id
        self.background: set[str] = set()  # calls expecting a native parent continuation
        self.notifications: set[str] = set()  # native notification IDs not yet accounted for
        self.ready_for_reply: set[str] | None = None

    def _update(self, key: str, status: str, *, title: str = "", summary: str = "") -> list[dict]:
        old = self.cards.get(key, {})
        if old.get("status") in TERMINAL and old["status"] != status:
            return []
        card = {**old, "id": key, "title": old.get("title") or title or "子任务", "status": status}
        if summary:
            card["summary"] = summary
        if card == old:
            return []
        self.cards[key] = card
        return [{"type": "subagent", "data": card}]

    def request(self, block: ToolUseBlock) -> list[dict]:
        return self._update(block.id, "requested", title=_preview(block.input.get("description")))

    def child_message(self, key: str) -> list[dict]:
        return self._update(key, "running") if key in self.cards else []

    def tool_result(self, block: ToolResultBlock, result: dict[str, Any] | None) -> list[dict]:
        key = block.tool_use_id
        receipt = result if isinstance(result, dict) else {}
        if not block.is_error and (
            receipt.get("isAsync") is True
            or receipt.get("status") == "async_launched"
            or (key in self.background and not receipt.get("status"))
        ):
            if self.cards[key]["status"] != "stopped":
                self.background.add(key)
                if isinstance(tid := receipt.get("agentId"), str):
                    self.calls[tid] = key
                    if self.cards[key]["status"] not in TERMINAL:
                        self.active_ids.add(tid)
            return self._update(key, "running")
        self.background.discard(key)
        self.active_ids.difference_update(tid for tid, call in self.calls.items() if call == key)
        return self._update(
            key,
            "failed" if block.is_error else "completed",
            summary=_preview(receipt.get("content")) or _preview(block.content),
        )

    def lifecycle(self, msg: SystemMessage) -> list[dict]:
        data = msg.data
        tid = data.get("task_id")
        if not isinstance(tid, str) or not tid:
            return []
        call = data.get("tool_use_id")
        if msg.subtype == "task_started" and (
            call in self.cards or data.get("task_type") == "local_agent"
        ):
            key = self.calls.setdefault(tid, call or tid)
            if self.cards.get(key, {}).get("status") not in TERMINAL:
                self.active_ids.add(tid)
                if data.get("is_backgrounded") is True:
                    self.background.add(key)
            return self._update(key, "running", title=_preview(data.get("description")))
        key = self.calls.get(tid) or (call if call in self.cards else None)
        if msg.subtype == "task_notification" and self.background:
            # Shells can wake the parent with exactly the same Result.origin as an Agent.
            self.notifications.add(key or tid)
        if key is None:
            return []  # Do not render or wait for unrelated tasks.
        if msg.subtype == "task_progress":
            return self._update(key, "running")
        if msg.subtype not in {"task_updated", "task_notification"}:
            return []
        patch = data.get("patch") or {}
        status = data.get("status") or patch.get("status")
        status = "stopped" if status == "killed" else status
        if status not in TERMINAL:
            return []
        self.active_ids.discard(tid)
        if status == "stopped":
            # TaskStop can emit only a terminal patch, without waking the parent.
            self.background.discard(key)
        summary = _preview(data.get("summary") or patch.get("result") or patch.get("error"))
        return self._update(key, status, summary=summary)

    def parent_reply_started(self) -> None:
        # A child finishing while this reply streams still needs a later continuation.
        if self.background and self.ready_for_reply is None:
            self.ready_for_reply = self.notifications.copy()

    def needs_continuation(self, origin: dict | None, *, answered: bool = True) -> bool:
        # A zero-turn notification can have no AssistantMessage or init of its own.
        ready = (
            self.ready_for_reply
            if self.ready_for_reply is not None
            else (set() if answered else self.notifications)
        )
        if (
            ready
            and origin
            and origin.get("kind") == "task-notification"
            and not origin.get("subkind")
        ):
            # Result.origin does not carry a task ID. When deliveries overlap, never
            # credit a generic (e.g. Bash) wake-up as an Agent acknowledgement.
            key = min(ready, key=self.background.__contains__)
            # A delivery has one native Result, even when two reports arrive together.
            # A zero-turn no-op can drain a delivery, but cannot be the final parent answer.
            if answered or key not in self.background or len(self.background) > 1:
                self.notifications.discard(key)
                self.background.discard(key)
        self.ready_for_reply = None
        return bool(self.background)
