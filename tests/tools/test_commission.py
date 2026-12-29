"""The gate's commission spells: an ordinary awaited tool call that runs another
agent in its own subagent conversation and returns the report — plus the guards
that keep an accomplice an accomplice (no gate of its own, bounded time, loud
failure instead of a parked deferral)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TypedDict, cast

import pytest
from arcanus import Relation
from pydantic import UUID7
from pydantic_ai import AgentStreamEvent
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import OctomateConfig
from octomate.config.channels import ChannelConfig
from octomate.config.habitat import NativeHabitatConfig
from octomate.events import (
    SubagentSettledEvent,
    SubagentStartedEvent,
)
from octomate.managers.gateway import (
    ACCOMPLICE_INSTRUCTION,
    GatewayRefusal,
    OctomateSession,
)
from octomate.nerve import Nerves, UserTopic
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.thread import Thread, ThreadKey
from octomate.schemas.triage import (
    AgentRoute,
)
from octomate.schemas.user import HabitatPreferences
from octomate.tentacles.agent import AgentTentacle
from octomate.tentacles.channel import ChannelOutput
from octomate.tentacles.deferred import DeferredSuspender
from octomate.tentacles.stream import ReactStreamEvent
from octomate.types.model import ModelMeta
from tentacles.inkling.mcp import Accomplices
from tests.support.agents import FakeAgent, override_model
from tests.support.channels import FakeChannelTentacle
from tests.support.managers import (
    FakeConversationManager,
    FakeThreadManager,
    FakeUserManager,
    RecordingWorkspaceManager,
    a_project,
    a_registry,
    an_invocation_manager,
)
from tests.support.nerve import held
from tests.support.users import a_user, an_owned_profile

THREAD = uuid7()
ADDRESS = ChannelAddress(
    channel_tentacle_id="im",
    chat_type="dm",
    chat_id="alice",
    user_id="alice",
    channel_thread_id=None,
)
CLAUDE_ROUTE = AgentRoute(
    agent_id="claude",
    model="opus",
    meta=ModelMeta(description="coding work", efforts=("low", "medium", "high")),
)


class ParentCall(TypedDict):
    parent_id: UUID7
    parent_run_id: str | None
    parent_tool_call_id: str | None
    conversations: FakeConversationManager
    commission_timeout: float


async def _gate(
    *,
    agents: dict[str, AgentTentacle[Any, Any]] | None = None,
    conversations: FakeConversationManager | None = None,
    commission_timeout: float = 5.0,
    host: Octomate | None = None,
) -> tuple[
    OctomateSession,
    dict[str, AgentTentacle[Any, Any]],
    FakeConversationManager,
    ParentCall,
]:
    agents = agents or {
        "inkling": cast(AgentTentacle[Any, Any], FakeAgent(id="inkling")),
        "claude": cast(AgentTentacle[Any, Any], FakeAgent(id="claude")),
    }
    conversations = conversations or FakeConversationManager()
    if host is None:
        users = FakeUserManager()
        workspaces = RecordingWorkspaceManager()
        invocations = an_invocation_manager(users, workspaces)
    else:
        users = host.users
        workspaces = host.workspaces
        invocations = host.invocations
    threads = FakeThreadManager(users=users)
    thread = await threads.ensure(ADDRESS)
    threads.threads_by_key[thread.key] = Thread(
        id=THREAD,
        kind="dm",
        chat_type="dm",
        chat_id=ADDRESS.chat_id,
        channel_tentacle_id=ADDRESS.channel_tentacle_id,
        project=Relation(None),
    )
    for agent in agents.values():
        agent.deps = replace(agent.deps, conversations=conversations)
        if isinstance(agent, FakeAgent):
            agent.adopt(workspaces)
        invocations.register(agent)
    gate = OctomateSession(
        user_profile=an_owned_profile(),
        nerves=Nerves(),
        channel_routes={"im": [CLAUDE_ROUTE]},
        current_agent_id="inkling",
        agents=agents,
        thread_id=THREAD,
        conversation_address=ADDRESS,
        files=threads.files,
        invocations=invocations,
        projects=workspaces.projects,
        threads=threads,
        users=users,
    )
    parent = await conversations.ensure(THREAD, agent_tentacle_id="inkling")
    return (
        gate,
        agents,
        conversations,
        ParentCall(
            parent_id=parent.id,
            parent_run_id="run-parent",
            parent_tool_call_id="call-1",
            conversations=conversations,
            commission_timeout=commission_timeout,
        ),
    )


async def test_commission_runs_the_accomplice_and_returns_its_report() -> None:
    gate, agents, conversations, ctx = await _gate()
    claude = cast(FakeAgent, agents["claude"])
    claude.reception_output = "audit: three findings"

    report = await gate.commission(
        **ctx,
        name="repo-audit",
        agent_id="claude",
        model="opus",
        brief="Audit the repo.",
    )

    assert report == "audit: three findings"
    turn = claude.turns[0]
    assert turn.prompt == "Audit the repo."
    assert turn.run_name == "commission"
    assert turn.thread_id == THREAD
    assert turn.address == ADDRESS
    assert turn.model == "fake-model"
    parent = conversations.store[(THREAD, "inkling", "")]
    child = conversations.store[(THREAD, "claude", "repo-audit")]
    assert child.name == "repo-audit"
    assert child.parent_conversation_id == parent.id
    # The hand was only addressed at the pre-ensured child conversation…
    assert turn.conversation_id == child.id
    assert turn.invocation.parent_run_id == "run-parent"
    assert turn.invocation.parent_tool_call_id == "call-1"
    # …and the spawner stamped the run tree after the report came back.
    _run_id, parent_run_id, parent_tool_call_id = conversations.parent_links[-1]
    assert (parent_run_id, parent_tool_call_id) == ("run-parent", "call-1")


async def test_an_accomplice_carries_no_gate_and_is_told_it_has_no_user() -> None:
    # Nested subagents do not exist: an accomplice runs with no capabilities —
    # no summon, no teleport, no commissions of its own — and its instructions tell
    # it it is an accomplice with no user.
    gate, agents, _, ctx = await _gate()
    claude = cast(FakeAgent, agents["claude"])
    await gate.commission(
        **ctx, name="hand", agent_id="claude", model="opus", brief="Work."
    )

    turn = claude.turns[0]
    assert turn.capabilities == []
    assert turn.instructions == ACCOMPLICE_INSTRUCTION
    assert turn.interactive is False


async def test_commissioning_a_used_name_again_is_refused() -> None:
    gate, _, conversations, ctx = await _gate()
    commission = gate.commission
    await commission(
        **ctx, name="repo-audit", agent_id="claude", model="opus", brief="Go."
    )
    child = await conversations.ensure(
        THREAD, agent_tentacle_id="claude", subagent_id="repo-audit"
    )
    await conversations.record_agent_run(child, str(uuid7()), [])

    with pytest.raises(GatewayRefusal, match=r"already in use.*`gateway_whisper`"):
        await commission(
            **ctx, name="repo-audit", agent_id="claude", model="opus", brief="Again."
        )


async def test_a_name_owned_by_another_conversation_cannot_be_continued_here() -> None:
    gate, _, conversations, ctx = await _gate()
    other = await conversations.ensure(THREAD, agent_tentacle_id="other")
    await conversations.ensure(
        THREAD,
        agent_tentacle_id="claude",
        subagent_id="repo-audit",
        parent_conversation_id=other.id,
    )
    with pytest.raises(GatewayRefusal, match="already in use") as refusal:
        await gate.commission(
            **ctx, name="repo-audit", agent_id="claude", model="opus", brief="Audit."
        )
    assert "whisper" not in str(refusal.value)


async def test_whisper_continues_the_same_accomplice_in_a_later_parent_turn() -> None:
    gate, agents, conversations, ctx = await _gate()
    claude = cast(FakeAgent, agents["claude"])
    override_model(claude, "opus", runtime="opus-runtime")
    await gate.commission(
        **ctx, name="repo-audit", agent_id="claude", model="opus", brief="Audit."
    )

    next_turn: ParentCall = {
        **ctx,
        "parent_run_id": "run-parent-2",
        "parent_tool_call_id": "call-2",
    }
    report = await gate.whisper(
        **next_turn,
        name="repo-audit",
        message="Now fix finding two.",
    )

    assert report == "handled"
    follow_up = claude.turns[1]
    assert follow_up.run_name == "whisper"
    assert follow_up.prompt == "Now fix finding two."
    child = conversations.store[(THREAD, "claude", "repo-audit")]
    assert child.model == "opus"
    assert follow_up.model == claude.runtime_model("opus")
    assert follow_up.conversation_id == child.id
    assert follow_up.invocation.parent_run_id == "run-parent-2"
    assert follow_up.invocation.parent_tool_call_id == "call-2"
    assert claude.turns[0].invocation.parent_run_id == "run-parent"
    assert claude.turns[0].invocation.parent_tool_call_id == "call-1"
    _run_id, parent_run_id, parent_tool_call_id = conversations.parent_links[-1]
    assert (parent_run_id, parent_tool_call_id) == ("run-parent-2", "call-2")
    # One conversation for the hand — the follow-up landed in the same context.
    assert len([key for key in conversations.store if key[2] == "repo-audit"]) == 1


async def test_whisper_with_an_unknown_name_lists_existing_subagents() -> None:
    gate, _, _, ctx = await _gate()
    await gate.commission(
        **ctx, name="repo-audit", agent_id="claude", model="opus", brief="Audit."
    )

    with pytest.raises(
        GatewayRefusal, match=r"Existing subagents: repo-audit.*`gateway_commission`"
    ):
        await gate.whisper(**ctx, name="wrong-name", message="hello?")


async def test_commission_refuses_self_bad_routes_and_unclaimed_effort() -> None:
    gate, _, _, ctx = await _gate()
    commission = gate.commission

    with pytest.raises(GatewayRefusal, match="Cannot commission yourself"):
        await commission(
            **ctx, name="me", agent_id="inkling", model="opus", brief="Hi."
        )
    with pytest.raises(GatewayRefusal, match="Invalid commission route"):
        await commission(**ctx, name="x", agent_id="claude", model="haiku", brief="Hi.")
    with pytest.raises(GatewayRefusal, match="does not accept effort"):
        await commission(
            **ctx,
            name="x",
            agent_id="claude",
            model="opus",
            brief="Hi.",
            effort="xhigh",
        )


async def test_a_deferring_accomplice_fails_loudly_instead_of_parking() -> None:
    gate, agents, _, ctx = await _gate()
    claude = cast(FakeAgent, agents["claude"])
    claude.reception_output = DeferredToolRequests(
        calls=[
            ToolCallPart(
                tool_name="ask_questions",
                args={"questions": [{"question": "?"}]},
                tool_call_id="call_ask",
            )
        ]
    )

    with pytest.raises(GatewayRefusal, match="has no user"):
        await gate.commission(
            **ctx, name="asker", agent_id="claude", model="opus", brief="Go."
        )


@dataclass
class SlowAgent(FakeAgent):
    delay: float = 0.1
    barrier: asyncio.Barrier | None = None

    async def reception(
        self,
        conversation_address: ChannelAddress,
        *,
        deferred_tool_results: DeferredToolResults | None,
        deferred_suspender: DeferredSuspender | None,
        session: OctomateSession | None,
    ) -> AsyncGenerator[ReactStreamEvent[ChannelOutput]]:
        if self.barrier is not None:
            await self.barrier.wait()
        await asyncio.sleep(self.delay)
        async for event in super().reception(
            conversation_address,
            deferred_tool_results=deferred_tool_results,
            deferred_suspender=deferred_suspender,
            session=session,
        ):
            yield event


async def test_an_overrunning_accomplice_fails_the_tool_not_the_turn() -> None:
    agents = {
        "inkling": cast(AgentTentacle[Any, Any], FakeAgent(id="inkling")),
        "claude": cast(
            AgentTentacle[Any, Any],
            SlowAgent(id="claude", delay=0.5),
        ),
    }
    gate, _, _, ctx = await _gate(agents=agents, commission_timeout=0.05)

    with pytest.raises(GatewayRefusal, match="exceeded"):
        await gate.commission(
            **ctx, name="slow", agent_id="claude", model="opus", brief="Take ages."
        )


async def test_three_commissions_in_one_reply_run_concurrently() -> None:
    agents = {
        "inkling": cast(AgentTentacle[Any, Any], FakeAgent(id="inkling")),
        "claude": cast(
            AgentTentacle[Any, Any],
            SlowAgent(id="claude", delay=0, barrier=asyncio.Barrier(3)),
        ),
    }
    gate, _, conversations, ctx = await _gate(agents=agents)
    commission = gate.commission

    parent_calls: list[ParentCall] = [
        {**ctx, "parent_tool_call_id": f"call-{i}"} for i in range(3)
    ]
    async with asyncio.timeout(5):
        reports = await asyncio.gather(
            *(
                commission(
                    **parent_call,
                    name=f"hand-{i}",
                    agent_id="claude",
                    model="opus",
                    brief=f"Task {i}.",
                )
                for i, parent_call in enumerate(parent_calls)
            )
        )

    assert reports == ["handled"] * 3
    assert {key[2] for key in conversations.store if key[2]} == {
        "hand-0",
        "hand-1",
        "hand-2",
    }


@pytest.mark.parametrize(
    "missing", ["agents", "invocations", "thread_id", "conversation_address"]
)
async def test_accomplice_requires_a_live_core_session(missing: str) -> None:
    gate, _, conversations, ctx = await _gate()
    setattr(gate, missing, None)
    with pytest.raises(RuntimeError, match="Accomplice runs need"):
        await gate.commission(
            **ctx, name="probe", agent_id="claude", model="opus", brief="Go."
        )
    with pytest.raises(RuntimeError, match="Accomplice runs need"):
        await gate.whisper(**ctx, name="probe", message="Continue.")
    assert not await conversations.subagents(ctx["parent_id"])


async def _watched(
    events: list[FunctionToolCallEvent | FunctionToolResultEvent],
) -> list[AgentStreamEvent]:
    async def stream() -> AsyncIterator[AgentStreamEvent]:
        for event in events:
            yield event

    return [event async for event in Accomplices().watch(stream())]


def _call(
    tool_call_id: str, tool: str = "gateway_commission", **args: str
) -> FunctionToolCallEvent:
    return FunctionToolCallEvent(
        ToolCallPart(tool_name=tool, args=args, tool_call_id=tool_call_id)
    )


async def test_an_accomplice_starts_before_its_call_and_settles_before_its_result() -> (
    None
):
    first = _call("call-a", name="audit")
    second = _call("call-b", tool="gateway_whisper", name="tests")
    done = FunctionToolResultEvent(
        ToolReturnPart(
            tool_name="gateway_whisper", content="test report", tool_call_id="call-b"
        )
    )

    watched = await _watched([first, second, done])

    assert watched == [
        SubagentStartedEvent(invocation_id="call-a", kind="commission", name="audit"),
        first,
        SubagentStartedEvent(invocation_id="call-b", kind="whisper", name="tests"),
        second,
        SubagentSettledEvent(
            invocation_id="call-b", status="completed", response="test report"
        ),
        done,
        # Never answered in this stretch of the run, so it finishes with it.
        SubagentSettledEvent(invocation_id="call-a", status="failed"),
    ]


async def test_a_refused_accomplice_settles_failed_and_a_nameless_one_never_starts() -> (
    None
):
    timeout = _call("call-timeout", name="timeout")
    retry = FunctionToolResultEvent(
        ToolReturnPart(
            tool_name="gateway_commission",
            content="The accomplice exceeded its timeout.",
            tool_call_id="call-timeout",
            outcome="retried",
        )
    )
    nameless = _call("call-nameless", brief="no name")

    watched = await _watched([timeout, retry, nameless])

    [started, _, settled, _, _] = watched
    assert isinstance(started, SubagentStartedEvent)
    assert isinstance(settled, SubagentSettledEvent)
    assert settled.status == "failed"
    assert "The accomplice exceeded its timeout." in settled.response


async def test_an_accomplice_left_running_settles_as_cancelled_with_the_run() -> None:
    waiting = asyncio.Event()
    received: list[AgentStreamEvent] = []

    async def stream() -> AsyncIterator[AgentStreamEvent]:
        yield _call("call-a", name="cancelled")
        waiting.set()
        await asyncio.Event().wait()

    async def consume() -> None:
        async for event in Accomplices().watch(stream()):
            received.append(event)

    task = asyncio.create_task(consume())
    await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert received[-1] == SubagentSettledEvent(
        invocation_id="call-a", status="cancelled"
    )


async def test_commission_uses_the_turns_provider_and_efforts(
    in_memory_engine: AsyncEngine,
) -> None:
    owner = await a_user("alice", profiles={"im": "alice"})
    app = Octomate(
        config=OctomateConfig.model_validate(
            {
                "providers": {
                    "team": {
                        "type": "openai",
                        "api_key": "synthetic",
                        "models": {
                            "custom": {"efforts": ["high"], "default_effort": "high"}
                        },
                    }
                }
            }
        )
    )
    app.connect(FakeAgent(id="inkling"))
    child = app.connect(FakeAgent(id="other"))
    child.injected_models["team:custom"] = "custom"
    app.connect(
        FakeChannelTentacle(
            config=ChannelConfig(type="fake", agents=["inkling", "other"])
        )
    )
    gate, agents, conversations, ctx = await _gate(host=app, agents=app.agents)
    profile = await app.users.profile("im", "alice")
    assert profile is not None
    thread = await app.threads.ensure(ADDRESS, owner_id=owner.id)
    parent = await conversations.ensure(thread.id, agent_tentacle_id="inkling")
    ctx["parent_id"] = parent.id
    gate = replace(
        gate,
        thread_id=thread.id,
        threads=app.threads,
        user_profile=profile,
        channels=app.channels,
        channel_routes=None,
        preferences=await app.invocations.prepare(
            owner.id, agents, {"other": {"provider": "team"}}
        ),
    )
    [route] = gate.other_routes
    assert route.model == "team:custom"
    assert route.meta.efforts == ("high",)
    with pytest.raises(GatewayRefusal, match="does not accept effort"):
        await gate.commission(
            **ctx,
            name="audit",
            agent_id="other",
            model=route.model,
            effort="low",
            brief="Audit.",
        )
    await gate.commission(
        **ctx, name="audit", agent_id="other", model=route.model, brief="Audit."
    )
    [turn] = child.turns
    assert turn.invocation.provider is app.providers.providers["team"]
    assert (turn.model, turn.effort) == ("custom", "high")


async def test_commission_inherits_the_parent_owner_in_a_project(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    owner = await a_user("alice", profiles={"im": "alice"})
    project = a_project(root, owner_id=owner.id)
    app = Octomate(
        config=OctomateConfig(
            habitats={"native": NativeHabitatConfig(), "other": NativeHabitatConfig()}
        )
    )
    selected = HabitatPreferences(name="other", mode="native")
    await app.users.update_preferences(
        owner.id, {"agents": {"claude": {"habitat": selected}}}
    )
    app.workspaces.projects = await a_registry(project)
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id="im",
            chat_type="thread",
            chat_id="shared",
            channel_thread_id="turn",
        ),
        project=project,
        owner_id=owner.id,
    )
    gate, agents, conversations, ctx = await _gate(
        host=app,
        agents={
            "inkling": cast(AgentTentacle[Any, Any], FakeAgent(id="inkling")),
            "claude": cast(
                AgentTentacle[Any, Any],
                FakeAgent(id="claude", octomate=app),
            ),
        },
    )
    gate.thread_id = thread.id
    gate.threads = app.threads
    profile = await app.users.profile("im", "alice")
    assert profile is not None
    gate = replace(gate, user_profile=profile)
    parent = await conversations.ensure(thread.id, agent_tentacle_id="inkling")
    ctx["parent_id"] = parent.id
    parent_workspace = await app.workspaces.resolve(thread.id, project, owner.id)
    async with app.nerves.events.subscribe(UserTopic(owner.id)) as events:
        result = await gate.commission(
            **ctx, name="audit", agent_id="claude", model="opus", brief="Audit."
        )
        started, settled = [
            impulse.event
            for impulse in held(events)
            if isinstance(impulse.event, SubagentStartedEvent | SubagentSettledEvent)
        ]
    assert isinstance(started, SubagentStartedEvent)
    assert isinstance(settled, SubagentSettledEvent)
    assert started.conversation is not None
    assert started.conversation.name == "audit"
    assert started.conversation.parent_conversation_id == parent.id
    assert started.conversation == settled.conversation
    assert started.invocation_id == settled.invocation_id == "call-1"
    assert settled.status == "completed"
    assert not settled.response
    assert result == "handled"
    child = agents["claude"]
    assert isinstance(child, FakeAgent)
    [turn] = child.turns
    assert turn.session is None
    assert turn.invocation.owner_id == owner.id
    assert turn.invocation.habitat.config is app.habitats.pool(selected.name).config
    assert turn.invocation.habitat.mode == selected.mode
    assert turn.invocation.thread_id == thread.id
    assert turn.invocation.workspace.storage.path.is_dir()
    assert all(
        volume.owner_id == owner.id
        for volume in turn.invocation.workspace.storage.volumes
    )
    assert [volume.id for volume in turn.invocation.workspace.storage.volumes] == [
        volume.id for volume in parent_workspace.volumes
    ]
