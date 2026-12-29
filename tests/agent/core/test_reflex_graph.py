"""The collapsed dispatch graph at the node level: Awake, Route, React,
Summon, and ResumeDeferred — driven with the canonical fake
agent/channel/managers. End-to-end behavior lives in test_dispatch.py."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from types import TracebackType
from typing import ClassVar, cast
from unittest.mock import AsyncMock

import pytest
from arcanus import Relation
from pydantic_ai import AgentCapability, AgentRunResult, AgentRunResultEvent, RunContext
from pydantic_ai.messages import ToolCallPart, UserPromptPart
from pydantic_ai.settings import ThinkingEffort
from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults
from pydantic_graph import GraphRunContext
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import ChannelConfig, ChannelStreamConfig
from octomate.events import (
    GatewayEvent,
    MessageSentEvent,
    ResultSegmentEvent,
    RunErrorEvent,
    RunResultEvent,
)
from octomate.fibers import Fiber
from octomate.habitat import NativeHabitat
from octomate.managers.deferred import DeferredActionManager
from octomate.managers.gateway import GatewayManager, OctomateSession
from octomate.managers.user import UserManager
from octomate.managers.workspaces import WorkspaceManager
from octomate.nerve import Impulse, Nerve
from octomate.reflex import (
    DeferredResult,
    ReflexDeps,
    ReflexResult,
    ReflexState,
    ResponseTarget,
    SummonDecision,
)
from octomate.reflex.graph import (
    Awake,
    React,
    ReflexGraphResult,
    ResumeDeferred,
    Route,
    build_reflex_graph,
)
from octomate.schemas.commands import CommandIntent
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.deferred import DeferredQuestion
from octomate.schemas.events import MessageEvent
from octomate.schemas.messages import ModelRequest
from octomate.schemas.segments import (
    FileData,
    FileSegment,
    HabitatFileData,
    MarkdownSegment,
    ReplySegment,
    StoredFileData,
    TextSegment,
)
from octomate.schemas.thread import Thread, ThreadCommand, ThreadKey, ThreadMessage
from octomate.schemas.triage import (
    AgentRoute,
    SchemeDecision,
)
from octomate.schemas.user import UserProfile
from octomate.schemas.volumes import UnregisteredProjectError, Volume
from octomate.signals import (
    ContinueSignal,
    DeferredActionBatchResponse,
    DrivenAwakeSignal,
    NativeGatewaySignal,
)
from octomate.tentacles.acp.channel import AcpChannelTentacle
from octomate.tentacles.acp.ink import AcpInk
from octomate.tentacles.agent import AgentDeps
from octomate.tentacles.base import Tentacle
from octomate.tentacles.channel import ChannelOutput, ChannelSurfaces
from octomate.tentacles.deferred import DeferredSuspender
from octomate.tentacles.feelers.output import DefaultTimelineFeeler
from octomate.tentacles.stream import ReactEventStream, ReactStreamEvent
from octomate.types.model import ModelCatalog, ModelMeta
from tests.support.agents import FakeAgent, RecordedRun
from tests.support.channels import (
    FakeChannelTentacle,
    FakeOctomate,
    RecordingInk,
    RecordingStatusFeeler,
    RecordingTimelineFeeler,
)
from tests.support.invocations import volume_for
from tests.support.managers import (
    FakeActionManager,
    FakeConversation,
    FakeConversationManager,
    FakeDeferredBatch,
    FakePresentedBatch,
    FakeThreadManager,
    FakeUserManager,
    RecordingWorkspaceManager,
    a_conversation_manager,
    a_project,
    a_registry,
    a_thread_manager,
    a_workspace_manager,
    an_invocation_manager,
)
from tests.support.nerve import drawing, unwired
from tests.support.scenarios import text_part_events
from tests.support.users import a_user, an_owned_profile

FAKE_CONTEXT = cast(RunContext[None], None)


async def _run(
    entry: Awake | Route | React | ResumeDeferred,
    *,
    state: ReflexState,
    deps: ReflexDeps,
    ensure_thread: bool = True,
) -> ReflexGraphResult:
    """Run the reflex nodes from `entry` on a kick's stream, each channel drawing
    what it publishes. Driven runs enter at `Awake`, native streams at `React`;
    tests can enter intermediate nodes to exercise a stretch on its own."""
    if (
        ensure_thread
        and state.thread is None
        and state.source_target is not None
        and state.source_target.address is not None
    ):
        state.thread = await deps.thread_manager.ensure(state.source_target.address)
    # One host, as in production: a channel marks the rows and presents the
    # batches the graph recorded through the managers it recorded them on.
    host = FakeOctomate()
    host.files = deps.files
    host.gateway = deps.gateway
    host.threads = deps.thread_manager
    host.workspaces = deps.workspaces
    host.deferred_actions = deps.action_manager
    for agent in deps.agents.values():
        if isinstance(agent, FakeAgent):
            agent.octomate = host
            agent.adopt(host.workspaces)
            deps.invocations.register(agent)
            agent.deps = replace(agent.deps, conversations=deps.conversation_manager)
    state.preferences = await deps.invocations.prepare(None, deps.agents, {})
    for channel in deps.channels.values():
        channel.octomate = host
        channel.managers = host.managers
        timeline = channel.feelers.timeline
        if isinstance(timeline, RecordingTimelineFeeler):
            timeline = timeline.inner
        if isinstance(timeline, DefaultTimelineFeeler):
            timeline.deferred_actions = host.deferred_actions
            timeline.files = host.files
            timeline.workspaces = host.workspaces
    origin = state.source_target.address if state.source_target else None
    async with (
        drawing(*deps.channels.values()),
        host.nerves.events.publish(origin) as impulses,
    ):
        if isinstance(entry, Awake):
            state.thread = await entry.admit(deps, state)
        return await build_reflex_graph(type(entry)).run(
            inputs=entry, state=state, deps=replace(deps, impulses=impulses)
        )


def _channel(*, stream: bool = True) -> FakeChannelTentacle:
    return FakeChannelTentacle(
        config=ChannelConfig(
            type="fake",
            stream=ChannelStreamConfig(enabled=stream),
            agents=["other"],
        )
    )


def _key(thread_id: str = "") -> ChannelAddress:
    return ChannelAddress(
        channel_tentacle_id="im",
        # A thread id makes it a thread, which is how both chromos read one back:
        # a surface carrying one ends, and only a chat that does not is a chat room.
        chat_type="thread" if thread_id else "dm",
        chat_id="alice",
        user_id="alice",
        channel_thread_id=thread_id,
    )


def _source_target(address: ChannelAddress) -> ResponseTarget:
    return ResponseTarget(
        channel_id="im",
        address=address,
        thread_strategy="flat_thread",
        mode="main",
    )


def _thread(address: ChannelAddress) -> Thread:
    key = ThreadKey.model_validate(address)
    return Thread(
        channel_tentacle_id=key.channel_tentacle_id,
        chat_type=key.chat_type,
        chat_id=key.chat_id,
        channel_thread_id=key.channel_thread_id,
        kind=key.chat_type,
    )


def _state(
    address: ChannelAddress,
    *,
    user_prompt: str | None = "hi",
    thread: Thread | None = None,
) -> ReflexState:
    return ReflexState(
        user_profile=an_owned_profile(
            channel_tentacle_id=address.channel_tentacle_id,
            channel_user_id=address.user_id,
        ),
        source_target=_source_target(address),
        continuation_prompt=user_prompt,
        thread=thread or _thread(address),
    )


def _deps(
    *,
    conversations: FakeConversationManager,
    channels: dict[str, FakeChannelTentacle],
    agent: FakeAgent,
    action_manager: FakeActionManager | None = None,
    workspaces: WorkspaceManager | None = None,
    gateway: GatewayManager | None = None,
    threads: FakeThreadManager | None = None,
) -> ReflexDeps:
    workspaces = workspaces if workspaces is not None else RecordingWorkspaceManager()
    users = FakeUserManager()
    threads = threads or FakeThreadManager(users=users)
    return ReflexDeps(
        tentacles={
            **channels,
            "inkling": agent,
            "other": agent,
            agent.id: agent,
        },
        action_manager=cast(
            DeferredActionManager, action_manager or FakeActionManager()
        ),
        conversation_manager=conversations,
        files=threads.files,
        gateway=gateway or GatewayManager(),
        invocations=an_invocation_manager(users, workspaces),
        projects=workspaces.projects,
        thread_manager=threads,
        users=users,
        workspaces=workspaces,
        impulses=unwired(),
    )


def _requests() -> DeferredToolRequests:
    return DeferredToolRequests(
        calls=[
            ToolCallPart(
                tool_name="ask_questions",
                args={"questions": [{"question": "What should I clarify?"}]},
                tool_call_id="call_question",
            )
        ]
    )


def _deferred_results() -> DeferredToolResults:
    results = DeferredToolResults()
    results.calls["call_question"] = ["please answer directly"]
    return results


def _summon(
    agent_id: str = "other",
    effort: ThinkingEffort | None = None,
) -> SummonDecision:
    return SummonDecision(
        action="summon",
        agent_id=agent_id,
        model="test",
        effort=effort,
        reason="needs work",
        hint="Working on it",
        brief="Please debug this in reception.",
    )


def _summon_deps(
    im: FakeChannelTentacle,
    entry: FakeAgent,
    second: FakeAgent,
    far: FakeChannelTentacle | None = None,
) -> ReflexDeps:
    users = FakeUserManager()
    if far is not None:
        users.profiles[(far.id, "ou_alice")] = an_owned_profile(
            channel_tentacle_id=far.id, channel_user_id="ou_alice"
        )
    workspaces = RecordingWorkspaceManager()
    threads = FakeThreadManager(users=users)
    return ReflexDeps(
        tentacles={
            **({"im": im} if far is None else {"im": im, "far": far}),
            entry.id: entry,
            second.id: second,
        },
        action_manager=cast(DeferredActionManager, FakeActionManager()),
        conversation_manager=FakeConversationManager(),
        files=threads.files,
        gateway=GatewayManager(),
        invocations=an_invocation_manager(users, workspaces),
        projects=workspaces.projects,
        thread_manager=threads,
        users=users,
        workspaces=workspaces,
        impulses=unwired(),
    )


def _two_reception_config(*, stream: bool) -> ChannelConfig:
    return ChannelConfig(
        type="fake",
        stream=ChannelStreamConfig(enabled=stream),
        agents=[
            "other",
            "second",
        ],
    )


def _recorded_session(run: RecordedRun) -> OctomateSession:
    assert run.session is not None
    assert not run.capabilities
    return run.session


def test_available_routes_skip_disconnected_reception_agents() -> None:
    channel = FakeChannelTentacle(
        id="chan1",
        config=ChannelConfig(
            type="fake",
            agents=[
                "claude",
                "other",
            ],
        ),
    )
    other = FakeAgent(
        id="other",
        injected_models={"test": "fake-model"},
        metadata={"test": ModelMeta(description="fake agent")},
    )
    workspaces = RecordingWorkspaceManager()
    users = FakeUserManager()
    threads = FakeThreadManager()
    deps = ReflexDeps(
        tentacles={"chan1": channel, "other": other},
        action_manager=cast(DeferredActionManager, FakeActionManager()),
        conversation_manager=FakeConversationManager(),
        files=threads.files,
        gateway=GatewayManager(),
        invocations=an_invocation_manager(users, workspaces),
        projects=workspaces.projects,
        thread_manager=threads,
        users=users,
        workspaces=workspaces,
        impulses=unwired(),
    )

    routes = deps.gateway.available_routes(deps.channels, deps.agents)["chan1"]

    assert [(route.agent_id, route.model) for route in routes] == [("other", "test")]
    assert deps.gateway.available_routes(deps.channels, deps.agents)["chan1"] == routes


def test_agent_routes_evict_models_the_agent_does_not_serve() -> None:
    served = ModelMeta(description="fake agent")
    agent = FakeAgent(
        injected_models={"test": "fake-model"},
        metadata={"test": served, "haiku": ModelMeta(description="phantom")},
    )

    assert agent.routes(agent.catalog) == [
        AgentRoute(agent_id="inkling", model="test", meta=served)
    ]


async def test_prepared_routes_keep_the_validated_catalog_until_the_next_turn() -> None:
    app = Octomate()
    agent = app.connect(FakeAgent(injected_models={"test": "test"}))
    first = await app.invocations.prepare(None, app.agents, {})
    original = agent.catalog
    updated = ModelCatalog({"test": ModelMeta(efforts=("high",))})
    app.providers.register_models(agent.id, updated)
    second = await app.invocations.prepare(None, app.agents, {})

    assert first.catalogs[agent.id] is original
    assert second.catalogs[agent.id] is updated

    app.providers.register_models(agent.id, ModelCatalog({"other": ModelMeta()}))
    stale = await app.invocations.prepare(None, app.agents, {})
    assert isinstance(stale.agents[agent.id], str)
    assert not stale.catalogs[agent.id].models


def test_replacing_provider_models_refreshes_routes_and_efforts() -> None:
    agent = FakeAgent(injected_models={}, metadata={})
    assert agent.routes(agent.catalog) == []
    assert agent.catalog.default_model is None
    claim = ModelMeta("First catalog", efforts=("low",))
    agent.deps.providers.register_models(
        agent.id,
        ModelCatalog({"provider:future": claim}, default_model="provider:future"),
    )
    assert agent.catalog.default_model == "provider:future"
    routes = agent.routes(agent.catalog)
    assert len(routes) == 1
    assert routes[0].meta is claim

    updated = ModelMeta("Updated capabilities", efforts=("high",))
    agent.deps.providers.register_models(
        agent.id,
        ModelCatalog({"provider:future": updated}),
    )
    assert agent.catalog.default_model is None
    assert routes[0].meta is claim
    assert agent.routes(agent.catalog)[0].meta is updated
    assert agent.routes(agent.catalog)[0].meta.efforts == ("high",)


async def test_agent_lifecycle_clears_routes_on_exit_and_prepares_them_on_entry() -> (
    None
):
    claim = ModelMeta("Test agent", efforts=("high",))
    agent = FakeAgent(
        injected_models={"test": "fake-model"},
        metadata={"test": claim},
        octomate=Octomate(),
    )
    assert agent.routes(agent.catalog)[0].meta is claim

    with pytest.raises(RuntimeError, match="failed turn"):
        async with agent:
            raise RuntimeError("failed turn")
    assert agent.routes(agent.catalog) == []

    async with agent as entered:
        assert entered is agent
        assert agent.routes(agent.catalog)[0].meta is claim
    assert agent.routes(agent.catalog) == []


def test_available_routes_are_the_exposed_agents_own_routes() -> None:
    # All served models are available, even without metadata. Duplicate bindings
    # do not duplicate an agent's catalog.
    pro_claim = ModelMeta(description="deep work", efforts=("high",))
    channel = FakeChannelTentacle(
        id="chan1",
        config=ChannelConfig(
            type="fake",
            agents=[
                "other",
                "second",
                "second",
                "third",
            ],
        ),
    )
    other = FakeAgent(
        id="other",
        injected_models={"test": "fake-model"},
        metadata={"test": ModelMeta(description="fake agent")},
    )
    second = FakeAgent(
        id="second",
        injected_models={
            "test": "fake-model",
            "deepseek:deepseek-v4-pro": "fake-model",
        },
        metadata={
            "test": ModelMeta(description="fake agent"),
            "deepseek:deepseek-v4-pro": pro_claim,
        },
    )
    third = FakeAgent(id="third", injected_models={"test": "fake-model"}, metadata={})
    workspaces = RecordingWorkspaceManager()
    users = FakeUserManager()
    threads = FakeThreadManager()
    deps = ReflexDeps(
        tentacles={"chan1": channel, "other": other, "second": second, "third": third},
        action_manager=cast(DeferredActionManager, FakeActionManager()),
        conversation_manager=FakeConversationManager(),
        files=threads.files,
        gateway=GatewayManager(),
        invocations=an_invocation_manager(users, workspaces),
        projects=workspaces.projects,
        thread_manager=threads,
        users=users,
        workspaces=workspaces,
        impulses=unwired(),
    )

    routes = deps.gateway.available_routes(deps.channels, deps.agents)["chan1"]

    assert [(route.agent_id, route.model) for route in routes] == [
        ("other", "test"),
        ("second", "test"),
        ("second", "deepseek:deepseek-v4-pro"),
        ("third", "test"),
    ]
    assert routes[2].meta == pro_claim
    assert routes[3].meta.efforts == ()


def test_resolve_agent_honors_a_served_model_off_the_channel_list() -> None:
    # A summoned model is selected from the catalog; resolve must not snap it back to the
    # channel's entry model when the agent serves the requested one.
    channel = FakeChannelTentacle(
        id="chan1",
        config=ChannelConfig(
            type="fake",
            agents=["other"],
        ),
    )
    other = FakeAgent(id="other")
    workspaces = RecordingWorkspaceManager()
    users = FakeUserManager()
    threads = FakeThreadManager()
    deps = ReflexDeps(
        tentacles={"chan1": channel, "other": other},
        action_manager=cast(DeferredActionManager, FakeActionManager()),
        conversation_manager=FakeConversationManager(),
        files=threads.files,
        gateway=GatewayManager(),
        invocations=an_invocation_manager(users, workspaces),
        projects=workspaces.projects,
        thread_manager=threads,
        users=users,
        workspaces=workspaces,
        impulses=unwired(),
    )

    resolved = deps.resolve_agent("chan1", "other", "deepseek:deepseek-v4-pro")

    assert (resolved.agent, resolved.model) == ("other", "deepseek:deepseek-v4-pro")


@pytest.mark.parametrize(
    ("models", "selection", "expected"),
    [
        (["first:future"], "future", "first:future"),
        (["first:future", "second:future"], "future", None),
        (["first:future"], "second:future", None),
        (["first:future"], "missing", None),
        (["future"], "", None),
    ],
)
def test_saved_native_model_names_require_an_exact_unambiguous_match(
    models: list[str],
    selection: str,
    expected: str | None,
) -> None:
    agent = FakeAgent(id="other", injected_models=dict.fromkeys(models, "fake-model"))
    deps = _deps(
        agent=agent,
        channels={"im": _channel()},
        conversations=FakeConversationManager(),
    )

    if expected is None:
        with pytest.raises(ValueError, match="does not serve model"):
            deps.resolve_agent("im", "other", selection)
    else:
        assert deps.resolve_agent("im", "other", selection).model == expected


async def test_route_runs_entry_agent_directly() -> None:
    # No triage screen: Route dispatches a fresh message straight to the channel's
    # default agent, which answers in one reception run.
    address = _key()
    agent = FakeAgent(id="other", reception_output="hello")
    conversations = FakeConversationManager()
    im = _channel()

    result = await _run(
        Route(),
        state=_state(address, user_prompt="hi"),
        deps=_deps(conversations=conversations, channels={"im": im}, agent=agent),
    )

    assert isinstance(result, ReflexResult)
    assert result.result is not None
    assert result.result.output == "hello"
    assert [turn.run_name for turn in agent.turns] == ["react"]
    assert im.consumed[0][0] == address
    assert im.sent[-1][2][0]["text"] == "hello"


@pytest.mark.parametrize("allowed", [True, False])
async def test_explicit_agent_overrides_thread_owner_within_channel_routes(
    allowed: bool,
) -> None:
    address = _key("thread")
    threads = FakeThreadManager()
    thread = await threads.ensure(address)
    await threads.record_handoff(thread, to_agent_tentacle_id="previous")
    conversations = FakeConversationManager()
    agent = FakeAgent(id="other", reception_output="selected")
    im = FakeChannelTentacle(
        config=ChannelConfig(
            type="fake", agents=["previous", "other"] if allowed else ["previous"]
        )
    )
    state = _state(address, thread=thread)
    deps = _deps(
        conversations=conversations, channels={"im": im}, agent=agent, threads=threads
    )

    if not allowed:
        with pytest.raises(ValueError, match="not bound to channel"):
            await _run(Route(agent_id="other"), state=state, deps=deps)
        assert agent.turns == []
        return

    result = await _run(Route(agent_id="other"), state=state, deps=deps)
    assert isinstance(result, ReflexResult)
    assert result.result is not None
    assert result.result.output == "selected"
    conversation = await conversations.ensure(thread.id, agent_tentacle_id="other")
    assert agent.turns[0].conversation_id == conversation.id
    assert state.conversation_id == conversation.id
    assert [handoff.to_agent_tentacle_id for handoff in thread.handoffs] == ["previous"]


async def test_a_streamed_reply_is_recorded_with_the_id_it_was_rendered_as() -> None:
    """Only the timeline that rendered a streamed reply knows the platform id it got,
    and the reply's row needs it, as a reply that was sent whole already has."""
    address = _key()
    agent = FakeAgent(id="other", reception_output="hello")
    threads = FakeThreadManager()
    im = _channel()

    await _run(
        Route(),
        state=_state(address, user_prompt="hi"),
        deps=_deps(
            conversations=FakeConversationManager(),
            channels={"im": im},
            agent=agent,
            threads=threads,
        ),
    )

    [(_, rendered)] = im.consumed
    [reply] = [
        message for message in threads.outbounds if message.message_text == "hello"
    ]
    assert rendered is not None
    assert reply.platform_message_id == rendered


@pytest.mark.parametrize("stream", [True, False])
async def test_reply_target_and_quote_survive_final_output(stream: bool) -> None:
    segments = [
        ReplySegment(data={"id": "question", "content": "Earlier question"}),
        MarkdownSegment(data={"text": "The answer"}),
    ]
    agent = FakeAgent(
        id="other",
        reception_output="" if stream else segments,
        reception_script=[
            *(ResultSegmentEvent(segment=segment) for segment in segments),
            AgentRunResultEvent(AgentRunResult[ChannelOutput](segments)),
        ],
    )
    threads = FakeThreadManager()
    im = _channel(stream=stream)

    await _run(
        Route(),
        state=_state(_key(), user_prompt="hi"),
        deps=_deps(
            conversations=FakeConversationManager(),
            channels={"im": im},
            agent=agent,
            threads=threads,
        ),
    )

    [reply] = threads.outbounds
    assert reply.reply_id == "question"
    assert reply.segments == segments
    assert reply.message_text == "The answer"
    assert im.sent[-1][3] == "question"


@pytest.mark.parametrize("absolute", [False, True])
async def test_reply_files_are_bound_before_streaming_and_recording(
    absolute: bool,
) -> None:
    state = _state(_key())
    threads = FakeThreadManager()
    workspaces = RecordingWorkspaceManager()
    assert state.thread is not None
    assert state.user_profile.user_id is not None
    volume = await workspaces.volumes.tree(state.user_profile.user_id, state.thread.id)
    reference = HabitatFileData(
        thread_id=state.thread.id,
        volume_id=volume.id,
        relative_path=PurePosixPath("result.txt"),
    )
    async with volume() as root:
        path = root / "result.txt"
        path.write_text("result")
        reported = FileSegment(data=FileData(file=str(path) if absolute else path.name))
        streamed = ResultSegmentEvent(segment=reported)
        segments = [
            reported,
            FileSegment(data=reference),
            FileSegment(data=FileData(file="../other.txt")),
            FileSegment(data=FileData(file="missing.txt")),
            TextSegment(data={"text": "done"}),
        ]
        agent = FakeAgent(
            id="other",
            reception_script=[
                streamed,
                AgentRunResultEvent(AgentRunResult[ChannelOutput](segments)),
            ],
        )
        result = await _run(
            Route(),
            state=state,
            deps=_deps(
                conversations=FakeConversationManager(),
                channels={"im": _channel()},
                agent=agent,
                threads=threads,
                workspaces=workspaces,
            ),
        )
    [reply] = threads.outbounds
    assert streamed.segment == FileSegment(data=reference)
    assert reply.segments == [
        streamed.segment,
        *[TextSegment(data={"text": "[file unavailable]"}) for _ in range(3)],
        segments[-1],
    ]
    assert isinstance(result, ReflexResult)
    assert result.result is not None
    assert result.result.output == reply.segments
    assert isinstance(reported.data, FileData)
    assert str(root) not in reply.raw


async def test_route_entry_run_claims_no_ownership() -> None:
    address = _key()
    agent = FakeAgent(id="other", reception_output="hello")
    thread = _thread(address)
    conversations = FakeConversationManager()
    im = _channel()

    await _run(
        Route(),
        state=_state(address, user_prompt="hi", thread=thread),
        deps=_deps(conversations=conversations, channels={"im": im}, agent=agent),
    )

    assert list(thread.handoffs) == []


@pytest.mark.parametrize("failed", [False, True])
async def test_habitat_preparation_status_arrives_before_the_agent_runs(
    monkeypatch: pytest.MonkeyPatch, failed: bool
) -> None:
    address = _key()
    target = _source_target(address)
    agent = FakeAgent(id="other", reception_output="done")
    release = asyncio.Event()
    statuses: asyncio.Queue[str] = asyncio.Queue()

    async def prepare(habitat: NativeHabitat, *volumes: Volume) -> None:
        await release.wait()
        if failed:
            raise RuntimeError("habitat preparation failed")

    async def present(
        feeler: RecordingStatusFeeler, address: ChannelAddress, text: str
    ) -> None:
        statuses.put_nowait(text)

    monkeypatch.setattr(NativeHabitat, "prepare", prepare)
    monkeypatch.setattr(RecordingStatusFeeler, "present", present)
    task = asyncio.create_task(
        _run(
            React(),
            state=ReflexState(
                user_profile=an_owned_profile(
                    channel_tentacle_id="im", channel_user_id="alice"
                ),
                source_target=target,
                target=target,
                decision=_summon(),
                thread=_thread(address),
            ),
            deps=_deps(
                conversations=FakeConversationManager(),
                channels={"im": _channel()},
                agent=agent,
            ),
        )
    )
    try:
        async with asyncio.timeout(1):
            while await statuses.get() != "Preparing habitat…":
                pass
        assert not task.done()
        assert not agent.turns
        release.set()
        if failed:
            with pytest.raises(RuntimeError, match="habitat preparation failed"):
                await task
        else:
            await task
        remaining = [statuses.get_nowait() for _ in range(statuses.qsize())]
        assert remaining[-1] == ""
        if not failed:
            assert "Working on it…" in remaining
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_reception_registers_gateway_session() -> None:
    address = _key()
    agent = FakeAgent(id="other", reception_output="done")
    conversations = FakeConversationManager()
    im = FakeChannelTentacle(
        config=ChannelConfig(
            type="fake",
            stream=ChannelStreamConfig(enabled=False),
            agents=["other"],
        )
    )
    target = _source_target(address)

    await _run(
        React(),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
            source_target=target,
            target=target,
            decision=_summon(),
            thread=_thread(address),
        ),
        deps=_deps(conversations=conversations, channels={"im": im}, agent=agent),
    )

    gate = _recorded_session(agent.turns[0])
    inspect_tool = gate.inspect
    routes = await inspect_tool("routes")
    places = await inspect_tool("destinations")
    assert routes == []
    # One list for every spell: this run is a DM, so `dm` is not among them — it is
    # already where it would go — and nothing links this asker to another channel.
    assert places == [address]


async def test_non_stream_reception_presents_only_the_final_output() -> None:
    address = _key()
    agent = FakeAgent(id="other", reception_output="done")
    conversations = FakeConversationManager()
    im = FakeChannelTentacle(
        config=ChannelConfig(
            type="fake",
            stream=ChannelStreamConfig(enabled=False),
            agents=["other"],
        )
    )
    target = _source_target(address)

    await _run(
        React(),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
            source_target=target,
            target=target,
            decision=_summon(),
            thread=_thread(address),
        ),
        deps=_deps(conversations=conversations, channels={"im": im}, agent=agent),
    )

    assert len(agent.turns) == 1
    assert im.consumed == []
    assert im.sent[-1][2][0]["text"] == "done"


async def test_react_mounts_a_commissioning_gate_in_a_thread() -> None:
    address = _key("t1")
    agent = FakeAgent(id="other", reception_output="done")
    conversations = FakeConversationManager()
    im = FakeChannelTentacle(
        config=ChannelConfig(
            type="fake",
            stream=ChannelStreamConfig(enabled=False),
            agents=["other"],
        )
    )
    target = _source_target(address)
    thread = _thread(address)

    await _run(
        React(),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
            source_target=target,
            target=target,
            decision=_summon(),
            thread=thread,
        ),
        deps=_deps(conversations=conversations, channels={"im": im}, agent=agent),
    )

    gate = _recorded_session(agent.turns[0])
    assert gate.agents is not None
    assert gate.thread_id == thread.id
    assert gate.conversation_address == address
    assert gate.conversation_id is not None


async def test_a_turn_requires_an_owning_thread() -> None:
    # A turn without an owning thread must fail before running.
    address = _key()
    agent = FakeAgent(id="other", reception_output="done")
    host = RecordingWorkspaceManager()
    im = FakeChannelTentacle(
        config=ChannelConfig(
            type="fake",
            stream=ChannelStreamConfig(enabled=False),
            agents=["other"],
        )
    )
    target = _source_target(address)

    with pytest.raises(ValueError, match="requires a thread"):
        await _run(
            React(),
            state=ReflexState(
                user_profile=an_owned_profile(
                    channel_tentacle_id="im", channel_user_id="alice"
                ),
                source_target=target,
                target=target,
                decision=_summon(),
            ),
            deps=_deps(
                conversations=FakeConversationManager(),
                channels={"im": im},
                agent=agent,
                workspaces=host,
            ),
            ensure_thread=False,
        )


async def test_react_keys_the_octomate_session_by_the_turns_conversation() -> None:
    """React ensures the same (thread, agent) conversation the run resolves, so an
    external runtime's tool call finds this turn's session by the conversation id
    it already knows — and nothing stays registered once the turn ends."""
    address = _key()
    agent = FakeAgent(id="other", reception_output="done")
    conversations = FakeConversationManager()
    im = FakeChannelTentacle(config=_two_reception_config(stream=False))
    registry = GatewayManager()
    thread = _thread(address)
    target = _source_target(address)

    await _run(
        React(),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
            source_target=target,
            target=target,
            decision=_summon(),
            thread=thread,
        ),
        deps=_deps(
            conversations=conversations,
            channels={"im": im},
            agent=agent,
            gateway=registry,
        ),
    )

    gate = _recorded_session(agent.turns[0])
    conversation = await conversations.ensure(thread.id, agent_tentacle_id="other")
    assert gate.conversation_id == conversation.id
    assert registry.sessions == {}


@dataclass
class SlowAgent(FakeAgent):
    """A fake that takes its time, so two turns of one conversation can overlap."""

    delay: float = 0.1

    async def reception(
        self,
        conversation_address: ChannelAddress,
        *,
        deferred_tool_results: DeferredToolResults | None,
        deferred_suspender: DeferredSuspender | None,
        session: OctomateSession | None,
    ) -> AsyncGenerator[ReactStreamEvent[ChannelOutput]]:
        await asyncio.sleep(self.delay)
        async for event in super().reception(
            conversation_address,
            deferred_tool_results=deferred_tool_results,
            deferred_suspender=deferred_suspender,
            session=session,
        ):
            yield event


@pytest.mark.parametrize("gateway", [True, False])
async def test_a_second_turn_racing_a_live_conversation_fails_before_it_starts(
    gateway: bool,
) -> None:
    """Nothing serialises two turns of one conversation, so the registry refuses
    the second at the door: the first arrival keeps its session, the second run
    raises before anything is presented, and the slot frees when the first ends."""
    address = _key()
    agent = SlowAgent(id="other", reception_output="done")
    agent.config.gateway = gateway
    conversations = FakeConversationManager()
    im = FakeChannelTentacle(config=_two_reception_config(stream=False))
    registry = GatewayManager()
    thread = _thread(address)
    target = _source_target(address)

    def turn() -> ReflexState:
        return ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
            source_target=target,
            target=target,
            decision=_summon(),
            thread=thread,
        )

    deps = _deps(
        conversations=conversations,
        channels={"im": im},
        agent=agent,
        gateway=registry,
    )
    first, second = await asyncio.gather(
        _run(React(), state=turn(), deps=deps),
        _run(React(), state=turn(), deps=deps),
        return_exceptions=True,
    )

    assert not isinstance(first, BaseException)
    assert isinstance(second, RuntimeError)
    assert "already has a turn at the gateway" in str(second)
    # Only the first arrival ever ran, and nothing outlives its turn.
    assert len(agent.turns) == 1
    assert registry.sessions == {}


async def test_an_agent_with_gateway_off_mounts_none_on_any_channel() -> None:
    """Availability is the agent's own: with its flag off, no turn of it on any
    channel mounts a gateway capability."""
    address = _key()
    agent = FakeAgent(id="other", reception_output="done")
    agent.config.gateway = False
    conversations = FakeConversationManager()
    im = FakeChannelTentacle(config=_two_reception_config(stream=False))
    target = _source_target(address)

    await _run(
        React(),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
            source_target=target,
            target=target,
            decision=_summon(),
            thread=_thread(address),
        ),
        deps=_deps(conversations=conversations, channels={"im": im}, agent=agent),
    )

    assert agent.turns[0].session is None


@pytest.mark.parametrize(
    ("source", "error"),
    [(None, "source thread address"), (_key("missing"), "thread is unavailable")],
)
async def test_react_requires_the_source_thread_for_opening_messages(
    source: ChannelAddress | None, error: str
) -> None:
    address = _key()
    agent = FakeAgent(id="other")
    state = _state(address)
    state.target = state.source_target
    state.decision = _summon()
    state.source_thread_address = source
    state.source_thread_message_ids = [uuid7()]
    deps = _deps(
        conversations=FakeConversationManager(),
        channels={"im": _channel()},
        agent=agent,
    )
    with pytest.raises(ValueError, match=error):
        await _run(React(), state=state, deps=deps)
    assert not agent.turns


async def test_react_passes_the_decision_effort_to_the_run() -> None:
    address = _key()
    agent = FakeAgent(id="other", reception_output="done")
    conversations = FakeConversationManager()
    im = FakeChannelTentacle(
        config=ChannelConfig(
            type="fake",
            stream=ChannelStreamConfig(enabled=False),
            agents=["other"],
        )
    )
    target = _source_target(address)

    await _run(
        React(),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
            source_target=target,
            target=target,
            decision=_summon(effort="high"),
            thread=_thread(address),
        ),
        deps=_deps(conversations=conversations, channels={"im": im}, agent=agent),
    )

    assert agent.turns[0].effort == "high"


@pytest.mark.parametrize("effort", [None, "high"])
async def test_react_resolves_conversation_and_explicit_effort(
    effort: ThinkingEffort | None,
) -> None:
    address = _key()
    thread = _thread(address)
    agent = FakeAgent(id="other", reception_output="done")
    conversations = FakeConversationManager()
    stored = await conversations.ensure(thread.id, agent_tentacle_id="other")
    stored.effort = "low"
    im = FakeChannelTentacle(
        config=ChannelConfig(
            type="fake",
            stream=ChannelStreamConfig(enabled=False),
            agents=["other"],
        )
    )
    target = _source_target(address)

    await _run(
        React(),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
            source_target=target,
            target=target,
            decision=_summon(effort=effort),
            thread=thread,
        ),
        deps=_deps(conversations=conversations, channels={"im": im}, agent=agent),
    )

    assert agent.turns[0].effort == (effort or "low")


async def test_react_rejects_saved_effort_unsupported_by_current_model() -> None:
    address = _key()
    thread = _thread(address)
    agent = FakeAgent(
        id="other",
        metadata={"test": ModelMeta(description="Current model", efforts=("low",))},
    )
    conversations = FakeConversationManager()
    stored = await conversations.ensure(thread.id, agent_tentacle_id=agent.id)
    stored.effort = "high"
    target = _source_target(address)
    with pytest.raises(ValueError, match="does not take effort 'high'"):
        await _run(
            React(),
            state=ReflexState(
                user_profile=an_owned_profile(
                    channel_tentacle_id="im", channel_user_id="alice"
                ),
                source_target=target,
                target=target,
                decision=_summon(),
                thread=thread,
            ),
            deps=_deps(
                conversations=conversations,
                channels={"im": _channel()},
                agent=agent,
            ),
        )
    assert not agent.turns


async def test_reception_allow_here_false_on_group_main() -> None:
    # A group main channel refuses `summon here` (Case 1): the mounted gate is built
    # with allow_here=False so the model is steered to a thread.
    address = ChannelAddress(
        channel_tentacle_id="im",
        chat_type="group",
        chat_id="team",
        user_id="alice",
        channel_thread_id=None,
    )
    agent = FakeAgent(id="other", reception_output="done")
    conversations = FakeConversationManager()
    im = FakeChannelTentacle(
        config=ChannelConfig(
            type="fake",
            stream=ChannelStreamConfig(enabled=False),
            agents=["other"],
        )
    )
    target = ResponseTarget(
        channel_id="im", address=address, thread_strategy="flat_thread", mode="main"
    )

    await _run(
        React(),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
            source_target=target,
            target=target,
            decision=_summon(),
            thread=_thread(address),
        ),
        deps=_deps(conversations=conversations, channels={"im": im}, agent=agent),
    )

    assert _recorded_session(agent.turns[0]).allow_here is False


async def test_summon_here_takes_over_current_conversation() -> None:
    # A `here` summon materializes no new surface: the summoned agent runs in the
    # current conversation (Summon's here branch).
    address = _key()
    entry = FakeAgent(
        id="other",
        reception_summon=_summon(agent_id="second"),
    )
    second = FakeAgent(id="second", reception_output="took over")
    im = FakeChannelTentacle(config=_two_reception_config(stream=False))
    target = _source_target(address)

    result = await _run(
        React(),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
            source_target=target,
            target=target,
            decision=_summon(),
            thread=_thread(address),
        ),
        deps=_summon_deps(im, entry, second),
    )

    assert isinstance(result, ReflexResult)
    assert im.sub_threads == []
    assert second.turns[0].address == address
    # Taken over where it was: the summon names this same thread.
    assert im.presented == [
        (address, GatewayEvent(action="summon", destination=address))
    ]


async def test_a_handoff_row_names_the_turn_it_came_from() -> None:
    """The receiver's grant: the row a summon records points back at the
    conversation the deciding turn ran in, that run, and its last message — the
    handles the receiver's history tools read the source through."""
    address = _key()
    thread = _thread(address)
    entry = FakeAgent(
        id="other",
        reception_summon=_summon(agent_id="second"),
    )
    second = FakeAgent(id="second", reception_output="took over")
    im = FakeChannelTentacle(config=_two_reception_config(stream=False))
    conversations = FakeConversationManager()
    earlier = ModelRequest(
        parts=[UserPromptPart(content="please debug")], run_id="run-1"
    )
    source = FakeConversation(
        thread_id=thread.id, agent_tentacle_id="other", messages=[earlier]
    )
    conversations.store[(thread.id, "other", "")] = source
    threads = FakeThreadManager()
    # Registered, so the here-landing resolves to this thread and not a fresh row.
    threads.threads_by_key[ThreadKey.model_validate(address)] = thread
    target = _source_target(address)

    workspaces = RecordingWorkspaceManager()
    users = FakeUserManager()
    await _run(
        React(),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
            source_target=target,
            target=target,
            decision=_summon(),
            thread=thread,
        ),
        deps=ReflexDeps(
            tentacles={"im": im, "other": entry, "second": second},
            action_manager=cast(DeferredActionManager, FakeActionManager()),
            conversation_manager=conversations,
            files=threads.files,
            gateway=GatewayManager(),
            invocations=an_invocation_manager(users, workspaces),
            projects=workspaces.projects,
            thread_manager=threads,
            users=users,
            workspaces=workspaces,
            impulses=unwired(),
        ),
    )

    [handoff] = threads.handoffs
    assert handoff.source_agent_tentacle_id == "other"
    assert handoff.source_conversation_id == source.id
    assert handoff.source_run_id == "run-1"
    assert handoff.source_model_message_id == earlier.id
    assert handoff.thread_id == thread.id
    assert threads.sub_threads == []
    receiver = await conversations.ensure(thread.id, agent_tentacle_id="second")
    assert (
        handoff.target_conversation_id == receiver.id == second.turns[0].conversation_id
    )


def _group_key(thread_id: str = "") -> ChannelAddress:
    return ChannelAddress(
        channel_tentacle_id="im",
        chat_type="group",
        chat_id="team",
        user_id="alice",
        channel_thread_id=thread_id,
        shared=True,
    )


def _private_key(thread_id: str = "") -> ChannelAddress:
    """A Slack assistant pane: a thread by type, readable by one person. `_key` is
    the DM around it — this is the surface whose privacy the type cannot state."""
    return ChannelAddress(
        channel_tentacle_id="im",
        chat_type="thread",
        chat_id="alice",
        user_id="alice",
        channel_thread_id=thread_id,
    )


async def _gate_for(
    address: ChannelAddress,
    channel: FakeChannelTentacle | None = None,
) -> OctomateSession:
    agent = FakeAgent(id="other", reception_output="done")
    im = channel or FakeChannelTentacle(config=_two_reception_config(stream=False))
    target = _source_target(address)
    await _run(
        React(),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
            source_target=target,
            target=target,
            decision=_summon(),
            thread=_thread(address),
        ),
        deps=_deps(
            conversations=FakeConversationManager(),
            channels={"im": im},
            agent=agent,
        ),
    )
    return _recorded_session(agent.turns[0])


async def test_scheme_is_reachable_only_from_a_group_with_an_asker() -> None:
    # The reason travels with the refusal, so the model is told which of the three
    # walls it hit. None of it reaches the tool schema — see test_gateway.
    assert (await _gate_for(_group_key())).private_blocked_by is None
    assert (await _gate_for(_group_key("in-thread"))).private_blocked_by is None

    # Already one-to-one with this person, thread inside it or not.
    assert (await _gate_for(_key())).private_blocked_by == "already_private"
    private = await _gate_for(_private_key("assistant"))
    assert private.private_blocked_by == "already_private"

    # Nobody in particular asked (a scheduled or awake run).
    anonymous = replace(_group_key(), user_id="")
    assert (await _gate_for(anonymous)).private_blocked_by == "no_user"

    class NoDmChannel(FakeChannelTentacle):
        surfaces: ClassVar[ChannelSurfaces] = ChannelSurfaces(sub_thread=True)

    without = NoDmChannel(config=_two_reception_config(stream=False))
    assert (await _gate_for(_group_key(), without)).private_blocked_by == "no_surface"


async def test_scheme_hands_the_brief_to_the_dms_own_owner() -> None:
    address = _group_key()
    entry = FakeAgent(
        id="other",
        reception_output="See you in your DMs!",
        reception_scheme=SchemeDecision(
            hint="Picking this up with you.",
            brief="Finish the migration write-up.",
            destination=ChannelAddress(
                channel_tentacle_id="im",
                chat_type="dm",
                chat_id="",
                user_id="alice",
            ),
        ),
    )
    second = FakeAgent(id="second", reception_output="on it")
    im = FakeChannelTentacle(config=_two_reception_config(stream=False))
    deps = _summon_deps(im, entry, second)
    threads = FakeThreadManager()
    # alice's DM already belongs to `second`; the group cannot change that.
    dm_thread = await threads.ensure(
        ChannelAddress(
            channel_tentacle_id="im",
            chat_type="dm",
            chat_id="alice",
            user_id="alice",
        )
    )
    await threads.record_handoff(dm_thread, to_agent_tentacle_id="second")
    deps.thread_manager = threads
    target = _source_target(address)

    result = await _run(
        React(),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
            source_target=target,
            target=target,
            decision=_summon(),
            thread=_thread(address),
        ),
        deps=deps,
    )

    assert isinstance(result, ReflexResult)
    [(where, scheme)] = im.presented
    assert where == address
    assert isinstance(scheme, GatewayEvent)
    assert scheme.action == "scheme"
    assert scheme.destination.chat_type == "dm"
    assert scheme.announcement is None
    assert im.opened_dms == ["alice"]
    # The DM's own owner picked it up, with the brief as its prompt.
    assert second.turns[0].prompt == "Finish the migration write-up."
    assert second.turns[0].address.chat_type == "dm"
    # The hint opened the far side, not the brief: a brief is written for whoever
    # answers, and a channel that can only be run inside a thread would otherwise
    # hang that thread off a prompt the person was never meant to read.
    assert im.dm_openers == ["Picking this up with you."]
    # The group gets the agent's own sign-off and nothing after it: `scheme` is an
    # ordinary tool call, so the run carries on and closes this out itself. Only the
    # group is read — the DM is on this same fake channel, and what lands there is
    # the receiving run.
    group = [sent[2][0]["text"] for sent in im.recording_ink.sent if sent[0] == "team"]
    assert group == ["See you in your DMs!"]


async def test_scheme_hands_to_the_channel_default_when_the_dm_is_unowned() -> None:
    address = _group_key()
    entry = FakeAgent(
        id="other",
        reception_scheme=SchemeDecision(
            hint="Picking this up with you.",
            brief="Do it.",
            destination=ChannelAddress(
                channel_tentacle_id="im",
                chat_type="dm",
                chat_id="",
                user_id="alice",
            ),
        ),
    )
    second = FakeAgent(id="second", reception_output="done")
    im = FakeChannelTentacle(config=_two_reception_config(stream=False))
    target = _source_target(address)

    result = await _run(
        React(),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
            source_target=target,
            target=target,
            decision=_summon(),
            thread=_thread(address),
        ),
        deps=_summon_deps(im, entry, second),
    )

    assert isinstance(result, ReflexResult)
    # No owner to defer to, so the channel's first configured agent takes it.
    assert entry.turns[-1].prompt == "Do it."
    assert entry.turns[-1].address.chat_type == "dm"


async def test_scheme_across_channels_hands_to_an_agent_that_runs_there(
    in_memory_engine: None,
) -> None:
    """`scheme` picks the receiver from the DM's own thread, resolved against the
    channel that DM is on. `im` does not run `second` at all, so a handoff resolved
    against the origin instead would land back on `im`'s own first agent — with the
    brief delivered somewhere nobody chose."""
    await a_user("luhui", profiles={"im": "alice", "far": "ou_alice"})
    users = UserManager()
    address = _group_key()
    entry = FakeAgent(
        id="other",
        reception_scheme=SchemeDecision(
            hint="Picking this up with you.",
            brief="Finish the migration write-up.",
            destination=ChannelAddress(
                channel_tentacle_id="far",
                chat_type="dm",
                chat_id="",
                user_id="ou_alice",
            ),
        ),
    )
    second = FakeAgent(id="second", reception_output="on it")
    im = _channel(stream=False)  # runs `other` only
    far = FakeChannelTentacle(
        id="far",
        config=ChannelConfig(type="fake", agents=["second"]),
    )
    deps = _summon_deps(im, entry, second, far)
    deps.thread_manager = FakeThreadManager(users=users)
    deps.users = users
    deps.invocations = an_invocation_manager(users, deps.workspaces)
    target = _source_target(address)

    result = await _run(
        React(),
        state=ReflexState(
            source_target=target,
            target=target,
            decision=_summon(),
            thread=_thread(address),
            user_profile=await users.ensure_profile(
                "im", UserProfile(channel_user_id="alice")
            ),
        ),
        deps=deps,
    )

    assert isinstance(result, ReflexResult)
    assert far.opened_dms == ["ou_alice"]
    assert [turn.prompt for turn in second.turns] == ["Finish the migration write-up."]
    assert second.turns[0].address.channel_tentacle_id == "far"


async def test_scheme_leaves_the_turn_in_place_when_no_dm_opens() -> None:
    address = _group_key()
    entry = FakeAgent(
        id="other",
        reception_scheme=SchemeDecision(
            hint="Picking this up with you.",
            brief="Do it.",
            destination=ChannelAddress(
                channel_tentacle_id="im",
                chat_type="dm",
                chat_id="",
                user_id="alice",
            ),
        ),
    )
    second = FakeAgent(id="second", reception_output="done")
    im = FakeChannelTentacle(
        ink=RecordingInk(dm_opens=False),
        config=_two_reception_config(stream=False),
    )
    target = _source_target(address)

    result = await _run(
        React(),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
            source_target=target,
            target=target,
            decision=_summon(),
            thread=_thread(address),
        ),
        deps=_summon_deps(im, entry, second),
    )

    # The platform refused at the moment of asking: nothing moved, nobody was handed
    # anything, and the origin agent's own reply already landed.
    assert isinstance(result, ReflexResult)
    assert im.opened_dms == ["alice"]
    assert result.target.address == address
    assert im.presented == []
    assert second.turns == []


async def test_a_native_scheme_signal_lands_in_their_dms_and_hands_off(
    in_memory_engine: None,
) -> None:
    """Awake meets a native session's scheme where React meets a driven one's: the
    direct messages open on the far channel, the handoff row says
    from=claude, and the brief is the far agent's prompt. The source uses the
    registered agent's address, without requiring an IM channel."""
    await a_user("luhui", profiles={"claude": "native", "far": "ou_alice"})
    users = UserManager()
    second = FakeAgent(id="second", reception_output="done")
    far = FakeChannelTentacle(
        id="far",
        config=ChannelConfig(
            type="fake",
            stream=ChannelStreamConfig(enabled=False),
            agents=["second"],
        ),
    )
    workspaces = RecordingWorkspaceManager()
    threads = FakeThreadManager(users=users)
    deps = ReflexDeps(
        tentacles={"far": far, "second": second, "claude": FakeAgent(id="claude")},
        action_manager=cast(DeferredActionManager, FakeActionManager()),
        conversation_manager=FakeConversationManager(),
        files=threads.files,
        gateway=GatewayManager(),
        invocations=an_invocation_manager(users, workspaces),
        projects=workspaces.projects,
        thread_manager=threads,
        users=users,
        workspaces=workspaces,
        impulses=unwired(),
    )
    profile = await users.profile("claude", "native")
    assert profile is not None
    assert profile.user_id is not None
    signal = NativeGatewaySignal(
        decision=SchemeDecision(
            hint="Working on it",
            brief="Please take this up over here.",
            destination=ChannelAddress(
                channel_tentacle_id="far",
                chat_type="dm",
                chat_id="",
                user_id="ou_alice",
            ),
        ),
        agent_id="claude",
        user_profile=profile,
        owner_id=profile.user_id,
        source=ChannelAddress(
            channel_tentacle_id="claude",
            chat_type="dm",
            chat_id="",
            user_id="native",
        ),
    )

    result = await _run(
        Awake(signal=signal),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
        ),
        deps=deps,
    )

    assert isinstance(result, ReflexResult)
    assert far.opened_dms == ["ou_alice"]
    landed = second.turns[0].address
    assert landed.channel_tentacle_id == "far"
    assert landed.chat_type == "dm"
    assert second.turns[0].prompt == "Please take this up over here."
    threads = deps.thread_manager
    assert isinstance(threads, FakeThreadManager)
    [handoff] = threads.handoffs
    assert handoff.source_agent_tentacle_id == "claude"
    assert handoff.to_agent_tentacle_id == "second"
    assert handoff.brief == "Please take this up over here."


@pytest.mark.parametrize("fork_supported", [False, True])
async def test_teleport_carries_the_history_across_to_a_far_sub_thread(
    in_memory_engine: None,
    fork_supported: bool,
) -> None:
    """The same agent, one channel over. A teleport takes its whole history with it,
    so the fork is what has to land there — not a fresh conversation."""
    address = _key()  # A DM: nobody else's words travel with this.
    entry = FakeAgent(
        id="other",
        reception_teleport="carrying on over there",
        reception_teleport_destination="far",
        reception_output="continued",
    )
    second = FakeAgent(id="second", reception_output="unused")
    im = _channel(stream=False)
    far = FakeChannelTentacle(
        id="far",
        config=ChannelConfig(type="fake", agents=["other"]),
    )
    target = _source_target(address)
    if not fork_supported:
        entry.ink = AcpInk()
    expected = (
        nullcontext()
        if fork_supported
        else pytest.raises(
            NotImplementedError, match="does not support session forking"
        )
    )
    deps = _summon_deps(im, entry, second, far)
    result: ReflexGraphResult | None = None
    with expected:
        result = await _run(
            React(),
            state=ReflexState(
                user_profile=an_owned_profile(
                    channel_tentacle_id="im", channel_user_id="alice"
                ),
                source_target=target,
                target=target,
                decision=_summon(),
                thread=await deps.thread_manager.ensure(address),
            ),
            deps=deps,
        )

    if not fork_supported:
        assert len(entry.turns) == 1
        # A move whose history never arrived is not announced where it left.
        assert not [
            event for _, event in im.presented if isinstance(event, GatewayEvent)
        ]
        return

    assert isinstance(result, ReflexResult)
    # The move is announced where it left, with the line it leaves there.
    [(where, moved)] = im.presented
    assert where == address
    assert isinstance(moved, GatewayEvent)
    assert moved.action == "teleport"
    assert moved.destination == result.target.address
    assert moved.announcement
    assert far.presented == []
    # Their direct messages there, then a sub-thread inside them — and the agent
    # resumed against the fork in it.
    assert far.opened_dms == ["ou_alice"]
    landed = entry.turns[-1].address
    assert landed.channel_tentacle_id == "far"
    assert landed.channel_thread_id == "hint-thread"
    # And the origin was told, since a crossing posts nothing where it came from.
    assert im.recording_ink.sent[-1][2][0]["text"] == "carrying on over there"


async def test_a_crossing_leaves_a_row_in_the_chat_it_left() -> None:
    """The chat is told, and so is its ledger. A chat room's recap is built from
    that ledger, so a move nobody recorded leaves a chat in which the work simply
    stops — and the next kick answers what was carried away."""
    address = _key()
    entry = FakeAgent(
        id="other",
        reception_teleport="carrying on over there",
        reception_teleport_destination="far",
        reception_output="continued",
    )
    second = FakeAgent(id="second", reception_output="unused")
    im = _channel(stream=False)
    far = FakeChannelTentacle(
        id="far",
        config=ChannelConfig(type="fake", agents=["other"]),
    )
    target = _source_target(address)
    deps = _summon_deps(im, entry, second, far)

    await _run(
        React(),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
            source_target=target,
            target=target,
            decision=_summon(),
            thread=await deps.thread_manager.ensure(address),
        ),
        deps=deps,
    )

    threads = cast(FakeThreadManager, deps.thread_manager)
    [recorded] = [
        message
        for message in threads.outbounds
        if message.message_text == "carrying on over there"
        and message.actor_kind != "system"
    ]
    assert recorded.direction == "outbound"
    assert recorded.agent_tentacle_id == entry.id


async def test_a_crossing_that_opens_no_sub_thread_refuses_the_move() -> None:
    """The direct messages open but the sub-thread does not. Landing on the direct
    messages themselves would carry the conversation into the person's private chat
    rather than a thread of its own, so nothing moves instead."""

    class NoSubThreadOpens(FakeChannelTentacle):
        async def start_sub_thread(
            self, address: ChannelAddress, hint_text: str
        ) -> ChannelAddress:
            return address

    address = _key()
    entry = FakeAgent(
        id="other",
        reception_teleport="carrying on over there",
        reception_teleport_destination="far",
        reception_output="stayed here",
    )
    second = FakeAgent(id="second", reception_output="unused")
    im = _channel(stream=False)
    far = NoSubThreadOpens(
        id="far",
        config=ChannelConfig(type="fake", agents=["other"]),
    )
    target = _source_target(address)
    deps = _summon_deps(im, entry, second, far)

    with pytest.raises(ValueError, match="nothing was teleported"):
        await _run(
            React(),
            state=ReflexState(
                user_profile=an_owned_profile(
                    channel_tentacle_id="im", channel_user_id="alice"
                ),
                source_target=target,
                target=target,
                decision=_summon(),
                thread=await deps.thread_manager.ensure(address),
            ),
            deps=deps,
        )

    assert far.opened_dms == ["ou_alice"]
    assert len(entry.turns) == 1


async def test_a_teleport_crossing_that_never_opens_refuses_the_move() -> None:
    address = _key()
    entry = FakeAgent(
        id="other",
        reception_teleport="carrying on over there",
        reception_teleport_destination="far",
        reception_output="stayed here",
    )
    second = FakeAgent(id="second", reception_output="unused")
    im = _channel(stream=False)
    far = FakeChannelTentacle(
        id="far",
        ink=RecordingInk(dm_opens=False),
        config=ChannelConfig(type="fake", agents=["other"]),
    )
    target = _source_target(address)
    deps = _summon_deps(im, entry, second, far)

    with pytest.raises(ValueError, match="nothing was teleported"):
        await _run(
            React(),
            state=ReflexState(
                user_profile=an_owned_profile(
                    channel_tentacle_id="im", channel_user_id="alice"
                ),
                source_target=target,
                target=target,
                decision=_summon(),
                thread=await deps.thread_manager.ensure(address),
            ),
            deps=deps,
        )

    assert len(entry.turns) == 1
    assert far.sub_threads == []


@pytest.mark.parametrize("resume", [True, False])
async def test_a_recorded_teleport_ends_the_turn_as_the_same_deferral(
    resume: bool,
) -> None:
    """A runtime a tool result cannot suspend records the teleport as a decision,
    is interrupted on it, and ends its turn as the same deferral Inkling raises;
    the graph performs one move for both and, when the agent asked to carry on,
    resolves the call into the resumed run."""
    address = _key()
    entry = FakeAgent(
        id="other",
        reception_recorded_teleport="carrying on in a thread",
        reception_teleport_resume=resume,
        reception_output="continued",
    )
    second = FakeAgent(id="second", reception_output="unused")
    im = _channel(stream=False)
    target = _source_target(address)
    deps = _summon_deps(im, entry, second)

    result = await _run(
        React(),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
            source_target=target,
            target=target,
            decision=_summon(),
            thread=await deps.thread_manager.ensure(address),
        ),
        deps=deps,
    )

    assert isinstance(result, ReflexResult)
    assert result.target.address is not None
    assert result.target.address.channel_thread_id == "hint-thread"
    # The thread hangs from its opener in the chat, which is the move's line.
    assert im.presented == [
        (address, GatewayEvent(action="teleport", destination=result.target.address))
    ]
    if not resume:
        assert len(entry.turns) == 1
        return
    assert len(entry.turns) == 2
    resumed = entry.turns[-1]
    assert resumed.prompt is None
    assert resumed.deferred_results is not None
    assert resumed.deferred_results.calls == {
        "call_teleport": "Continuing the conversation here."
    }
    assert resumed.address.channel_thread_id == "hint-thread"


async def test_reception_returns_deferred_result_on_human_question() -> None:
    address = _key()
    requests = _requests()
    decision = _summon()
    agent = FakeAgent(id="other", reception_output=requests)
    conversations = FakeConversationManager()
    action_manager = FakeActionManager(
        presented_batch=FakePresentedBatch(
            questions=[
                DeferredQuestion(
                    tool_name="ask_questions",
                    tool_call_id="call_question",
                    position=0,
                    args={"question": "What should I clarify?"},
                )
            ]
        )
    )
    im = _channel(stream=True)
    target = _source_target(address)

    result = await _run(
        React(),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
            source_target=target,
            target=target,
            decision=decision,
            thread=_thread(address),
        ),
        deps=_deps(
            conversations=conversations,
            channels={"im": im},
            agent=agent,
            action_manager=action_manager,
        ),
    )

    assert isinstance(result, DeferredResult)
    assert result.run_name == "react"
    assert result.requests is requests
    assert result.batch_id == action_manager.create_calls[0].batch_id


async def test_reception_fails_fast_when_stream_produces_no_result() -> None:
    address = _key()
    agent = FakeAgent(id="other", reception_script=text_part_events("half an answer"))
    conversations = FakeConversationManager()
    im = _channel()
    target = _source_target(address)

    with pytest.raises(RuntimeError, match="completed without a result"):
        await _run(
            React(),
            state=ReflexState(
                user_profile=an_owned_profile(
                    channel_tentacle_id="im", channel_user_id="alice"
                ),
                source_target=target,
                target=target,
                decision=_summon(),
                thread=_thread(address),
            ),
            deps=_deps(conversations=conversations, channels={"im": im}, agent=agent),
        )


@pytest.mark.parametrize("cancel", [False, True])
async def test_reception_closes_agent_stream_before_releasing_gateway(
    monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    address = _key()
    agent = FakeAgent(id="other", reception_output="done")
    conversations = FakeConversationManager()
    registry = GatewayManager()
    im = _channel()
    closed_with_gateway: list[bool] = []
    stream_exit = ReactEventStream.__aexit__
    send = Fiber.send

    async def fail_send(fiber: Fiber[Impulse], impulse: Impulse) -> None:
        if isinstance(impulse.event, RunResultEvent):
            if cancel:
                raise asyncio.CancelledError
            raise RuntimeError("the nerve gave out")
        await send(fiber, impulse)

    async def close_stream(
        stream: ReactEventStream[ChannelOutput],
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        closed_with_gateway.append(bool(registry.sessions))
        session = _recorded_session(agent.turns[0])
        assert session.invocation is agent.turns[0].invocation
        await stream_exit(stream, exc_type, exc, traceback)

    monkeypatch.setattr(Fiber, "send", fail_send)
    monkeypatch.setattr(ReactEventStream, "__aexit__", close_stream)
    target = _source_target(address)
    with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
        await _run(
            React(),
            state=ReflexState(
                user_profile=an_owned_profile(
                    channel_tentacle_id="im", channel_user_id="alice"
                ),
                source_target=target,
                target=target,
                decision=_summon(),
                thread=_thread(address),
            ),
            deps=_deps(
                conversations=conversations,
                channels={"im": im},
                agent=agent,
                gateway=registry,
            ),
        )

    assert closed_with_gateway == [True]
    assert _recorded_session(agent.turns[0]).invocation is None
    assert registry.sessions == {}


@pytest.mark.parametrize(
    "prompt", ["continue", pytest.param("context " * 1_200, id="long-context")]
)
async def test_route_runs_in_place_inside_flat_thread(prompt: str) -> None:
    address = _key(thread_id="existing-thread")
    agent = FakeAgent(id="other", reception_output="done")
    conversations = FakeConversationManager()
    im = _channel()

    result = await _run(
        Route(),
        state=_state(address, user_prompt=prompt),
        deps=_deps(conversations=conversations, channels={"im": im}, agent=agent),
    )

    assert isinstance(result, ReflexResult)
    assert result.target.mode == "sub"
    assert agent.turns[0].address == address
    assert agent.turns[0].run_name == "react"
    assert agent.turns[0].prompt == prompt
    assert im.sub_threads == []
    assert im.consumed[0][0] == address


async def test_awake_short_circuits_on_empty_signal() -> None:
    agent = FakeAgent()
    conversations = FakeConversationManager()
    im = _channel()

    result = await _run(
        Awake(signal=DrivenAwakeSignal([])),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
        ),
        deps=_deps(conversations=conversations, channels={"im": im}, agent=agent),
    )

    assert isinstance(result, ReflexResult)
    assert result.decision is None
    assert agent.turns == []
    assert im.sent == []


async def test_empty_pending_input_does_not_start_an_agent() -> None:
    agent = FakeAgent()
    conversations = FakeConversationManager()
    im = _channel()
    event = MessageEvent(
        tentacle_id="im",
        message_id="m1",
        chat_type="dm",
        chat_id="alice",
        user_id="alice",
        sender=an_owned_profile(),
        segments=[],
    )

    result = await _run(
        Awake(signal=DrivenAwakeSignal([event])),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
        ),
        deps=_deps(conversations=conversations, channels={"im": im}, agent=agent),
    )

    assert isinstance(result, ReflexResult)
    assert result.decision is None
    assert agent.turns == []
    assert im.sent == []


def _chat_message(address: ChannelAddress, message_id: str = "m1") -> MessageEvent:
    return MessageEvent(
        sender=an_owned_profile(),
        tentacle_id=address.channel_tentacle_id,
        message_id=message_id,
        chat_type=address.chat_type,
        chat_id=address.chat_id,
        user_id=address.user_id,
        channel_thread_id=address.channel_thread_id,
        shared=address.shared,
        segments=[TextSegment(data={"text": "hi"})],
    )


async def test_a_picture_reaches_the_prompt_as_itself() -> None:
    """`message_text` keeps only text and markdown, so a message that was a picture
    used to arrive as the platform's raw payload or as nothing. A segment renders
    itself, which is what the prompt should carry."""
    message = ThreadMessage(
        thread_id=uuid7(),
        platform_message_id="m9",
        direction="inbound",
        actor_kind="human",
        user_id="alice",
        sender_id=uuid7(),
        sender=Relation(UserProfile(channel_tentacle_id="im", channel_user_id="alice")),
        segments=[
            TextSegment(data={"text": "look at this"}),
            FileSegment(data=FileData(file="/tmp/shot.png", name="shot.png")),
        ],
    )

    assert message.render_prompt() == (
        "anonymous (alice) #msg:m9:\nlook at this\n[file: shot.png | /tmp/shot.png]"
    )


async def test_command_receipts_do_not_enter_room_recaps() -> None:
    command = ThreadCommand(
        thread_id=uuid7(),
        platform_message_id="command-1",
        direction="inbound",
        actor_kind="human",
        sender_id=uuid7(),
        conversation_id=None,
        intent=CommandIntent(command_id="review", arguments="private args"),
        segments=[TextSegment(data={"text": "/review private args"})],
    )
    assert command.render_prompt(ceiling=500) == ""


async def test_a_group_kick_runs_in_a_sub_thread() -> None:
    address = _group_key()
    agent = FakeAgent(id="other")
    threads = FakeThreadManager()
    conversations = FakeConversationManager()
    deps = _deps(
        threads=threads,
        conversations=conversations,
        channels={"im": _channel(stream=False)},
        agent=agent,
    )
    event = _chat_message(address)
    [trigger] = await threads.record_inbounds([event])

    await _run(
        Awake(signal=await deps.channel("im").awake_signal(event, trigger)),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
        ),
        deps=deps,
    )

    chat_room = await threads.ensure(address)
    sub_thread = await threads.ensure(
        replace(address, chat_type="thread", channel_thread_id="m1")
    )
    assert sub_thread.id != chat_room.id
    assert sub_thread.kind == "thread"
    assert sub_thread.owner_id == an_owned_profile().user_id
    assert threads.sub_threads == []
    assert agent.turns[0].thread_id == sub_thread.id
    assert set(conversations.ensured) == {(sub_thread.id, "other")}


async def test_two_kicks_in_a_dm_reuse_the_main_conversation() -> None:
    address = _key()
    agent = FakeAgent(id="other")
    threads = FakeThreadManager()
    conversations = FakeConversationManager()
    deps = _deps(
        threads=threads,
        conversations=conversations,
        channels={"im": _channel(stream=False)},
        agent=agent,
    )

    for message_id in ("m1", "m2"):
        await _run(
            Awake(signal=DrivenAwakeSignal([_chat_message(address, message_id)])),
            state=ReflexState(
                user_profile=an_owned_profile(
                    channel_tentacle_id="im", channel_user_id="alice"
                ),
            ),
            deps=deps,
        )

    dm = await threads.ensure(address)
    conversation = conversations.store[(dm.id, "other", "")]
    assert threads.sub_threads == []
    assert len(conversations.store) == 1
    assert [turn.thread_id for turn in agent.turns] == [dm.id, dm.id]
    assert [turn.conversation_id for turn in agent.turns] == [conversation.id] * 2


async def test_a_dm_handoff_routes_the_next_kick_to_its_conversation() -> None:
    address = _key()
    entry = FakeAgent(id="other")
    owner = FakeAgent(id="second", reception_output="still mine")
    threads = FakeThreadManager()
    conversations = FakeConversationManager()
    dm = await threads.ensure(address)
    conversation = await conversations.ensure(dm.id, agent_tentacle_id="second")
    await threads.record_handoff(
        dm, to_agent_tentacle_id="second", target_conversation_id=conversation.id
    )

    deps = _deps(
        threads=threads,
        conversations=conversations,
        channels={
            "im": FakeChannelTentacle(config=_two_reception_config(stream=False))
        },
        agent=entry,
    )
    deps.tentacles["second"] = owner

    result = await _run(
        Awake(signal=DrivenAwakeSignal([_chat_message(address)])),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
        ),
        deps=deps,
    )

    assert isinstance(result, ReflexResult)
    assert result.decision is not None
    assert result.decision.agent_id == "second"
    assert owner.turns[0].thread_id == dm.id
    assert owner.turns[0].conversation_id == conversation.id


async def test_a_resumed_dm_deferral_returns_to_its_legacy_sub_thread() -> None:
    """The batch's address names the DM while its conversation names the legacy
    sub-thread the resume must continue."""
    threads = FakeThreadManager()
    conversations = FakeConversationManager()
    owner = an_owned_profile()
    dm = await threads.ensure(_key(), owner_id=owner.user_id)
    sub_thread = await threads.open_sub_thread(dm, owner_id=owner.user_id)
    suspended = await conversations.ensure(sub_thread.id, agent_tentacle_id="other")
    batch = FakeDeferredBatch(
        agent_tentacle_id="other",
        source_address=_key(),
        target_address=_key(),
        requests=_requests(),
        deferred_results=_deferred_results(),
        run_name="react",
        conversation_id=suspended.id,
    )
    agent = FakeAgent(id="other", reception_output="resumed answer")

    await _run(
        ResumeDeferred(awake=DeferredActionBatchResponse(batch_id=batch.id)),
        state=ReflexState(user_profile=owner),
        deps=_deps(
            threads=threads,
            conversations=conversations,
            channels={"im": _channel(stream=False)},
            agent=agent,
            action_manager=FakeActionManager(batch=batch),
        ),
    )

    assert agent.turns[0].thread_id == sub_thread.id
    assert agent.turns[0].conversation_id == suspended.id
    assert threads.sub_threads == [sub_thread]


async def test_awake_raises_for_unknown_channel_or_agent() -> None:
    agent = FakeAgent()
    conversations = FakeConversationManager()
    im = _channel()
    event = MessageEvent(
        tentacle_id="ghost",
        message_id="m1",
        chat_type="dm",
        chat_id="alice",
        user_id="alice",
        sender=an_owned_profile(channel_tentacle_id="ghost"),
        segments=[TextSegment(data={"text": "hi"})],
    )

    with pytest.raises(ValueError, match="unknown response endpoint"):
        await _run(
            Awake(signal=DrivenAwakeSignal([event])),
            state=ReflexState(
                user_profile=an_owned_profile(
                    channel_tentacle_id="im", channel_user_id="alice"
                ),
            ),
            deps=_deps(conversations=conversations, channels={"im": im}, agent=agent),
        )


@pytest.mark.parametrize("missing", ["source", "target"])
async def test_continuation_rejects_missing_endpoints(missing: str) -> None:
    agent = FakeAgent()
    deps = _deps(
        conversations=FakeConversationManager(),
        channels={"im": _channel()},
        agent=agent,
    )
    known = _key()
    unknown = replace(known, channel_tentacle_id="removed")
    state = ReflexState(user_profile=an_owned_profile())
    signal = ContinueSignal(
        decision=_summon(),
        destination=unknown if missing == "target" else known,
        source_address=unknown if missing == "source" else known,
        agent_id=agent.id,
        user_profile=state.user_profile,
        thread_id=uuid7(),
        origin=known,
    )
    with pytest.raises(ValueError, match="unknown response endpoint 'removed'"):
        await Awake(signal).run(GraphRunContext(state=state, deps=deps))
    assert state.source_target is None
    assert state.target is None
    assert not agent.turns


@pytest.mark.parametrize("missing", ["source", "target"])
async def test_resume_checks_endpoints_before_applying_the_response(
    missing: str,
) -> None:
    known = _key()
    unknown = replace(known, channel_tentacle_id="removed")
    batch = FakeDeferredBatch(
        agent_tentacle_id="other",
        source_address=unknown if missing == "source" else known,
        target_address=unknown if missing == "target" else known,
        requests=_requests(),
        deferred_results=_deferred_results(),
        run_name="react",
        conversation_id=uuid7(),
    )
    actions = FakeActionManager(batch=batch)
    resolve = AsyncMock(wraps=actions.resolve_batch)
    actions.resolve_batch = resolve
    deps = _deps(
        conversations=FakeConversationManager(),
        channels={"im": _channel()},
        agent=FakeAgent(id="other"),
        action_manager=actions,
    )
    with pytest.raises(ValueError, match="unknown response endpoint 'removed'"):
        await ResumeDeferred(DeferredActionBatchResponse(batch_id=batch.id)).run(
            GraphRunContext(
                state=ReflexState(user_profile=an_owned_profile()), deps=deps
            )
        )
    resolve.assert_not_awaited()


def test_response_targets_use_registered_endpoint_policies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = FakeAgent()
    channel = _channel()
    monkeypatch.setattr(channel, "dm_strategy", "thread")
    deps = _deps(
        conversations=FakeConversationManager(), channels={"im": channel}, agent=agent
    )
    host = Octomate()
    deps.tentacles["acp"] = AcpChannelTentacle("acp", host)
    deps.tentacles["unrelated"] = Tentacle("unrelated", host)

    im = deps.resolve_target(_key(), mode="sub")
    assert im.dm_strategy == "thread"
    assert im.thread_strategy == channel.thread_strategy
    assert im.mode == "sub"
    for id in (agent.id, "acp"):
        target = deps.resolve_target(replace(_key(), channel_tentacle_id=id))
        assert target.channel_id == id
        assert target.dm_strategy == "continuous"
        assert target.thread_strategy == "main_only"
    with pytest.raises(ValueError, match="cannot receive agent responses"):
        deps.resolve_target(replace(_key(), channel_tentacle_id="unrelated"))


async def test_resume_routes_reception_batch_to_run_reception() -> None:
    address = _key(thread_id="hint-thread")
    deferred_results = _deferred_results()
    threads = FakeThreadManager()
    conversations = FakeConversationManager()
    # The batch names the conversation the suspended run was in, which is how the
    # resume finds the thread it ran in — the suspender recorded exactly this.
    suspended = await conversations.ensure(
        (await threads.enter(address, owner_id=an_owned_profile().user_id)).id,
        agent_tentacle_id="other",
    )
    batch = FakeDeferredBatch(
        agent_tentacle_id="other",
        source_address=_key(),
        target_address=address,
        requests=_requests(),
        deferred_results=deferred_results,
        run_name="react",
        target_mode="sub",
        conversation_id=suspended.id,
    )
    agent = FakeAgent(id="other", reception_output="resumed answer")
    action_manager = FakeActionManager(batch=batch)
    im = _channel()

    result = await _run(
        ResumeDeferred(awake=DeferredActionBatchResponse(batch_id=batch.id)),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
        ),
        deps=_deps(
            threads=threads,
            conversations=conversations,
            channels={"im": im},
            agent=agent,
            action_manager=action_manager,
        ),
    )

    assert isinstance(result, ReflexResult)
    assert result.result is not None
    assert result.result.output == "resumed answer"
    assert agent.turns[0].prompt is None
    assert agent.turns[0].address == address
    # The resumed run must carry the batch conversation's thread; without it the
    # agent run fails fast ("requires a thread_id to own its conversation").
    assert agent.turns[0].thread_id is not None
    assert [turn.deferred_results for turn in agent.turns] == [deferred_results]
    assert action_manager.marked == [
        (batch.id, "resuming", False),
        (batch.id, "completed", True),
    ]


@dataclass
class ProfileRecordingAgent(FakeAgent):
    bound_profiles: list[UserProfile] = field(default_factory=list)

    async def user_capabilities(
        self, profile: UserProfile
    ) -> list[AgentCapability[AgentDeps]]:
        self.bound_profiles.append(profile)
        return []


async def test_resume_rebinds_the_suspended_run_user() -> None:
    """React retains the original caller resolved before entering the graph."""
    address = _key(thread_id="hint-thread")
    threads = FakeThreadManager()
    conversations = FakeConversationManager()
    profile = an_owned_profile(channel_tentacle_id="im", channel_user_id="alice")
    suspended = await conversations.ensure(
        (await threads.enter(address, owner_id=profile.user_id)).id,
        agent_tentacle_id="other",
    )
    batch = FakeDeferredBatch(
        agent_tentacle_id="other",
        source_address=_key(),
        target_address=address,
        requests=_requests(),
        deferred_results=_deferred_results(),
        run_name="react",
        target_mode="sub",
        conversation_id=suspended.id,
    )
    agent = ProfileRecordingAgent(id="other", reception_output="resumed answer")
    deps = _deps(
        threads=threads,
        conversations=conversations,
        channels={"im": _channel()},
        agent=agent,
        action_manager=FakeActionManager(batch=batch),
    )
    result = await _run(
        ResumeDeferred(awake=DeferredActionBatchResponse(batch_id=batch.id)),
        state=ReflexState(user_profile=profile),
        deps=deps,
    )

    assert isinstance(result, ReflexResult)
    assert agent.bound_profiles == [profile]


async def test_resume_returns_result_for_already_completed_batch() -> None:
    address = _key(thread_id="hint-thread")
    decision = SummonDecision(
        action="summon",
        agent_id="inkling",
        model="test",
        reason="resumed",
        hint="resumed",
        brief="",
    )
    batch = FakeDeferredBatch(
        source_address=_key(),
        target_address=address,
        requests=_requests(),
        deferred_results=_deferred_results(),
        run_name="react",
        target_mode="sub",
        decision=decision,
        status="completed",
    )
    agent = FakeAgent()
    conversations = FakeConversationManager()
    action_manager = FakeActionManager(batch=batch)
    im = _channel()

    result = await _run(
        ResumeDeferred(awake=DeferredActionBatchResponse(batch_id=batch.id)),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
        ),
        deps=_deps(
            conversations=conversations,
            channels={"im": im},
            agent=agent,
            action_manager=action_manager,
        ),
    )

    assert isinstance(result, ReflexResult)
    assert result.decision == decision
    assert agent.turns == []
    assert action_manager.marked == []


async def test_resume_keeps_incomplete_reception_batch_deferred() -> None:
    address = _key(thread_id="hint-thread")
    batch = FakeDeferredBatch(
        agent_tentacle_id="other",
        source_address=_key(),
        target_address=address,
        requests=_requests(),
        deferred_results=_deferred_results(),
        run_name="react",
        target_mode="sub",
        status="pending",
        completed=False,
    )
    agent = FakeAgent()
    conversations = FakeConversationManager()
    action_manager = FakeActionManager(batch=batch)
    im = _channel()

    result = await _run(
        ResumeDeferred(awake=DeferredActionBatchResponse(batch_id=batch.id)),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
        ),
        deps=_deps(
            conversations=conversations,
            channels={"im": im},
            agent=agent,
            action_manager=action_manager,
        ),
    )

    assert isinstance(result, DeferredResult)
    assert result.run_name == "react"
    assert result.requests is batch.requests
    assert agent.turns == []
    assert action_manager.marked == []


async def _run_send(
    im: FakeChannelTentacle,
    destination: ChannelAddress | None,
) -> tuple[FakeThreadManager, FakeChannelTentacle]:
    """One reception whose only act is a `send` for `destination`."""
    address = _group_key()
    agent = FakeAgent(
        id="other",
        reception_script=[
            MessageSentEvent(
                segments=[MarkdownSegment(data={"text": "the summary"})],
                destination=destination,
            ),
            AgentRunResultEvent(AgentRunResult("sent it over")),
        ],
    )
    threads = FakeThreadManager()
    deps = _deps(
        conversations=FakeConversationManager(), channels={"im": im}, agent=agent
    )
    deps.thread_manager = threads
    target = _source_target(address)
    await _run(
        React(),
        state=ReflexState(
            user_profile=an_owned_profile(
                channel_tentacle_id="im", channel_user_id="alice"
            ),
            source_target=target,
            target=target,
            decision=_summon(),
            thread=_thread(address),
        ),
        deps=deps,
    )
    return threads, im


async def test_send_to_dm_delivers_privately_and_leaves_the_group_alone() -> None:
    # No handoff: the DM gets a bare message, and this run keeps the conversation.
    threads, im = await _run_send(
        _channel(stream=True),
        ChannelAddress(
            channel_tentacle_id="im",
            chat_type="dm",
            chat_id="",
            user_id="alice",
        ),
    )

    assert im.opened_dms == ["alice"]
    delivered = [chat_id for chat_id, *_ in im.sent]
    assert "alice" in delivered

    # It is on the DM's ledger — so whoever handles that DM meets it as pending
    # context next turn — while no conversation's model messages were touched.
    dm_thread = threads.threads_by_key[
        ThreadKey.model_validate(
            ChannelAddress(
                channel_tentacle_id="im",
                chat_type="dm",
                chat_id="alice",
                user_id="alice",
            )
        )
    ]
    dm_rows = [
        message for message in threads.outbounds if message.thread_id == dm_thread.id
    ]
    assert [row.message_text for row in dm_rows] == ["the summary"]


async def test_send_here_is_left_for_the_timeline() -> None:
    # `destination` is None for this conversation, so nothing is diverted and the
    # timeline renders it the way it renders any other mid-run notice.
    _threads, im = await _run_send(_channel(stream=True), None)

    assert im.opened_dms == []
    assert all(chat_id == "team" for chat_id, *_ in im.sent)


async def test_send_falls_back_to_here_when_the_platform_will_not_open() -> None:
    # The gate refuses a surface it knows is unreachable, so what is left here is the
    # platform failing at the moment of asking. Content produced for this user then
    # belongs in the conversation they asked from rather than nowhere.
    im = FakeChannelTentacle(
        ink=RecordingInk(dm_opens=False),
        config=ChannelConfig(
            type="fake",
            stream=ChannelStreamConfig(enabled=True),
            agents=["other"],
        ),
    )
    _threads, im = await _run_send(
        im,
        ChannelAddress(
            channel_tentacle_id="im",
            chat_type="dm",
            chat_id="",
            user_id="alice",
        ),
    )

    assert im.opened_dms == ["alice"]
    assert all(chat_id == "team" for chat_id, *_ in im.sent)


@pytest.mark.parametrize("resume", [True, False])
async def test_a_teleport_with_a_project_binds_the_thread_it_lands_in(
    in_memory_engine: AsyncEngine, tmp_path: Path, resume: bool
) -> None:
    # `here` with a project: the move is only into the workspace. The thread is
    # bound and its tree forked before the agent resumes, with the call answered.
    im = _channel(stream=False)
    root = tmp_path / "inky"
    root.mkdir()
    (root / "readme.md").write_text("hello")
    owner = await a_user("alice", profiles={"im": "alice"})
    workspaces = a_workspace_manager(
        projects=await a_registry(a_project(root, owner_id=owner.id)),
        root=tmp_path,
    )
    threads = a_thread_manager(
        projects=workspaces.projects,
        nerve=Nerve(),
        users=UserManager(),
    )
    profile = await threads.users.profile("im", "alice")
    assert profile is not None
    address = ChannelAddress(
        channel_tentacle_id="im",
        chat_type="thread",
        chat_id="c",
        channel_thread_id="t1",
        user_id="alice",
    )
    thread = await threads.ensure(address, owner_id=owner.id)
    agent = FakeAgent(
        id="other",
        reception_teleport="into inky",
        reception_teleport_destination="here",
        reception_teleport_project="inky",
        reception_teleport_resume=resume,
        reception_output="carried on",
    )
    deps = _deps(
        conversations=FakeConversationManager(),
        channels={"im": im},
        agent=agent,
        workspaces=workspaces,
    )
    deps.thread_manager = threads
    target = _source_target(address)

    result = await _run(
        React(),
        state=ReflexState(
            source_target=target,
            target=target,
            decision=_summon(),
            thread=thread,
            user_profile=profile,
        ),
        deps=deps,
    )

    assert isinstance(result, ReflexResult)
    first, resumed = agent.turns
    assert first.deferred_results is None
    assert resumed.deferred_results is not None
    assert resumed.deferred_results.calls == {
        "call_teleport": "Continuing the conversation here, in the workspace of 'inky'."
    }
    assert resumed.address == address
    bound = await threads.get(thread.id)
    assert bound is not None
    attributed = await bound.project
    assert attributed is not None
    assert attributed.name == "inky"
    workspace = (await volume_for(workspaces, thread.id, owner.id)).path
    assert workspace is not None
    assert (workspace / "readme.md").read_text() == "hello"
    assert resumed.invocation.cwd == workspace


async def test_a_teleport_out_of_a_project_thread_takes_the_project_and_its_tree(
    in_memory_engine: AsyncEngine, tmp_path: Path
) -> None:
    # No project is named: the conversation was about one, so the thread it lands
    # in is about the same one, with the work as it stood — uncommitted included.
    im = _channel(stream=False)
    far = FakeChannelTentacle(
        id="far", config=ChannelConfig(type="fake", agents=["other"])
    )
    root = tmp_path / "inky"
    root.mkdir()
    (root / "readme.md").write_text("hello")
    (root / ".gitignore").write_text(".env\nbuild/\n")
    owner = await a_user("alice", profiles={"im": "alice", "far": "ou_alice"})
    workspaces = a_workspace_manager(
        projects=await a_registry(a_project(root, owner_id=owner.id)),
        root=tmp_path,
    )
    project = await workspaces.projects.get(owner.id, name="inky")
    assert project is not None
    users = UserManager()
    threads = a_thread_manager(
        projects=workspaces.projects,
        nerve=Nerve(),
        users=users,
    )
    profile = await users.profile("im", "alice")
    assert profile is not None
    address = ChannelAddress(
        channel_tentacle_id="im",
        chat_type="thread",
        chat_id="c",
        channel_thread_id="t1",
        user_id="alice",
    )
    thread = await threads.ensure(address, project=project, owner_id=owner.id)
    async with workspaces.open(thread.id, project, owner.id) as workspace:
        (workspace.path / "work.md").write_text("unfinished")
        (workspace.path / ".env").write_text("TOKEN=local")
        (workspace.path / "build").mkdir()
        (workspace.path / "build" / "out.js").write_text("built")
    agent = FakeAgent(
        id="other",
        reception_teleport="carrying on over there",
        reception_teleport_destination="far",
        reception_output="carried on",
    )
    deps = _deps(
        conversations=FakeConversationManager(),
        channels={"im": im, "far": far},
        agent=agent,
        workspaces=workspaces,
    )
    deps.thread_manager = threads
    deps.users = users
    deps.invocations = an_invocation_manager(users, deps.workspaces)
    # The landing is recorded as a handoff, which names real conversation rows.
    deps.conversation_manager = a_conversation_manager()
    target = _source_target(address)

    result = await _run(
        React(),
        state=ReflexState(
            source_target=target,
            target=target,
            decision=_summon(),
            thread=thread,
            user_profile=profile,
        ),
        deps=deps,
    )

    assert isinstance(result, ReflexResult)
    _first, resumed = agent.turns
    assert resumed.deferred_results is not None
    assert resumed.deferred_results.calls == {
        "call_teleport": "Continuing the conversation here, in a workspace of "
        "'inky' that holds your work as you left it."
    }
    landed = await threads.ensure(resumed.address)
    assert landed.id != thread.id
    attributed = await landed.project
    assert attributed is not None
    assert attributed.name == "inky"
    carried = (await volume_for(workspaces, landed.id, owner.id)).path
    assert carried is not None
    assert (carried / "work.md").read_text() == "unfinished"
    assert (carried / ".env").read_text() == "TOKEN=local"
    assert (carried / "build").exists()
    assert (await volume_for(workspaces, thread.id, owner.id)).path == carried
    assert agent.turns[-1].invocation.cwd == carried


@pytest.mark.parametrize(
    "prompt", ["continue", pytest.param("context " * 1_200, id="long-context")]
)
async def test_fork_follows_its_conversation_without_handoff(prompt: str) -> None:
    address = _key(thread_id="forked-thread")
    thread = _thread(address)
    thread.conversations.append(
        Conversation(thread_id=thread.id, agent_tentacle_id="forked")
    )
    entry = FakeAgent(id="other")
    forked = FakeAgent(id="forked", reception_output="continued")
    channel = _channel()
    channel.config.agents = ["other", "forked"]
    threads = FakeThreadManager(threads_by_key={thread.key: thread})
    deps = _deps(
        conversations=FakeConversationManager(),
        channels={"im": channel},
        agent=forked,
        threads=threads,
    )
    deps.tentacles["other"] = entry
    result = await _run(
        Route(), state=_state(address, thread=thread, user_prompt=prompt), deps=deps
    )
    assert isinstance(result, ReflexResult)
    assert result.decision is not None
    assert result.decision.agent_id == "forked"
    assert len(forked.turns) == 1
    assert forked.turns[0].prompt == prompt
    assert entry.turns == []
    assert threads.handoffs == []
    assert thread.handoffs == []


async def test_a_failed_turn_is_reported_where_it_came_from() -> None:
    im = _channel()
    deps = _deps(
        conversations=FakeConversationManager(),
        channels={"im": im},
        agent=FakeAgent(id="other"),
    )
    address = _key()

    async with drawing(im), im.octomate.nerves.events.publish(address) as impulses:
        kicked = replace(deps, impulses=impulses)
        await kicked.report(
            ReflexState(
                user_profile=an_owned_profile(
                    channel_tentacle_id="im", channel_user_id="alice"
                ),
                source_target=_source_target(address),
            ),
            RuntimeError("here"),
        )
        # Failed before it knew its source: no channel to tell.
        await kicked.report(
            ReflexState(
                user_profile=an_owned_profile(
                    channel_tentacle_id="im", channel_user_id="alice"
                ),
            ),
            RuntimeError("nowhere"),
        )

    assert [
        (where, event.message)
        for where, event in im.presented
        if isinstance(event, RunErrorEvent)
    ] == [(address, "here")]


@pytest.mark.parametrize("gateway", [True, False])
async def test_react_refuses_another_owners_project_before_dispatch(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    gateway: bool,
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "README.md").write_text("shared project")
    alice = await a_user("alice", profiles={"im": "alice"})
    project = a_project(root, owner_id=alice.id)
    workspaces = a_workspace_manager(projects=await a_registry(project))
    threads = a_thread_manager(
        projects=workspaces.projects,
        nerve=Nerve(),
        users=UserManager(),
    )
    bob = await a_user("bob", profiles={"im": "bob"})
    address = _key(thread_id="shared")
    thread = await threads.ensure(address, project=project, owner_id=alice.id)
    target = _source_target(address)
    agent = FakeAgent(id="other")
    agent.config.gateway = gateway
    deps = _deps(
        conversations=FakeConversationManager(),
        channels={"im": _channel()},
        agent=agent,
        workspaces=workspaces,
    )
    deps.thread_manager = threads
    profile = await threads.users.profile("im", "alice")
    assert profile is not None
    await _run(
        React(),
        state=ReflexState(
            source_target=target,
            target=target,
            decision=_summon(),
            thread=thread,
            user_profile=profile,
        ),
        deps=deps,
    )
    foreign_profile = await threads.users.profile("im", "bob")
    assert foreign_profile is not None
    with pytest.raises(FileNotFoundError, match="Project not found"):
        await _run(
            React(),
            state=ReflexState(
                source_target=target,
                target=target,
                decision=_summon(),
                thread=thread,
                user_profile=foreign_profile,
            ),
            deps=deps,
        )
    assert len(agent.turns) == 1
    invocation = agent.turns[0].invocation
    assert invocation.owner_id == alice.id
    assert invocation.workspace.storage.path.is_dir()
    assert bool(agent.turns[0].session) is gateway
    assert not workspaces.volumes.owner_root(bob.id).exists()


async def test_react_refuses_an_anonymous_project_before_dispatch(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    project = a_project(root)
    workspaces = a_workspace_manager(projects=await a_registry(project))
    threads = a_thread_manager(
        projects=workspaces.projects,
        nerve=Nerve(),
        users=UserManager(),
    )
    address = _key(thread_id="shared")
    thread = await threads.ensure(address, project=project, owner_id=project.owner_id)
    target = _source_target(address)
    agent = FakeAgent(id="other")
    agent.config.gateway = False
    deps = _deps(
        conversations=FakeConversationManager(),
        channels={"im": _channel()},
        agent=agent,
        workspaces=workspaces,
    )
    deps.thread_manager = threads
    with pytest.raises(UnregisteredProjectError):
        await _run(
            React(),
            state=ReflexState(
                user_profile=UserProfile(
                    channel_tentacle_id="im", channel_user_id="alice"
                ),
                source_target=target,
                target=target,
                decision=_summon(),
                thread=thread,
            ),
            deps=deps,
        )
    assert agent.turns == []


@pytest.mark.parametrize("persisted", [True, False])
async def test_pending_user_attachments_reach_the_selected_agent(
    persisted: bool,
    in_memory_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = await a_user("alice", profiles={"im": "alice"})
    host = Octomate()
    channel = _channel()
    sender = await host.users.profile("im", "alice")
    assert sender is not None
    ids = [uuid7(), uuid7()]
    events = [
        MessageEvent(
            message_id=f"attachment-{index}",
            tentacle_id="im",
            user_id="alice",
            chat_id="alice",
            chat_type="dm",
            sender=sender,
            segments=[FileSegment(data=StoredFileData(file_id=file_id))],
        )
        for index, file_id in enumerate(ids)
    ]
    [first] = await host.threads.record_inbounds([events[0]])
    trigger = None
    if persisted:
        [trigger] = await host.threads.record_inbounds([events[-1]])
    agent = FakeAgent(id="other")
    deps = _deps(
        conversations=FakeConversationManager(), channels={"im": channel}, agent=agent
    )
    deps.thread_manager = host.threads
    thread = await host.threads.get(first.thread_id, with_messages=False)
    assert thread is not None
    state = ReflexState(user_profile=sender, thread=thread)
    ctx = GraphRunContext(state=state, deps=deps)
    signal = DrivenAwakeSignal(
        [events[-1]] if persisted else events, trigger_message=trigger
    )
    await Awake(signal).run(ctx)
    assert state.user_messages == []
    assert state.user_prompt is None
    await deps.load_pending_prompt(state, agent.id, include_recap=False)
    assert len(state.user_messages) == 2
    assert state.trigger_message is not None
    assert state.user_messages[-1].id == state.trigger_message.id
    prepared = AsyncMock(return_value="prepared attachments")
    monkeypatch.setattr(deps.thread_manager, "prepare_prompt", prepared)
    await _run(Route(), state=state, deps=deps, ensure_thread=False)
    assert prepared.await_args is not None
    assert prepared.await_args.args[1] == ids
    assert all(str(file_id) in prepared.await_args.args[0] for file_id in ids)
    invocation = prepared.await_args.kwargs["invocation"]
    assert invocation.owner_id == owner.id
    assert agent.turns[0].prompt == "prepared attachments"
    state.user_messages = state.user_messages[:1]
    assert str(ids[0]) in str(state.user_prompt)
    assert str(ids[-1]) not in str(state.user_prompt)
