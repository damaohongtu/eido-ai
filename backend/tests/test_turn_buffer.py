from contextlib import aclosing

import pytest

from app.services.chat.events import ChatStreamState, StreamSignal
from app.services.chat.reconnect import TurnBuffer


@pytest.mark.asyncio
async def test_slow_reader_receives_full_snapshot_then_live_delta() -> None:
    state = ChatStreamState()
    buffer = TurnBuffer(state, capacity=2)
    async with aclosing(buffer.events(start_at_beginning=True)) as events:
        for part in ["first ", "second ", "third "]:
            event = {"type": "content", "content": part}
            state.apply(event)
            buffer.publish(event)
        snapshot = await anext(events)
        assert snapshot["type"] == "turn_snapshot"
        assert snapshot["data"]["content"] == "first second third "
        delta = {"type": "content", "content": "fourth"}
        state.apply(delta)
        buffer.publish(delta)
        assert await anext(events) == delta
        buffer.finish("completed")
        assert (await anext(events))["data"]["terminal"] == "completed"
        assert await anext(events) is StreamSignal.DONE


@pytest.mark.asyncio
async def test_new_reader_replaces_prior_content_even_after_finish() -> None:
    state = ChatStreamState()
    buffer = TurnBuffer(state)
    state.apply({"type": "content", "content": "answer"})
    buffer.finish("stopped")
    async with aclosing(buffer.events()) as events:
        snapshot = await anext(events)
        assert snapshot["data"]["content"] == "answer"
        assert snapshot["data"]["terminal"] == "stopped"
        assert await anext(events) is StreamSignal.DONE
