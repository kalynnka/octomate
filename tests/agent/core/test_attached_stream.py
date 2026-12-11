from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import aclosing
from pathlib import Path
from unittest.mock import AsyncMock

import anyio
import pytest
from anyio.abc import ObjectReceiveStream
from pydantic_ai import AgentRunResultEvent
from pydantic_ai.messages import EnqueuedMessagesEvent, PartEndEvent
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.database import async_session
from octomate.events import RunEndedEvent, RunStartedEvent
from octomate.nerve import Impulse
from octomate.schemas.runs import ExternalAgentRun
from octomate.schemas.thread import MessageBinding
from octomate.tentacles.codex.tailer import CodexTranscriptTailer, TailState
from octomate.tentacles.stream import ReactStreamEvent
from tests.agent.codex.test_native_ingest import (
    ROLLOUT_LABEL,
    SENDER,
    SESSION_ADDRESS,
    SESSION_ID,
    TURN_ID,
    wired,
    write_rollout,
)
from tests.support.nerve import held


@pytest.fixture
async def attached(
    in_memory_engine: AsyncEngine,
) -> AsyncGenerator[
    tuple[CodexTranscriptTailer, TailState, ObjectReceiveStream[Impulse]]
]:
    app = Octomate()
    _, tailer = wired(app)
    sending, receiving = anyio.create_memory_object_stream[Impulse](100)
    async with sending, receiving:
        state, _ = await tailer.attach_remote(
            SESSION_ID, ROLLOUT_LABEL, SENDER, SESSION_ADDRESS, sending
        )
        try:
            yield tailer, state, receiving
        finally:
            tailer.detach_remote(state)


@pytest.fixture
def transcript(tmp_path: Path) -> list[str]:
    path = tmp_path / "transcript.jsonl"
    write_rollout(path)
    return path.read_text().splitlines()


async def uploaded(
    tailer: CodexTranscriptTailer, state: TailState, lines: list[str]
) -> AsyncGenerator[ReactStreamEvent[str], None]:
    offset = state.offset
    for raw in lines:
        end = offset + len(raw.encode()) + 1
        async with aclosing(
            tailer.feed_remote(state, None, raw, offset, end)
        ) as source:
            async for event in source:
                yield event
        offset = end


@pytest.mark.parametrize("interrupted", [False, True])
async def test_uploaded_transcript_produces_agent_events_after_binding(
    attached: tuple[CodexTranscriptTailer, TailState, ObjectReceiveStream[Impulse]],
    transcript: list[str],
    interrupted: bool,
) -> None:
    tailer, state, receiving = attached
    if interrupted:
        transcript[-1] = transcript[-1].replace("task_complete", "turn_aborted")
    events: list[ReactStreamEvent[str]] = []
    async with aclosing(uploaded(tailer, state, transcript)) as source:
        async for event in source:
            events.append(event)
            if isinstance(event, AgentRunResultEvent):
                async with async_session() as session:
                    assert await session.count(ExternalAgentRun) == 1
                    assert await session.count(MessageBinding) == 2
                assert event.result.run_id == TURN_ID
                assert event.result.output == "done"
                assert state.conversation is not None
                assert event.result.conversation_id == str(state.conversation.id)
                history = await tailer.conversation_manager.history(
                    state.conversation.id
                )
                assert len(event.result.all_messages()) == len(history)

    assert isinstance(events[0], RunStartedEvent)
    assert any(isinstance(event, EnqueuedMessagesEvent) for event in events)
    assert any(isinstance(event, PartEndEvent) for event in events)
    assert isinstance(events[-2], AgentRunResultEvent)
    ended = events[-1]
    assert isinstance(ended, RunEndedEvent)
    assert ended.external
    assert ended.outcome == ("cancelled" if interrupted else "completed")
    assert ended.thread_message_id is not None
    assert state.recorded == {TURN_ID}
    assert held(receiving) == []

    replay = [event async for event in uploaded(tailer, state, transcript)]
    assert replay == []


async def test_disconnect_after_answer_does_not_produce_a_result(
    attached: tuple[CodexTranscriptTailer, TailState, ObjectReceiveStream[Impulse]],
    transcript: list[str],
) -> None:
    tailer, state, receiving = attached
    events = [event async for event in uploaded(tailer, state, transcript[:-1])]
    assert any(isinstance(event, PartEndEvent) for event in events)
    assert not any(
        isinstance(event, AgentRunResultEvent | RunEndedEvent) for event in events
    )
    tailer.detach_remote(state)
    assert held(receiving) == []
    async with async_session() as session:
        assert await session.count(ExternalAgentRun) == 0
        assert await session.count(MessageBinding) == 0


@pytest.mark.parametrize("failure", ["persistence", "binding"])
async def test_failed_commit_or_binding_does_not_produce_success(
    attached: tuple[CodexTranscriptTailer, TailState, ObjectReceiveStream[Impulse]],
    transcript: list[str],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    tailer, state, receiving = attached
    if failure == "persistence":
        monkeypatch.setattr(
            tailer.conversation_manager,
            "record_external_run",
            AsyncMock(side_effect=RuntimeError(failure)),
        )
    else:
        monkeypatch.setattr(
            tailer.thread_manager,
            "bind_native_run",
            AsyncMock(side_effect=RuntimeError(failure)),
        )
    events = [event async for event in uploaded(tailer, state, transcript[:-1])]
    async with aclosing(uploaded(tailer, state, transcript[-1:])) as source:
        with pytest.raises(RuntimeError, match=failure):
            await anext(source)
    assert not any(
        isinstance(event, AgentRunResultEvent | RunEndedEvent) for event in events
    )
    assert state.recorded == set()
    assert held(receiving) == []


async def test_closing_decoder_after_result_releases_commit_lock(
    attached: tuple[CodexTranscriptTailer, TailState, ObjectReceiveStream[Impulse]],
    transcript: list[str],
) -> None:
    tailer, state, _ = attached
    async with aclosing(uploaded(tailer, state, transcript)) as source:
        async for event in source:
            if isinstance(event, AgentRunResultEvent):
                break
    with anyio.fail_after(1):
        async with tailer.locks.hold(state.session_id):
            assert TURN_ID in state.recorded
