"""Warm Claude Code SDK sessions keyed by Eido user and chat session."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, AsyncIterator

if TYPE_CHECKING:
    from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

    from app.services.claude.sdk_session import ClaudeSdkSession

CLIENT_IDLE_TTL_SEC = 15 * 60.0
CLIENT_POOL_MAX = 32
INTERRUPT_TIMEOUT_SEC = 3.0
logger = logging.getLogger(__name__)


class ClaudeCleanupError(RuntimeError):
    """The native client could not be confirmed closed; do not reuse this lease."""


@dataclass
class ClaudeSessionEntry:
    client: ClaudeSdkSession
    key: tuple[str, str]
    signature: tuple[Any, ...]
    created_at: float
    last_used: float
    busy: bool = True
    stale: bool = False
    active_task_ids: set[str] = field(default_factory=set)


@dataclass
class ClaudeTurn:
    client: ClaudeSDKClient
    warm_hit: bool = False
    connect_ms: float = 0.0
    healthy: bool = False
    active_task_ids: set[str] = field(default_factory=set)


class ClaudeSessionPool:
    """Own, reuse, steer and close long-lived Claude SDK subprocesses."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], ClaudeSessionEntry] = {}
        self._connecting: set[tuple[str, str]] = set()
        self._cleanup_tasks: set[asyncio.Task] = set()

    @property
    def entries(self) -> dict[tuple[str, str], ClaudeSessionEntry]:
        return self._entries

    @staticmethod
    def _key(user_id: str | None, session_id: str) -> tuple[str, str]:
        return user_id or "", session_id

    @staticmethod
    def _max_age_sec() -> float:
        from app.core.config import settings

        return max(0.0, min(CLIENT_IDLE_TTL_SEC, float(settings.EIDO_USER_TOKEN_TTL) - 30.0))

    async def _close(self, entry: ClaudeSessionEntry) -> None:
        try:
            await entry.client.disconnect()
        except Exception:
            # Closing is best effort during eviction and application shutdown.
            pass

    @staticmethod
    async def _confirm_disconnect(client: ClaudeSdkSession) -> None:
        try:
            await client.disconnect()
        except Exception as exc:
            raise ClaudeCleanupError("未能确认原生客户端已停止，会话已锁定") from exc

    def _close_later(self, entry: ClaudeSessionEntry) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._close(entry))
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)

    def _prune(self) -> None:
        now = time.monotonic()
        max_age = self._max_age_sec()
        for key, entry in list(self._entries.items()):
            if entry.busy:
                continue
            if (
                entry.stale
                or now - entry.last_used > CLIENT_IDLE_TTL_SEC
                or max_age <= 0
                or now - entry.created_at > max_age
            ):
                self._entries.pop(key)
                self._close_later(entry)

    @asynccontextmanager
    async def turn(
        self,
        *,
        options: ClaudeAgentOptions,
        user_id: str | None,
        session_id: str | None,
        signature: tuple[Any, ...],
    ) -> AsyncIterator[ClaudeTurn]:
        if not session_id:
            from claude_agent_sdk import ClaudeSDKClient

            started = time.perf_counter()
            async with ClaudeSDKClient(options=options) as client:
                yield ClaudeTurn(client, connect_ms=(time.perf_counter() - started) * 1000)
            return

        entry, warm_hit, connect_ms = await self.acquire(
            options=options,
            user_id=user_id,
            session_id=session_id,
            signature=signature,
        )
        turn = ClaudeTurn(
            entry.client.sdk, warm_hit, connect_ms, active_task_ids=entry.active_task_ids
        )
        try:
            yield turn
        except (asyncio.CancelledError, GeneratorExit):
            # Interrupt is only a request. Never reuse the client; awaited teardown
            # also covers children that have not announced their native ID yet.
            entry.stale = True
            await self._stop_native(turn)
            raise
        finally:
            await self.release(entry, healthy=turn.healthy)

    @staticmethod
    async def _stop_native(turn: ClaudeTurn) -> None:
        async def attempt(method: str, *args: str) -> None:
            try:
                async with asyncio.timeout(INTERRUPT_TIMEOUT_SEC):
                    await getattr(turn.client, method)(*args)
            except Exception:
                logger.warning("SDK %s 未确认，将关闭原生客户端", method, exc_info=True)

        await asyncio.gather(
            attempt("interrupt"),
            *(attempt("stop_task", task_id) for task_id in turn.active_task_ids),
        )

    async def acquire(
        self,
        *,
        options: ClaudeAgentOptions,
        user_id: str | None,
        session_id: str,
        signature: tuple[Any, ...],
    ) -> tuple[ClaudeSessionEntry, bool, float]:
        """Return ``(entry, warm_hit, connect_ms)`` for one exclusive turn."""
        from app.services.claude.sdk_session import ClaudeSdkSession

        self._prune()
        key = self._key(user_id, session_id)
        now = time.monotonic()
        current = self._entries.get(key)
        max_age = self._max_age_sec()
        if (
            current
            and not current.busy
            and not current.stale
            and current.signature == signature
            and max_age > 0
            and now - current.created_at <= max_age
        ):
            current.busy = True
            return current, True, 0.0

        if key in self._connecting or (current and current.busy):
            raise RuntimeError(f"Claude session 正在执行: {session_id}")

        self._connecting.add(key)
        try:
            if current is not None:
                self._entries.pop(key)
                await self._close(current)

            started = time.perf_counter()
            client = ClaudeSdkSession(options=options)
            try:
                await client.connect()
            except BaseException:
                # connect() unwinds a partially started owner task. Rejoin it to
                # distinguish a failed connect from a failed native disconnect.
                await self._confirm_disconnect(client)
                raise
            connect_ms = (time.perf_counter() - started) * 1000
            now = time.monotonic()
            entry = ClaudeSessionEntry(
                client=client,
                key=key,
                signature=signature,
                created_at=now,
                last_used=now,
            )
            self._entries[key] = entry
        finally:
            self._connecting.discard(key)

        candidates = sorted(
            (item for item in self._entries.values() if not item.busy and item is not entry),
            key=lambda item: item.last_used,
        )
        while len(self._entries) > CLIENT_POOL_MAX and candidates:
            victim = candidates.pop(0)
            if self._entries.pop(victim.key, None) is victim:
                self._close_later(victim)
        return entry, False, connect_ms

    async def release(self, entry: ClaudeSessionEntry, *, healthy: bool) -> None:
        if not healthy or entry.stale:
            entry.stale = True

            # Never cancel an in-progress shutdown (e.g. stop arrives just as a
            # quota rejection starts closing the client). Keep it busy on failure.
            async def close_entry() -> None:
                await self._confirm_disconnect(entry.client)
                if self._entries.get(entry.key) is entry:
                    del self._entries[entry.key]

            disconnect = asyncio.create_task(close_entry())
            try:
                await asyncio.shield(disconnect)
            except asyncio.CancelledError:
                await disconnect
                raise
        entry.active_task_ids.clear()
        entry.busy = False
        entry.last_used = time.monotonic()

    def reset_session(self, session_id: str) -> None:
        for key, entry in list(self._entries.items()):
            if key[1] != session_id:
                continue
            entry.stale = True
            if not entry.busy and self._entries.pop(key, None) is entry:
                self._close_later(entry)

    def reset_user(self, user_id: str | None = None) -> None:
        for key, entry in list(self._entries.items()):
            if user_id is not None and key[0] != user_id:
                continue
            entry.stale = True
            if not entry.busy and self._entries.pop(key, None) is entry:
                self._close_later(entry)

    def can_steer(self, user_id: str | None, session_id: str) -> bool:
        entry = self._entries.get(self._key(user_id, session_id))
        return bool(entry and entry.busy and not entry.stale)

    async def steer(self, user_id: str | None, session_id: str, content: str) -> bool:
        key = self._key(user_id, session_id)
        entry = self._entries.get(key)
        for _ in range(20):
            if entry and entry.busy and not entry.stale:
                break
            await asyncio.sleep(0.05)
            entry = self._entries.get(key)
        if not entry or not entry.busy or entry.stale:
            return False
        await entry.client.sdk.query(content)
        return True

    async def shutdown(self) -> None:
        entries = list(self._entries.values())
        self._entries.clear()
        if entries:
            await asyncio.gather(*(self._close(entry) for entry in entries), return_exceptions=True)
        if self._cleanup_tasks:
            await asyncio.gather(*tuple(self._cleanup_tasks), return_exceptions=True)
