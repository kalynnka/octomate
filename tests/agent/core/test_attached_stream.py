from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import aclosing
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock

import anyio
import pytest
from anyio.abc import ObjectReceiveStream
from pydantic_ai import AgentRunResult, AgentRunResultEvent
from pydantic_ai._utils import now_utc
from pydantic_ai.messages import EnqueuedMessagesEvent, PartEndEvent
from pydantic_graph import End, GraphRunContext
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.database import async_session
from octomate.events import (
    ReflexAsleepEvent,
    RunEndedEvent,
    RunResultEvent,
    RunStartedEvent,
)
from octomate.managers.invocation import Interruption, RunInterrupted
from octomate.nerve import AgentTopic, Impulse, ThreadTopic
from octomate.reflex.graph import React, ReflexDeps, ReflexResult, ReflexState
from octomate.reflex.state import ActiveReflex
from octomate.schemas.commands import CommandError
from octomate.schemas.runs import ExternalAgentRun
from octomate.schemas.thread import MessageBinding, ThreadKey
from octomate.schemas.triage import AgentRouteKey, SchemeDecision
from octomate.signals import (
    AsleepSignal,
    NativeGatewaySignal,
    StillAwake,
)
from octomate.tentacles.stream import ReactStreamEvent
from tentacles.codex.tailer import CodexTranscriptTailer, TailState
from tests.agent.codex.test_native_ingest import (
    ROLLOUT_LABEL,
    SENDER,
    SESSION_ADDRESS,
    SESSION_ID,
    TURN_ID,
    event,
    wired,
    write_rollout,
)
from tests.support.agents import FakeAgent
from tests.support.nerve import held, listening
from tests.support.users import a_user, an_owned_profile

RUN_ID = f"{SESSION_ID}:{TURN_ID}"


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
    lines = path.read_text().splitlines()
    usage = event(
        5,
        "token_count",
        info={"last_token_usage": {"input_tokens": 42, "output_tokens": 3}},
    )
    lines.insert(-1, json.dumps(usage))
    return lines


async def uploaded(
    tailer: CodexTranscriptTailer, state: TailState, lines: list[str]
) -> AsyncGenerator[ReactStreamEvent[str]]:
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
                    [run] = await session.list(ExternalAgentRun, limit=None)
                    assert await session.count(MessageBinding) == 2
                assert run.id == RUN_ID
                assert run.native_turn_id == TURN_ID
                assert run.native_session_id == SESSION_ID
                assert run.end_offset == state.offset
                assert state.conversation is not None
                assert run.conversation_id == state.conversation.id
                history = await tailer.conversation_manager.history(
                    state.conversation.id
                )
                assert event.result.run_id == run.id
                assert event.result.conversation_id == str(run.conversation_id)
                assert len(event.result.all_messages()) == len(history) == 3

    assert isinstance(events[0], RunStartedEvent)
    assert events[0].external
    assert any(isinstance(event, EnqueuedMessagesEvent) for event in events)
    assert any(isinstance(event, PartEndEvent) for event in events)
    assert not any(isinstance(event, RunResultEvent) for event in events)
    assert isinstance(events[-2], AgentRunResultEvent)
    result = events[-2].result
    assert result.output == "done"
    assert result.usage.requests == 2
    assert result.usage.input_tokens == 42
    assert result.usage.output_tokens == 3
    ended = events[-1]
    assert isinstance(ended, RunEndedEvent)
    assert ended.external
    assert ended.outcome == ("cancelled" if interrupted else "completed")
    assert ended.thread_message_id is not None
    assert state.recorded == {RUN_ID}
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
        isinstance(event, AgentRunResultEvent | RunResultEvent | RunEndedEvent)
        for event in events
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
        isinstance(event, AgentRunResultEvent | RunResultEvent | RunEndedEvent)
        for event in events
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
            assert RUN_ID in state.recorded


@pytest.fixture
async def react_context(
    attached: tuple[CodexTranscriptTailer, TailState, ObjectReceiveStream[Impulse]],
    monkeypatch: pytest.MonkeyPatch,
) -> GraphRunContext[ReflexState, ReflexDeps]:
    tailer, state, _ = attached
    app = Octomate()
    agent = FakeAgent(id="codex")
    agent.config.gateway = False
    app.connect(agent)
    monkeypatch.setattr(
        app.invocations,
        "invoke",
        AsyncMock(side_effect=AssertionError("called invoke")),
    )
    for method in ("run_stream_events", "resolve_conversation"):
        monkeypatch.setattr(
            agent, method, AsyncMock(side_effect=AssertionError(f"called {method}"))
        )
    deps = ReflexDeps(
        tentacles={agent.id: agent},
        action_manager=app.deferred_actions,
        conversation_manager=tailer.conversation_manager,
        files=app.files,
        gateway=app.gateway,
        invocations=app.invocations,
        projects=app.projects,
        thread_manager=tailer.thread_manager,
        users=app.users,
        workspaces=app.workspaces,
        impulses=state.impulses,
    )
    target = deps.resolve_target(state.address)
    assert state.conversation is not None
    thread = await tailer.thread_manager.get(
        state.conversation.thread_id, with_messages=False
    )
    assert thread is not None
    reflex = ReflexState(
        user_profile=state.sender,
        thread=thread,
        conversation_id=state.conversation.id,
        selection=AgentRouteKey(agent.id, None),
        source_target=target,
        target=target,
    )
    reflex.preferences = await app.invocations.prepare(
        state.sender.user_id, app.agents, {}
    )
    return GraphRunContext(state=reflex, deps=deps)


@pytest.mark.parametrize("boundary", ["completed", "cancelled", "disconnect"])
async def test_react_consumes_uploaded_events_without_rebinding_or_extra_boundaries(
    attached: tuple[CodexTranscriptTailer, TailState, ObjectReceiveStream[Impulse]],
    transcript: list[str],
    react_context: GraphRunContext[ReflexState, ReflexDeps],
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
) -> None:
    tailer, state, receiving = attached
    if boundary == "cancelled":
        transcript[-1] = transcript[-1].replace("task_complete", "turn_aborted")
    elif boundary == "disconnect":
        transcript = transcript[:-1]
    record_reply = AsyncMock(side_effect=AssertionError("reply already bound"))
    monkeypatch.setattr(react_context.deps, "record_reply", record_reply)
    react = React(source=uploaded(tailer, state, transcript))
    if boundary == "completed":
        result = await react.run(react_context)
        assert isinstance(result, End)
        assert isinstance(result.data, ReflexResult)
        assert result.data.result is not None
        assert result.data.result.run_id == RUN_ID
        assert result.data.result.output == "done"
    else:
        with pytest.raises(RunInterrupted):
            await react.run(react_context)
    record_reply.assert_not_called()
    events = [impulse.event for impulse in held(receiving)]
    starts = [event for event in events if isinstance(event, RunStartedEvent)]
    results = [event for event in events if isinstance(event, RunResultEvent)]
    ends = [event for event in events if isinstance(event, RunEndedEvent)]
    assert len(starts) == len(ends) == 1
    assert starts[0].external
    assert starts[0].agent_tentacle_id == "codex"
    if boundary == "disconnect":
        assert results == []
    else:
        [published] = results
        assert published.output == "done"
        assert published.usage.input_tokens == 42
        assert published.usage.output_tokens == 3
        assert events.index(published) < events.index(ends[0])
    assert ends[0].external
    assert ends[0].outcome == ("cancelled" if boundary == "disconnect" else boundary)
    assert (ends[0].thread_message_id is None) == (boundary == "disconnect")
    async with async_session() as session:
        assert await session.count(ExternalAgentRun) == (boundary != "disconnect")
        assert await session.count(MessageBinding) == (
            0 if boundary == "disconnect" else 2
        )


async def test_react_closes_source_before_finishing(
    attached: tuple[CodexTranscriptTailer, TailState, ObjectReceiveStream[Impulse]],
    transcript: list[str],
    react_context: GraphRunContext[ReflexState, ReflexDeps],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tailer, state, _ = attached
    closed = False

    async def source() -> AsyncGenerator[ReactStreamEvent[str]]:
        nonlocal closed
        try:
            async with aclosing(uploaded(tailer, state, transcript)) as events:
                async for event in events:
                    yield event
        finally:
            assert finish.await_count == 0
            closed = True

    finish = AsyncMock(side_effect=RuntimeError("finish reached"))
    monkeypatch.setattr(react_context.deps, "finish", finish)
    with pytest.raises(RuntimeError, match="finish reached"):
        await React(source=source()).run(react_context)
    assert closed
    finish.assert_awaited_once()


@pytest.mark.parametrize("outcome", ["completed", "cancelled", "failed"])
async def test_react_handles_external_boundary_without_model_result(
    attached: tuple[CodexTranscriptTailer, TailState, ObjectReceiveStream[Impulse]],
    react_context: GraphRunContext[ReflexState, ReflexDeps],
    outcome: Literal["completed", "cancelled", "failed"],
) -> None:
    _, state, receiving = attached
    ended = RunEndedEvent(external=True, outcome=outcome)

    async def source() -> AsyncGenerator[ReactStreamEvent[str]]:
        yield RunStartedEvent(address=state.address, external=True)
        yield ended

    if outcome == "cancelled":
        with pytest.raises(RunInterrupted):
            await React(source=source()).run(react_context)
    else:
        result = await React(source=source()).run(react_context)
        assert isinstance(result, End)
        assert isinstance(result.data, ReflexResult)
        assert result.data.result is None
        assert result.data.outcome == outcome
    start, end = [
        item.event
        for item in held(receiving)
        if isinstance(item.event, RunStartedEvent | RunEndedEvent)
    ]
    assert isinstance(start, RunStartedEvent)
    assert end is ended
    assert ended.outcome == outcome


@pytest.mark.parametrize("failure", ["resources", "publish", "persistence"])
async def test_react_closes_failed_source_and_reports_failure(
    attached: tuple[CodexTranscriptTailer, TailState, ObjectReceiveStream[Impulse]],
    transcript: list[str],
    react_context: GraphRunContext[ReflexState, ReflexDeps],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    tailer, state, receiving = attached
    source = uploaded(tailer, state, transcript)
    error = AsyncMock(side_effect=RuntimeError(failure))
    send = react_context.deps.impulses.send

    async def fail_send(impulse: Impulse) -> None:
        if isinstance(impulse.event, EnqueuedMessagesEvent):
            raise RuntimeError("publish")
        await send(impulse)

    match failure:
        case "resources":
            await anext(source)
            monkeypatch.setattr(react_context.deps, "resources", error)
        case "publish":
            monkeypatch.setattr(react_context.deps.impulses, "send", fail_send)
        case "persistence":
            monkeypatch.setattr(
                tailer.conversation_manager, "record_external_run", error
            )
    with pytest.raises(RuntimeError, match=failure):
        await React(source=source).run(react_context)
    with pytest.raises(StopAsyncIteration):
        await anext(source)
    events = [item.event for item in held(receiving)]
    starts = [event for event in events if isinstance(event, RunStartedEvent)]
    ends = [event for event in events if isinstance(event, RunEndedEvent)]
    assert len(starts) == len(ends) == (0 if failure == "resources" else 1)
    if ends:
        assert ends[0].outcome == "failed"
        assert ends[0].external
    async with async_session() as session:
        assert await session.count(ExternalAgentRun) == 0
        assert await session.count(MessageBinding) == 0


@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("failure", ["failed", "cancelled"])
async def test_drive_brackets_failure_on_first_source_read(
    attached: tuple[CodexTranscriptTailer, TailState, ObjectReceiveStream[Impulse]],
    react_context: GraphRunContext[ReflexState, ReflexDeps],
    external: bool,
    failure: str,
) -> None:
    _, state, receiving = attached
    deps = react_context.deps
    _, suspender, _ = await deps.resources(react_context.state)
    closed = False

    async def source() -> AsyncGenerator[ReactStreamEvent[str]]:
        nonlocal closed
        try:
            initial = [item.event for item in held(receiving)]
            assert [event.event_kind for event in initial] == [
                "run_started",
                "run_activity_changed",
            ]
            assert isinstance(initial[0], RunStartedEvent)
            assert initial[0].external == external
            match failure:
                case "failed":
                    raise RuntimeError("source failed")
                case "cancelled":
                    raise asyncio.CancelledError
            yield RunStartedEvent(address=state.address)
        finally:
            closed = True

    error = RuntimeError if failure == "failed" else asyncio.CancelledError
    with pytest.raises(error):
        await deps.drive(react_context.state, suspender, source(), external=external)
    assert closed
    events = [item.event for item in held(receiving)]
    assert len(events) == 1
    assert isinstance(events[0], RunEndedEvent)
    assert events[0].external == external
    assert events[0].outcome == failure


async def test_drive_rejects_events_after_terminal_boundary(
    attached: tuple[CodexTranscriptTailer, TailState, ObjectReceiveStream[Impulse]],
    react_context: GraphRunContext[ReflexState, ReflexDeps],
) -> None:
    _, state, receiving = attached

    async def source() -> AsyncGenerator[ReactStreamEvent[str]]:
        yield RunEndedEvent(external=True, outcome="completed")
        yield RunStartedEvent(address=state.address, external=True)

    stream = source()
    with pytest.raises(ValueError, match="exactly one run"):
        await React(source=stream).run(react_context)
    with pytest.raises(StopAsyncIteration):
        await anext(stream)
    ends = [
        item.event for item in held(receiving) if isinstance(item.event, RunEndedEvent)
    ]
    assert len(ends) == 1
    assert ends[0].outcome == "failed"


@pytest.mark.parametrize("cancel", [False, True])
async def test_drive_reports_source_cleanup_failure_before_ending(
    attached: tuple[CodexTranscriptTailer, TailState, ObjectReceiveStream[Impulse]],
    react_context: GraphRunContext[ReflexState, ReflexDeps],
    monkeypatch: pytest.MonkeyPatch,
    cancel: bool,
) -> None:
    _, _, receiving = attached
    deps = react_context.deps
    _, suspender, _ = await deps.resources(react_context.state)
    send = react_context.deps.impulses.send

    async def fail_send(impulse: Impulse) -> None:
        if isinstance(impulse.event, RunResultEvent):
            if cancel:
                raise asyncio.CancelledError
            raise RuntimeError("publish")
        await send(impulse)

    monkeypatch.setattr(react_context.deps.impulses, "send", fail_send)

    async def source() -> AsyncGenerator[ReactStreamEvent[str]]:
        try:
            yield AgentRunResultEvent(AgentRunResult(output="answer"))
        finally:
            assert not any(
                isinstance(item.event, RunEndedEvent) for item in held(receiving)
            )
            raise RuntimeError("source cleanup failed")

    with pytest.raises(RuntimeError, match="source cleanup failed"):
        await deps.drive(react_context.state, suspender, source(), external=True)
    events = [item.event for item in held(receiving)]
    assert len(events) == 1
    assert isinstance(events[0], RunEndedEvent)
    assert events[0].outcome == "failed"


async def test_attached_admission_preserves_an_existing_reflex(
    attached: tuple[CodexTranscriptTailer, TailState, ObjectReceiveStream[Impulse]],
    transcript: list[str],
) -> None:
    tailer, state, _ = attached
    app = Octomate()
    agent = app.connect(FakeAgent(id="codex"))
    key = ThreadKey.model_validate(state.address)
    active = ActiveReflex(now_utc(), agent.id)
    app.active_reflexes[key] = active
    assert state.conversation is not None
    async with aclosing(uploaded(tailer, state, transcript)) as source:
        with pytest.raises(StillAwake):
            await agent.siphon.sense(state.awake_signal, source=source)
    assert app.active_reflexes[key] is active
    assert not agent.siphon.reflexes


@pytest.mark.parametrize("cancel", ["shutdown", "uploader", "reflex"])
async def test_only_agent_shutdown_ends_an_attached_upload_normally(
    attached: tuple[CodexTranscriptTailer, TailState, ObjectReceiveStream[Impulse]],
    cancel: Literal["shutdown", "uploader", "reflex"],
) -> None:
    _, state, _ = attached
    app = Octomate()
    agent = app.connect(FakeAgent(id="codex"))
    key = ThreadKey.model_validate(state.address)
    state.sender = an_owned_profile(
        agent.id, state.address.user_id, user=await a_user()
    )
    await app.threads.ensure(key, native=True, owner_id=state.sender.user_id)
    waiting = asyncio.Event()

    async def source() -> AsyncGenerator[ReactStreamEvent[str]]:
        yield RunStartedEvent(address=state.address, external=True)
        waiting.set()
        await asyncio.Future[None]()

    async with (
        asyncio.timeout(5),
        app.nerves.events.subscribe(ThreadTopic(key)) as live,
        aclosing(source()) as events,
    ):
        async with agent:
            turn = await state.next_turn(events)
            assert turn is not None
            upload = asyncio.create_task(
                agent.siphon.sense(state.awake_signal, source=turn)
            )
            await waiting.wait()
            [reflex] = agent.siphon.reflexes[key]
            match cancel:
                case "uploader":
                    upload.cancel()
                case "reflex":
                    reflex.cancel()
            if cancel != "shutdown":
                with pytest.raises(asyncio.CancelledError):
                    await upload
        if cancel == "shutdown":
            await upload
        assert reflex.cancelled()
        assert not agent.siphon.reflexes
        assert key not in app.active_reflexes
        published = [item.event for item in held(live)]
        assert isinstance(published[-1], ReflexAsleepEvent)
        assert published[-1].outcome == "cancelled"
        assert not any(isinstance(event, RunResultEvent) for event in published)


async def test_signal_receiver_can_interrupt_an_attached_turn(
    attached: tuple[CodexTranscriptTailer, TailState, ObjectReceiveStream[Impulse]],
) -> None:
    _, state, _ = attached
    app = Octomate()
    agent = app.connect(FakeAgent(id="codex"))
    key = ThreadKey.model_validate(state.address)
    state.sender = an_owned_profile(
        agent.id, state.address.user_id, user=await a_user()
    )
    await app.threads.ensure(key, native=True, owner_id=state.sender.user_id)
    stopped = asyncio.Event()

    async def stop() -> None:
        stopped.set()

    async def source() -> AsyncGenerator[ReactStreamEvent[str]]:
        yield RunStartedEvent(address=state.address, external=True)
        [control] = agent.siphon.reflexes[key].values()
        async with control.handling(stop):
            app.nerves.signals.dispatch(AgentTopic(agent.id), AsleepSignal(thread=key))
            await stopped.wait()
        yield RunEndedEvent(external=True, outcome="completed")

    async with (
        asyncio.timeout(5),
        listening(app),
        app.nerves.events.subscribe(ThreadTopic(key)) as live,
        aclosing(source()) as events,
    ):
        while turn := await state.next_turn(events):
            await agent.siphon.sense(state.awake_signal, source=turn)
        assert not agent.siphon.reflexes
        assert key not in app.active_reflexes
        assert [
            item.event.outcome
            for item in held(live)
            if isinstance(item.event, RunEndedEvent | ReflexAsleepEvent)
        ] == ["cancelled", "cancelled"]


async def test_native_handoff_waits_for_attached_reflex_to_settle() -> None:
    app = Octomate()
    agent = app.connect(FakeAgent(id="codex"))
    profile = an_owned_profile(channel_tentacle_id="codex", channel_user_id="native")
    assert profile.user_id is not None
    address = SESSION_ADDRESS
    key = ThreadKey.model_validate(address)
    app.active_reflexes[key] = ActiveReflex(now_utc(), agent.id)
    signal = NativeGatewaySignal(
        agent_id=agent.id,
        user_profile=profile,
        owner_id=profile.user_id,
        source=address,
        decision=SchemeDecision(
            hint="Continue", brief="Continue the work", destination=address
        ),
    )
    interruption = Interruption(requested=True)
    task = asyncio.create_task(
        agent.siphon.reflex(signal, origin=address, interruption=interruption)
    )
    try:
        await asyncio.sleep(0)
        assert not task.done()
        assert ThreadTopic(key) not in app.nerves.events.subscribers
        app.active_reflexes.pop(key).asleep.set_result("completed")
        result = await asyncio.wait_for(task, timeout=2)
        assert isinstance(result, CommandError)
        assert result.message == "Run interrupted."
        assert key not in app.active_reflexes
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
