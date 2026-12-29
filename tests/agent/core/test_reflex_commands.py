"""Explicit command signals use Reflex delivery without starting another agent run."""

import asyncio
from collections.abc import AsyncGenerator
from dataclasses import asdict, replace
from unittest.mock import AsyncMock

import pytest
from pydantic_ai import AgentRunResult, AgentRunResultEvent
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.tools import DeferredToolRequests
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.config import ChannelConfig, ChannelStreamConfig
from octomate.config.channels import FastapiChannelConfig
from octomate.database import async_session
from octomate.events import (
    MessageSentEvent,
    ReflexAsleepEvent,
    ReflexAwakeEvent,
    ReflexPhaseChangedEvent,
    RunActivityChangedEvent,
    RunEndedEvent,
    RunResultEvent,
    RunStartedEvent,
)
from octomate.managers.invocation import Interruption
from octomate.nerve import ThreadTopic
from octomate.reflex.graph import driven_reflex_graph
from octomate.reflex.nodes.awake import Awake
from octomate.reflex.state import ReflexDeps, ReflexState
from octomate.reflex.suspender import ReflexSuspender
from octomate.schemas.commands import (
    CommandContext,
    CommandError,
    CommandIntent,
    CommandOutcomeEvent,
    CommandResult,
)
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.events import MessageEvent
from octomate.schemas.segments import TextSegment
from octomate.schemas.thread import ThreadCommand, ThreadKey
from octomate.schemas.triage import (
    TELEPORT_DEFER_KIND,
    SummonDecision,
    TeleportDecision,
)
from octomate.schemas.user import UserProfile
from octomate.signals import (
    AwakeSignal,
    CommandSignal,
    ContinueSignal,
    DeferredActionBatchResponse,
    DrivenAwakeSignal,
    DrivenGatewaySignal,
    NativeGatewaySignal,
    SummonSignal,
)
from octomate.tentacles.channel import ChannelOutput
from octomate.tentacles.fastapi.base import FastapiTentacle
from octomate.tentacles.stream import ReactStreamEvent
from tests.agent.core.test_command_execution import ExecutingAgent
from tests.support.agents import FakeAgent, override_model
from tests.support.channels import FakeChannelTentacle
from tests.support.nerve import drawing, held, kicked
from tests.support.users import a_linked_profile, a_user


@pytest.fixture
async def scenario(
    in_memory_engine: AsyncEngine,
) -> tuple[Octomate, ExecutingAgent, FakeChannelTentacle, CommandSignal]:
    app = Octomate()
    agent = app.connect(ExecutingAgent())
    channel = app.connect(
        FakeChannelTentacle(
            octomate=app, config=ChannelConfig(type="fake", agents=[agent.id])
        )
    )
    user = await a_user()
    address = ChannelAddress("im", "thread", "chat", "user", "thread")
    thread = await app.threads.ensure(address, owner_id=user.id)
    await app.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id=channel.id,
                chat_type=address.chat_type,
                chat_id=address.chat_id,
                channel_thread_id=address.channel_thread_id,
                user_id=address.user_id,
                sender=await a_linked_profile(
                    app.users, address.channel_tentacle_id, address.user_id, user.id
                ),
                segments=[TextSegment(data={"text": "Earlier chat context"})],
            )
        ]
    )
    conversation = await app.conversations.ensure(thread.id, agent_tentacle_id=agent.id)
    await app.threads.record_handoff(
        thread, to_agent_tentacle_id=agent.id, to_model="test"
    )
    context = CommandContext(
        agent_id=agent.id,
        user_id=user.id,
        address=address,
        cwd=(await app.workspaces.resolve(thread.id, None, user.id)).path,
        conversation=conversation,
        model="test",
        permission_mode=agent.default_permission_mode,
    )
    signal = CommandSignal(
        context,
        CommandIntent(command_id="skill", arguments='  "raw argument"\n--flag=✓  '),
        "command-1",
    )
    return app, agent, channel, signal


@pytest.mark.parametrize("entry", ["message", "continue", "summon", "driven", "native"])
async def test_admission_refuses_a_participant_before_graph_side_effects(
    scenario: tuple[Octomate, ExecutingAgent, FakeChannelTentacle, CommandSignal],
    entry: str,
) -> None:
    app, agent, channel, command = scenario
    conversation = command.context.conversation
    assert conversation is not None
    bob = await a_user("bob", profiles={channel.id: "bob"})
    sender = UserProfile(channel_user_id="bob", user_id=bob.id)
    address = replace(command.context.address, user_id="bob")
    message = MessageEvent(
        tentacle_id=channel.id,
        chat_type=address.chat_type,
        chat_id=address.chat_id,
        channel_thread_id=address.channel_thread_id,
        user_id="bob",
        sender=sender,
        segments=[TextSegment(data={"text": "Keep this for the owner's next call"})],
    )
    [recorded] = await app.threads.record_inbounds([message])
    before = await app.threads.get(conversation.thread_id, user_id=bob.id)
    assert before is not None
    decision = SummonDecision(
        agent_id=agent.id,
        model="test",
        reason="Change agent",
        brief="take over",
        hint="take over",
    )
    signals: dict[str, AwakeSignal] = {
        "message": DrivenAwakeSignal([message]),
        "continue": ContinueSignal(
            decision=decision,
            destination=address,
            agent_id=agent.id,
            user_profile=sender,
            thread_id=before.id,
            origin=address,
            source_address=address,
        ),
        "summon": SummonSignal(
            decision=decision,
            destination=address,
            agent_id=agent.id,
            user_profile=sender,
            owner_id=bob.id,
        ),
        "driven": DrivenGatewaySignal(
            decision=decision,
            thread_id=before.id,
            agent_id=agent.id,
            source=address,
            user_profile=sender,
            owner_id=bob.id,
        ),
        "native": NativeGatewaySignal(
            decision=TeleportDecision(
                agent_id=agent.id, hint="move", destination=address
            ),
            source=address,
            agent_id=agent.id,
            user_profile=sender,
            owner_id=bob.id,
        ),
    }
    with pytest.raises(PermissionError, match="Only the thread owner"):
        await agent.siphon.reflex(
            signals[entry], origin=address, interruption=Interruption()
        )
    after = await app.threads.get(before.id)
    assert after is not None
    assert after.owner_id == before.owner_id
    assert [message.id for message in after.messages] == [
        message.id for message in before.messages
    ]
    assert recorded.id in {message.id for message in after.messages}
    assert not agent.calls
    assert not agent.intents
    assert not agent.turns
    assert not app.gateway.sessions


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("gateway", [False, True])
async def test_direct_command_delivers_feedback_without_model_history_and_replays_once(
    scenario: tuple[Octomate, ExecutingAgent, FakeChannelTentacle, CommandSignal],
    stream: bool,
    gateway: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, agent, channel, signal = scenario
    channel.config.stream = ChannelStreamConfig(enabled=stream)
    agent.config.gateway = gateway
    assert agent.info(agent.catalog).gateway is gateway
    capabilities = AsyncMock(return_value=[])
    monkeypatch.setattr(agent, "user_capabilities", capabilities)
    state = ReflexState(
        user_profile=UserProfile(
            channel_tentacle_id=signal.context.address.channel_tentacle_id,
            channel_user_id=signal.context.address.user_id,
            user_id=signal.context.user_id,
        ),
        thread=await app.threads.get(signal.context.conversation.thread_id)
        if signal.context.conversation is not None
        else None,
    )
    state.preferences = await app.invocations.prepare(None, app.agents, {})
    async with (
        drawing(channel),
        app.nerves.events.publish(signal.context.address) as impulses,
    ):
        await driven_reflex_graph.run(
            inputs=Awake(signal),
            state=state,
            deps=ReflexDeps(
                tentacles=app.tentacles,
                action_manager=app.deferred_actions,
                conversation_manager=app.conversations,
                files=app.files,
                gateway=app.gateway,
                invocations=app.invocations,
                projects=app.projects,
                thread_manager=app.threads,
                users=app.users,
                workspaces=app.workspaces,
                impulses=impulses,
            ),
        )
    assert state.decision is None
    await kicked(app, signal)
    assert agent.intents == [signal.intent]
    assert not agent.turns
    assert not app.gateway.sessions
    assert any(
        message.get("text") == "Done"
        for _, _, messages, *_ in channel.sent
        for message in messages
    )
    conversation = signal.context.conversation
    assert conversation is not None
    stored = await app.conversations.get(conversation.id)
    assert len(await stored.runs) == 0
    receipt = await app.threads.find_message(
        conversation.thread_id, signal.delivery_id, "inbound"
    )
    assert isinstance(receipt, ThreadCommand)
    assert isinstance(receipt.outcome, CommandResult)
    capabilities.assert_awaited_once()
    assert isinstance(agent.suspender, ReflexSuspender)
    assert agent.suspender.decision is None
    assert (agent.session is not None) is gateway


@pytest.mark.parametrize("stream", [False, True])
async def test_command_agent_stream_is_recorded_bound_and_delivered_without_another_run(
    scenario: tuple[Octomate, ExecutingAgent, FakeChannelTentacle, CommandSignal],
    stream: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, agent, channel, signal = scenario
    channel.config.stream = ChannelStreamConfig(enabled=stream)
    conversation = signal.context.conversation
    assert conversation is not None
    result = AgentRunResult[ChannelOutput]("Command reply")
    agent.requires_runtime = True

    async def events() -> AsyncGenerator[ReactStreamEvent[ChannelOutput]]:
        session = app.gateway.get(conversation.id)
        assert session is not None
        assert agent.prepared_invocation is not None
        assert session.invocation is agent.prepared_invocation
        assert isinstance(agent.suspender, ReflexSuspender)
        assert agent.suspender.run_name == "command"
        assert agent.suspender.decision is None
        await app.conversations.record_agent_run(
            conversation,
            result.run_id,
            [
                ModelRequest(
                    parts=[UserPromptPart(content=f"/review {signal.intent.arguments}")]
                ),
                ModelResponse(parts=[TextPart(content="Command reply")]),
            ],
        )
        yield AgentRunResultEvent(result)
        assert agent.suspender.decision is not None
        assert agent.suspender.decision.agent_id == agent.id
        assert agent.suspender.decision.model == signal.context.model

    agent.behavior = "stream_complete"
    monkeypatch.setattr(agent, "events", events)
    await kicked(app, signal)
    assert agent.session is not None
    assert agent.session.invocation is None
    await kicked(app, signal)
    assert agent.intents == [signal.intent]
    assert not agent.turns
    assert not app.gateway.sessions
    thread = await app.threads.get(conversation.thread_id)
    assert thread is not None
    replies = [
        message for message in thread.messages if message.direction == "outbound"
    ]
    assert len(replies) == 1
    assert replies[0].message_text == "Command reply"
    bound = await app.threads.related_model_messages(replies[0].id)
    assert len(bound) == 1
    assert bound[0].run_id == result.run_id
    assert any(
        message.get("text") == "Command reply"
        for _, _, messages, *_ in channel.sent
        for message in messages
    )
    receipt = await app.threads.find_message(thread.id, signal.delivery_id, "inbound")
    assert isinstance(receipt, ThreadCommand)
    assert receipt.outcome == CommandResult()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("defer_first", [False, True])
async def test_command_defers_through_reflex_then_resumes_as_an_ordinary_agent_run(
    scenario: tuple[Octomate, ExecutingAgent, FakeChannelTentacle, CommandSignal],
    stream: bool,
    defer_first: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, agent, channel, signal = scenario
    channel.config.stream = ChannelStreamConfig(enabled=stream)
    conversation = signal.context.conversation
    assert conversation is not None
    thread = await app.threads.get(conversation.thread_id, with_messages=False)
    assert thread is not None
    override_model(agent, "opus", runtime="selected-model")
    await app.threads.record_handoff(
        thread, to_agent_tentacle_id=agent.id, to_model="opus"
    )
    signal = replace(signal, context=replace(signal.context, model="opus"))
    requests = DeferredToolRequests(
        approvals=[
            ToolCallPart(
                tool_name="write_file", args={"path": "draft.txt"}, tool_call_id="write"
            )
        ]
    )

    async def events() -> AsyncGenerator[ReactStreamEvent[ChannelOutput]]:
        assert isinstance(agent.suspender, ReflexSuspender)
        assert agent.suspender.decision is None
        if not defer_first:
            yield MessageSentEvent(segments=[TextSegment(data={"text": "Working"})])
        event = await agent.suspender.suspend(requests)
        if event is not None:
            yield event
        yield AgentRunResultEvent(AgentRunResult(requests))

    agent.behavior = "stream_complete"
    monkeypatch.setattr(agent, "events", events)
    await kicked(app, signal)
    assert isinstance(agent.suspender, ReflexSuspender)
    batch_id = agent.suspender.suspended_batch_id
    assert batch_id is not None
    batch = await app.deferred_actions.get_batch(batch_id)
    assert batch.run_name == "command"
    assert batch.decision is not None
    assert batch.decision.agent_id == agent.id
    assert batch.decision.model == signal.context.model
    assert signal.context.conversation is not None
    assert batch.conversation_id == signal.context.conversation.id
    approval = next(iter(batch.approvals))
    agent.reception_output = "Approved"
    await kicked(
        app,
        DeferredActionBatchResponse(
            batch_id=batch_id,
            responder_id=signal.context.address.user_id,
            approvals={approval.id: True},
        ),
    )
    runs = agent.turns
    assert len(runs) == 1
    assert runs[0].run_name == "resume"
    assert runs[0].model == "selected-model"
    assert len(agent.intents) == 1


@pytest.mark.parametrize("stream", [False, True])
async def test_command_teleport_before_first_event_continues_the_agent_run(
    scenario: tuple[Octomate, ExecutingAgent, FakeChannelTentacle, CommandSignal],
    stream: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, agent, channel, signal = scenario
    channel.config.stream = ChannelStreamConfig(enabled=stream)
    requests = DeferredToolRequests(
        calls=[ToolCallPart(tool_name="teleport", args={}, tool_call_id="move")],
        metadata={
            "move": {
                "kind": TELEPORT_DEFER_KIND,
                "destination": asdict(signal.context.address),
                "new_thread": False,
                "resume": True,
            }
        },
    )

    async def events() -> AsyncGenerator[ReactStreamEvent[ChannelOutput]]:
        assert isinstance(agent.suspender, ReflexSuspender)
        assert agent.suspender.decision is None
        await agent.suspender.suspend(requests)
        yield AgentRunResultEvent(AgentRunResult(requests))

    agent.behavior = "stream_complete"
    agent.reception_output = "Continued"
    monkeypatch.setattr(agent, "events", events)
    await kicked(app, signal)
    runs = agent.turns
    assert len(runs) == 1
    assert runs[0].run_name == "teleport"
    assert signal.context.conversation is not None
    assert runs[0].thread_id == signal.context.conversation.thread_id
    assert runs[0].model == agent.runtime_model("test")
    assert runs[0].deferred_results is not None
    assert "move" in runs[0].deferred_results.calls
    assert len(agent.intents) == 1
    assert not app.gateway.sessions


@pytest.mark.parametrize("stream", [False, True])
async def test_command_gateway_handoff_continues_on_the_receiving_agent(
    scenario: tuple[Octomate, ExecutingAgent, FakeChannelTentacle, CommandSignal],
    stream: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, agent, channel, signal = scenario
    channel.config.stream = ChannelStreamConfig(enabled=stream)
    other = app.connect(FakeAgent(id="other", reception_output="Handed over"))
    channel.config.agents.append(other.id)
    conversation = signal.context.conversation
    assert conversation is not None

    async def events() -> AsyncGenerator[ReactStreamEvent[ChannelOutput]]:
        session = app.gateway.get(conversation.id)
        assert session is not None
        session.decision = SummonDecision(
            agent_id=other.id,
            model="opus",
            reason="Continue with another agent",
            hint="Handing over",
            brief="Continue this review",
        )
        yield AgentRunResultEvent(AgentRunResult(""))

    agent.behavior = "stream_complete"
    monkeypatch.setattr(agent, "events", events)
    async with app.nerves.events.subscribe(
        ThreadTopic(ThreadKey.model_validate(signal.context.address))
    ) as live:
        await kicked(app, signal)
        carried = [impulse.event for impulse in held(live)]
    assert [event for event in carried if isinstance(event, CommandOutcomeEvent)] == [
        CommandOutcomeEvent(outcome=CommandResult(), request_id=signal.request_id)
    ]
    assert carried[-1] == ReflexAsleepEvent(
        outcome="completed", request_id=signal.request_id
    )
    assert len(agent.intents) == 1
    assert not agent.turns
    runs = other.turns
    assert len(runs) == 1
    assert runs[0].prompt == "Continue this review"
    command_gateway = agent.session
    assert command_gateway is not None
    handoff_gateway = runs[0].session
    assert handoff_gateway is not None
    assert handoff_gateway is not command_gateway
    assert command_gateway.current_agent_id == agent.id
    assert command_gateway.conversation_id == conversation.id
    assert handoff_gateway.current_agent_id == other.id
    assert handoff_gateway.conversation_id != conversation.id
    assert not app.gateway.sessions


@pytest.mark.parametrize("reason", ["busy", "unknown", "unavailable"])
async def test_refused_command_does_not_mount_user_tools_or_save_a_workspace(
    scenario: tuple[Octomate, ExecutingAgent, FakeChannelTentacle, CommandSignal],
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, agent, channel, signal = scenario
    conversation = signal.context.conversation
    assert conversation is not None
    if reason == "busy":
        app.gateway.sessions[conversation.id] = None
    elif reason == "unknown":
        signal = replace(signal, intent=CommandIntent(command_id="missing"))
    else:
        channel.config.agents = []
    capabilities = AsyncMock(return_value=[])
    monkeypatch.setattr(agent, "user_capabilities", capabilities)
    outcome = await kicked(app, signal)
    assert isinstance(outcome, CommandError)
    assert outcome.status == reason
    assert not agent.intents
    capabilities.assert_not_awaited()
    if reason == "busy":
        assert conversation.id in app.gateway.sessions
        assert app.gateway.sessions[conversation.id] is None


@pytest.mark.parametrize("cancel", [False, True])
async def test_user_preparation_failure_releases_guard_without_accepting_command(
    scenario: tuple[Octomate, ExecutingAgent, FakeChannelTentacle, CommandSignal],
    cancel: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, agent, _channel, signal = scenario
    error = asyncio.CancelledError if cancel else RuntimeError
    with monkeypatch.context() as patch:
        patch.setattr(agent, "user_capabilities", AsyncMock(side_effect=error))
        with pytest.raises(error):
            await kicked(app, signal)
    assert not agent.intents
    assert not app.gateway.sessions
    async with async_session() as session:
        assert await session.count(ThreadCommand) == 0
    await kicked(app, signal)
    assert agent.intents == [signal.intent]


@pytest.mark.parametrize("cancel", [False, True])
async def test_command_failure_closes_native_stream_before_releasing_guard(
    scenario: tuple[Octomate, ExecutingAgent, FakeChannelTentacle, CommandSignal],
    cancel: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, agent, _channel, signal = scenario
    conversation = signal.context.conversation
    assert conversation is not None
    closed = asyncio.Event()

    async def events() -> AsyncGenerator[ReactStreamEvent[ChannelOutput]]:
        owner = asyncio.current_task()
        try:
            yield MessageSentEvent(segments=[TextSegment(data={"text": "Working"})])
            if cancel:
                raise asyncio.CancelledError
            raise RuntimeError("Native failure")
        finally:
            assert asyncio.current_task() is owner
            assert conversation.id in app.gateway.sessions
            closed.set()

    agent.behavior = "stream_complete"
    monkeypatch.setattr(agent, "events", events)
    with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
        await kicked(app, signal)
    assert closed.is_set()
    assert not app.gateway.sessions
    receipt = await app.threads.find_message(
        conversation.thread_id, signal.delivery_id, "inbound"
    )
    assert isinstance(receipt, ThreadCommand)
    assert isinstance(receipt.outcome, CommandError)
    assert receipt.outcome.status == "failed"


@pytest.mark.parametrize("model_run", [False, True])
async def test_a_commands_events_reach_its_trunkline_thread(
    scenario: tuple[Octomate, ExecutingAgent, FakeChannelTentacle, CommandSignal],
    model_run: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, agent, _channel, signal = scenario
    channel = app.connect(
        FastapiTentacle(
            "trunkline",
            app,
            config=FastapiChannelConfig(agents=[agent.id]),
            managers=app.managers,
        )
    )
    channel.self_profile = await channel.ink.inspect()
    address = replace(
        signal.context.address,
        channel_tentacle_id=channel.id,
        chat_id=str(signal.context.user_id),
        user_id=str(signal.context.user_id),
    )
    thread = await app.threads.ensure(address, owner_id=signal.context.user_id)
    await app.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id=channel.id,
                chat_type=address.chat_type,
                chat_id=address.chat_id,
                channel_thread_id=address.channel_thread_id,
                user_id=address.user_id,
                sender=await a_linked_profile(
                    app.users, channel.id, address.user_id, signal.context.user_id
                ),
            )
        ]
    )
    conversation = await app.conversations.ensure(thread.id, agent_tentacle_id=agent.id)
    await app.threads.record_handoff(
        thread, to_agent_tentacle_id=agent.id, to_model="test"
    )
    signal = replace(
        signal,
        context=replace(
            signal.context,
            address=address,
            conversation=conversation,
            cwd=(
                await app.workspaces.resolve(thread.id, None, signal.context.user_id)
            ).path,
        ),
    )

    async def events() -> AsyncGenerator[ReactStreamEvent[ChannelOutput]]:
        yield AgentRunResultEvent(AgentRunResult("Done"))

    if model_run:
        agent.behavior = "stream_complete"
        monkeypatch.setattr(agent, "events", events)
    async with app.nerves.events.subscribe(
        ThreadTopic(ThreadKey.model_validate(address))
    ) as live:
        await kicked(app, signal)
        received = [impulse.event for impulse in held(live)]
    assert [type(event) for event in received] == [
        ReflexAwakeEvent,
        ReflexPhaseChangedEvent,
        *(
            [RunStartedEvent, RunActivityChangedEvent, RunResultEvent, RunEndedEvent]
            if model_run
            else [MessageSentEvent]
        ),
        ReflexPhaseChangedEvent,
        CommandOutcomeEvent,
        ReflexAsleepEvent,
    ]
    assert len(agent.intents) == 1
    assert not app.gateway.sessions
