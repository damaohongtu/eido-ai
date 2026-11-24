"""A sandbox-owned turn with independent, read-only SSE subscribers."""

import asyncio
import logging
from collections import deque
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Any, Literal

from app.services.chat.events import ChatEvent, ChatStreamState, StreamSignal
from app.services.chat.turn import ChatTurn

logger = logging.getLogger(__name__)
TurnOutcome = Literal["completed", "stopped", "failed"]
REPLAY_CAPACITY = 256
HEARTBEAT_SECONDS = 12


def snapshot(content: str, extra: dict[str, Any], terminal: TurnOutcome | None) -> dict:
    return {"type": "turn_snapshot", "data": {"content": content, "extra": extra, "terminal": terminal}}


class TurnBuffer:
    """Readers use a bounded delta window; a lagging reader gets a fresh projection."""

    def __init__(self, state: ChatStreamState, *, capacity: int = REPLAY_CAPACITY) -> None:
        self._state = state
        self._events: deque[dict] = deque(maxlen=capacity)
        self._next = 0
        self._changed = asyncio.Event()
        self._terminal: TurnOutcome | None = None

    def _notify(self) -> None:
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()

    def publish(self, event: dict) -> None:
        self._events.append(event)
        self._next += 1
        self._notify()

    def finish(self, terminal: TurnOutcome) -> None:
        self._terminal = terminal
        self._notify()

    async def events(self, *, start_at_beginning: bool = False) -> AsyncGenerator[ChatEvent, None]:
        cursor = 0 if start_at_beginning else -1
        while True:
            first = self._next - len(self._events)
            if self._terminal is not None and not first <= cursor < self._next:
                extra = {**self._state.extra(), "turnOutcome": self._terminal}
                yield snapshot(self._state.content, extra, self._terminal)
                yield StreamSignal.DONE
                return
            if cursor < first:
                cursor = self._next
                # Preserve whitespace where new deltas will be appended.
                yield snapshot("".join(self._state.parts), self._state.extra(), None)
            elif cursor < self._next:
                event = self._events[cursor - first]
                cursor += 1
                yield event
            else:
                try:
                    await asyncio.wait_for(self._changed.wait(), HEARTBEAT_SECONDS)
                except TimeoutError:
                    yield StreamSignal.HEARTBEAT


class ReconnectableTurns:
    def __init__(self) -> None:
        self._runs: dict[tuple[str, str], tuple[ChatTurn, TurnBuffer, asyncio.Task[None]]] = {}

    def start(self, turn: ChatTurn) -> TurnBuffer:
        state = ChatStreamState()
        buffer = TurnBuffer(state)
        key = (turn.user_id, turn.session_id)
        task = asyncio.create_task(self._run(turn, buffer, state))
        self._runs[key] = (turn, buffer, task)
        return buffer

    def active_id(self, user_id: str, session_id: str) -> str | None:
        run = self._runs.get((user_id, session_id))
        return run[0].assistant_id if run else None

    def get(self, user_id: str, session_id: str, assistant_id: str) -> TurnBuffer | None:
        run = self._runs.get((user_id, session_id))
        return run[1] if run and run[0].assistant_id == assistant_id else None

    async def _run(self, turn: ChatTurn, buffer: TurnBuffer, state: ChatStreamState) -> None:
        outcome: TurnOutcome = "failed"
        try:
            async with aclosing(turn.events(state=state, reconnectable=True)) as events:
                async for event in events:
                    if isinstance(event, dict):
                        buffer.publish(event)
            outcome = state.outcome
        except Exception:
            logger.exception("无法完成可续接轮次 session=%s", turn.session_id)
        finally:
            buffer.finish(outcome)
            self._runs.pop((turn.user_id, turn.session_id), None)

    async def shutdown(self) -> None:
        runs = tuple(self._runs.values())
        for turn, _, _ in runs:
            turn.request_shutdown()
        await asyncio.gather(*(task for _, _, task in runs))


reconnectable_turns = ReconnectableTurns()
