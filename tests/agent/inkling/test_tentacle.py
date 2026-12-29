"""InklingTentacle run entrypoints driving the real react graph against
scripted FunctionModels (no real LLM call)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from typing import Literal, cast
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import UUID7
from pydantic_ai import (
    AgentRunResult,
    AgentRunResultEvent,
    BinaryContent,
    RunContext,
    ToolDenied,
    UploadedFile,
)
from pydantic_ai.capabilities import AbstractCapability, Toolset
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.models.function import (
    AgentInfo,
    DeltaToolCall,
    DeltaToolCalls,
    FunctionModel,
)
from pydantic_ai.models.test import TestModel
from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults
from pydantic_ai.toolsets import FunctionToolset
from pydantic_graph import GraphRunContext
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import ChannelConfig
from octomate.config.base import OctomateConfig
from octomate.database import async_session
from octomate.events import ActionBatchEvent, RunReadyEvent
from octomate.managers.gateway import OctomateSession
from octomate.nerve import Nerves
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.deferred import (
    DeferredActionCollection,
    DeferredApproval,
)
from octomate.schemas.events import MessageEvent
from octomate.schemas.runs import AgentRun
from octomate.schemas.segments import MessageSegment, Segment, TextSegment
from octomate.schemas.triage import TELEPORT_DEFER_KIND
from octomate.signals import DrivenAwakeSignal
from octomate.tentacles.agent import AgentDeps
from octomate.tentacles.stream import ReactStreamEvent
from octomate.types.deferred import ASK_DEFERR_KIND
from octomate.types.permissions import InklingPermissionMode
from tentacles.inkling import (
    InklingTentacle,
)
from tentacles.inkling.agent import Agent
from tentacles.inkling.base import InklingDeferrals, InklingOutput
from tentacles.inkling.capabilities.ask import AskCapability
from tentacles.inkling.capabilities.todos import TodoCapability
from tentacles.inkling.deferred import DeclineResolver, PostureResolver
from tentacles.inkling.ink import InklingInk
from tentacles.inkling.prompts import SYSTEM_PROMPT
from tentacles.inkling.react import (
    ReactDeps,
    ReactState,
    ResolveDeferred,
    RunAgent,
)
from tests.support.agents import (
    ScriptedOutput,
    ScriptedTurn,
    build_scripted_agent,
    emit_scripted_turn,
    inkling_config,
)
from tests.support.channels import FakeChannelTentacle, MainOnlyChannelTentacle
from tests.support.invocations import invocation_for
from tests.support.managers import (
    FakeConversation,
    FakeConversationManager,
    FakeThreadManager,
    a_workspace_manager,
    host_with_conversations,
)
from tests.support.mcp import core_tool_capabilities, served_inkling_mcp
from tests.support.nerve import interrupt_and_wait
from tests.support.users import a_user, an_owned_profile, auth_config

type InklingTestEvent = ReactStreamEvent[ScriptedOutput]


def _inkling_agent() -> Agent[AgentDeps, InklingOutput]:
    threads = FakeThreadManager()
    return Agent(
        TestModel(),
        deps_type=AgentDeps,
        name="octomate-inkling",
        output_type=[str, list[MessageSegment], DeferredToolRequests],
        capabilities=[
            AskCapability(),
            *core_tool_capabilities(
                OctomateSession(
                    user_profile=an_owned_profile(),
                    nerves=Nerves(),
                    channel_routes={},
                    current_agent_id="inkling",
                    files=threads.files,
                    projects=a_workspace_manager().projects,
                    threads=threads,
                    users=threads.users,
                )
            ),
        ],
        system_prompt=SYSTEM_PROMPT,
    )


@dataclass
class StubSuspender:
    suspended: list[DeferredToolRequests] = field(default_factory=list)

    async def suspend(self, requests: DeferredToolRequests) -> ActionBatchEvent | None:
        self.suspended.append(requests)
        return None

    async def pause(
        self, requests: DeferredToolRequests, *, batch_id: UUID7
    ) -> ActionBatchEvent:
        raise AssertionError("an Inkling run suspends; it never pauses live")

    async def request(self, requests: DeferredToolRequests) -> ActionBatchEvent:
        raise AssertionError("an Inkling run suspends; it never defers while running")


@dataclass
class UsageLimitProbe(AbstractCapability[AgentDeps]):
    request_limit: int | None = None

    async def before_model_request(
        self,
        ctx: RunContext[AgentDeps],
        request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        if ctx.usage_limits is None:
            raise RuntimeError("agent run has no usage limits")
        self.request_limit = ctx.usage_limits.request_limit
        return request_context


_THREAD = uuid7()


def _test_conversation_address() -> ChannelAddress:
    return ChannelAddress(
        channel_tentacle_id="test",
        chat_type="dm",
        chat_id="test",
        user_id="test",
    )


# The loop tests run str-output agents through the graph (they exercise loop
# mechanics, not inkling's reply contract), so the calls below pin output_type
# back to text explicitly.
STR_OUTPUT: list[type[str] | type[DeferredToolRequests]] = [str, DeferredToolRequests]


def _tentacle(
    agent: Agent[AgentDeps, ScriptedOutput],
    conversations: FakeConversationManager,
    *,
    permission_mode: InklingPermissionMode = "default",
) -> InklingTentacle:
    host = host_with_conversations(conversations=conversations)
    return InklingTentacle(
        "inkling",
        host,
        config=inkling_config("test", permission_mode=permission_mode),
        agent=cast(Agent[AgentDeps, InklingOutput], agent),
        deps=host.managers,
    )


def _boom_agent() -> Agent[AgentDeps, ScriptedOutput]:
    async def boom(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        raise RuntimeError("model boom")
        yield ""  # pragma: no cover - marks this an async generator

    return Agent(
        FunctionModel(stream_function=boom, model_name="scripted"),
        deps_type=AgentDeps,
        output_type=[str, DeferredToolRequests],
        capabilities=[AskCapability()],
        system_prompt=SYSTEM_PROMPT,
    )


@pytest.mark.parametrize("configured", ["default", "bypassPermissions"])
@pytest.mark.parametrize("override", [None, "dontAsk"])
async def test_run_records_its_model_and_effective_permission(
    configured: InklingPermissionMode, override: InklingPermissionMode | None
) -> None:
    agent, _ = build_scripted_agent(["done"])
    conversations = FakeConversationManager()
    conversation = FakeConversation(
        thread_id=_THREAD, agent_tentacle_id="inkling", permission_mode=override
    )
    conversations.store[(_THREAD, "inkling", "")] = conversation
    tentacle = _tentacle(agent, conversations, permission_mode=configured)

    async with invocation_for(
        tentacle, conversation_address=_test_conversation_address(), thread_id=_THREAD
    ) as invocation:
        await tentacle.run(
            "go",
            conversation_address=_test_conversation_address(),
            invocation=invocation,
            output_type=STR_OUTPUT,
        )

    [run] = conversation.runs
    assert run.model_name == "scripted"
    assert run.permission_mode == (override or configured)


@pytest.mark.parametrize("window", [None, 262144])
async def test_run_records_the_resolved_models_context_capacity(
    window: int | None,
) -> None:
    agent, _ = build_scripted_agent(["done"])
    conversations = FakeConversationManager()
    tentacle = _tentacle(agent, conversations)
    async with invocation_for(
        tentacle, conversation_address=_test_conversation_address(), thread_id=_THREAD
    ) as invocation:
        await tentacle.run(
            "go",
            conversation_address=_test_conversation_address(),
            invocation=replace(
                invocation,
                model=TestModel(call_tools=[], profile={"context_window": window}),
            ),
            output_type=STR_OUTPUT,
        )
    [conversation] = conversations.store.values()
    run = conversation.runs[-1]
    assert run.context_window == window
    [(_, _, messages)] = conversations.runs
    last = messages[-1]
    assert isinstance(last, ModelResponse)
    assert run.context_used == last.usage.input_tokens
    assert run.context_used is not None
    assert run.context_used > 0


@pytest.mark.parametrize("effort", ["minimal", "low", "medium", "high", "xhigh", "max"])
async def test_inkling_keeps_pydantic_ai_effort_names(effort: str) -> None:
    agent, _ = build_scripted_agent(["done"])
    tentacle = _tentacle(agent, FakeConversationManager())

    async with invocation_for(
        tentacle, conversation_address=_test_conversation_address(), thread_id=_THREAD
    ) as invocation:
        result = await tentacle.run(
            "go",
            conversation_address=_test_conversation_address(),
            invocation=replace(invocation, effort=effort),
            output_type=STR_OUTPUT,
        )

    assert result.output == "done"


@pytest.mark.parametrize("effort", ["none", "ultra"])
async def test_inkling_rejects_other_harness_efforts(effort: str) -> None:
    agent, script = build_scripted_agent(["done"])
    tentacle = _tentacle(agent, FakeConversationManager())

    with pytest.raises(ValueError, match="Input should be"):
        async with invocation_for(
            tentacle,
            conversation_address=_test_conversation_address(),
            thread_id=_THREAD,
        ) as invocation:
            await tentacle.run(
                "go",
                conversation_address=_test_conversation_address(),
                invocation=replace(invocation, effort=effort),
                output_type=STR_OUTPUT,
            )

    assert script.cursor == 0


async def test_inkling_loop_emits_deferred_question_batch() -> None:
    agent, script = build_scripted_agent(
        [
            ScriptedTurn(
                tool_name="ask_questions",
                args={
                    "questions": [
                        {
                            "question": "what's your name?",
                            "choices": ["Ada", "Grace"],
                            "hint": "Pick or type the name to use.",
                        },
                    ]
                },
                tool_call_id="call_ask_1",
            ),
        ]
    )

    captured_events: list[InklingTestEvent] = []
    conversations = FakeConversationManager()
    tentacle = _tentacle(agent, conversations)
    async with (
        invocation_for(
            tentacle,
            conversation_address=_test_conversation_address(),
            thread_id=_THREAD,
        ) as invocation,
        tentacle.run_stream_events(
            "hi octomate",
            conversation_address=_test_conversation_address(),
            invocation=invocation,
            output_type=STR_OUTPUT,
        ) as stream,
    ):
        async for event in stream:
            captured_events.append(event)

    result_events = [
        event for event in captured_events if isinstance(event, AgentRunResultEvent)
    ]
    assert len(result_events) == 1

    output = result_events[-1].result.output
    assert isinstance(output, DeferredToolRequests)
    assert len(output.calls) == 1
    call = output.calls[0]
    assert call.tool_name == "ask_questions"
    assert call.args_as_dict()["questions"][0]["question"] == "what's your name?"

    assert captured_events, "graph output should stream pydantic events"

    assert script.cursor == 1
    assert len(conversations.runs) == 1
    assert all(run[1].startswith("react:") for run in conversations.runs)


async def test_decline_resolver_denies_approvals_and_answers_calls() -> None:
    requests = DeferredToolRequests(
        calls=[ToolCallPart(tool_name="ask_questions", args={}, tool_call_id="c1")],
        approvals=[ToolCallPart(tool_name="dangerous", args={}, tool_call_id="a1")],
    )

    results = await DeclineResolver().resolve(requests)

    denied = results.approvals["a1"]
    assert isinstance(denied, ToolDenied)
    assert "no user" in denied.message
    assert "no user" in cast(str, results.calls["c1"])


@pytest.mark.parametrize("approve", [True, False])
async def test_a_posture_resolver_answers_approvals_and_questions_only(
    approve: bool,
) -> None:
    """The two things a posture speaks about, and nothing else."""
    resolver = PostureResolver(approve=approve, message="you decide")
    questions = DeferredToolRequests(
        calls=[ToolCallPart(tool_name="ask_questions", args={}, tool_call_id="c1")],
        approvals=[ToolCallPart(tool_name="dangerous", args={}, tool_call_id="a1")],
        metadata={"c1": {"kind": ASK_DEFERR_KIND}},
    )

    results = await resolver.resolve(questions)

    assert results.calls["c1"] == "you decide"
    if approve:
        assert results.approvals["a1"] is True
    else:
        denied = results.approvals["a1"]
        assert isinstance(denied, ToolDenied)
        assert denied.message == "you decide"

    # A teleport, and a deferral arriving with no declared kind at all, are neither an
    # approval nor a question. The resolver walks past both, which leaves the batch
    # short of an answer — and a short batch is the suspender's, not the loop's.
    for unowned, metadata in (
        ("teleport", {"kind": TELEPORT_DEFER_KIND, "hint": "over here"}),
        ("mystery", {}),
    ):
        mixed = DeferredToolRequests(
            calls=[
                ToolCallPart(tool_name="ask_questions", args={}, tool_call_id="c1"),
                ToolCallPart(tool_name=unowned, args={}, tool_call_id="c2"),
            ],
            metadata={"c1": {"kind": ASK_DEFERR_KIND}, "c2": metadata},
        )

        partial = await resolver.resolve(mixed)

        assert set(partial.calls) == {"c1"}


async def test_a_bypassing_conversation_resolves_in_process_with_a_human_present() -> (
    None
):
    """An interactive run normally parks its deferrals for a card. Under
    `bypassPermissions` the conversation has said it wants no gate, so the question is
    answered in-process — the agent is told to decide — and the run continues to a
    final answer instead."""
    agent, script = build_scripted_agent(
        [
            ScriptedTurn(
                tool_name="ask_questions",
                args={"questions": [{"question": "what's your name?"}]},
                tool_call_id="call_ask_1",
            ),
            "proceeding without answers",
        ]
    )
    conversations = FakeConversationManager()
    conversations.store[(_THREAD, "inkling", "")] = FakeConversation(
        thread_id=_THREAD,
        agent_tentacle_id="inkling",
        permission_mode="bypassPermissions",
    )
    tentacle = _tentacle(agent, conversations)

    async with invocation_for(
        tentacle, conversation_address=_test_conversation_address(), thread_id=_THREAD
    ) as invocation:
        result = await tentacle.run(
            "hi octomate",
            conversation_address=_test_conversation_address(),
            invocation=invocation,
            output_type=STR_OUTPUT,
        )

    assert result.output == "proceeding without answers"
    assert script.cursor == 2
    recorded = str(conversations.store[(_THREAD, "inkling", "")].messages)
    assert "approvals go through without one" in recorded


async def test_a_dont_ask_conversation_answers_its_own_questions() -> None:
    """`dontAsk` is about the question, not the gate: a human is there, and this
    conversation said not to interrupt them, so the ask resolves in-process and the
    agent proceeds on its own judgment."""
    agent, script = build_scripted_agent(
        [
            ScriptedTurn(
                tool_name="ask_questions",
                args={"questions": [{"question": "what's your name?"}]},
                tool_call_id="call_ask_1",
            ),
            "proceeding without answers",
        ]
    )
    conversations = FakeConversationManager()
    conversations.store[(_THREAD, "inkling", "")] = FakeConversation(
        thread_id=_THREAD, agent_tentacle_id="inkling", permission_mode="dontAsk"
    )
    tentacle = _tentacle(agent, conversations)

    async with invocation_for(
        tentacle, conversation_address=_test_conversation_address(), thread_id=_THREAD
    ) as invocation:
        result = await tentacle.run(
            "hi octomate",
            conversation_address=_test_conversation_address(),
            invocation=invocation,
            output_type=STR_OUTPUT,
        )

    assert result.output == "proceeding without answers"
    assert script.cursor == 2
    # The reason names the posture rather than a missing human, since there is one.
    recorded = str(conversations.store[(_THREAD, "inkling", "")].messages)
    assert "do not want questions or approval prompts" in recorded


@pytest.mark.parametrize(
    ("mode", "interactive", "approved"),
    [
        ("default", True, False),
        ("default", True, True),
        ("bypassPermissions", True, True),
        ("dontAsk", True, False),
        ("default", False, False),
    ],
)
async def test_a_teleport_follows_the_approval_posture(
    mode: InklingPermissionMode,
    interactive: bool,
    approved: bool,
    in_memory_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Teleport declares approval; the harness decides whether to ask or resolve it."""
    agent, _ = build_scripted_agent(
        [
            ScriptedTurn(
                tool_name="gateway_teleport",
                args={"hint": "carrying on over here"},
                tool_call_id="call_tp_1",
            ),
            "Staying here.",
        ]
    )
    conversations = FakeConversationManager()
    conversations.store[(_THREAD, "inkling", "")] = FakeConversation(
        thread_id=_THREAD,
        agent_tentacle_id="inkling",
        permission_mode=mode,
    )
    await a_user("alice", profiles={"im": "alice"})
    host = host_with_conversations(
        config=OctomateConfig(auth=auth_config()), conversations=conversations
    )
    tentacle = InklingTentacle(
        "inkling",
        host,
        config=inkling_config("test"),
        agent=cast(Agent[AgentDeps, InklingOutput], agent),
        deps=host.managers,
    )
    suspender = StubSuspender()
    profile = await host.users.profile("im", "alice")
    assert profile is not None
    session = OctomateSession(
        nerves=Nerves(),
        channel_routes={},
        current_agent_id="inkling",
        conversation_id=conversations.store[(_THREAD, "inkling", "")].id,
        user_profile=profile,
        channels={"im": FakeChannelTentacle()},
        conversation_address=ChannelAddress(
            channel_tentacle_id="im", chat_type="dm", chat_id="alice", user_id="alice"
        ),
        files=host.files,
        projects=host.projects,
        threads=host.threads,
        users=host.users,
    )

    async with served_inkling_mcp(host, monkeypatch), host.gateway.driving(session):
        async with invocation_for(
            tentacle,
            conversation_address=_test_conversation_address(),
            thread_id=_THREAD,
            conversation_id=session.conversation_id,
        ) as invocation:
            result = await tentacle.run(
                "take this elsewhere",
                conversation_address=_test_conversation_address(),
                invocation=invocation,
                output_type=STR_OUTPUT,
                deferred_suspender=suspender,
                interactive=interactive,
            )

        if not interactive or mode == "dontAsk":
            assert result.output == "Staying here."
            assert suspender.suspended == []
            assert session.decision is None
            return

        [suspended] = suspender.suspended
        if mode == "bypassPermissions":
            assert session.decision is not None
            assert suspended.approvals == []
            assert [call.tool_name for call in suspended.calls] == ["gateway_teleport"]
            assert suspended.metadata["call_tp_1"]["kind"] == TELEPORT_DEFER_KIND
            return

        assert suspended.calls == []
        assert [call.tool_name for call in suspended.approvals] == ["gateway_teleport"]
        assert session.decision is None
        [action] = DeferredActionCollection.validate_python(suspended)
        assert isinstance(action, DeferredApproval)
        assert action.args.tool_name == "gateway_teleport"
        assert action.args.args["hint"] == "carrying on over here"

        async with invocation_for(
            tentacle,
            conversation_address=_test_conversation_address(),
            thread_id=_THREAD,
            conversation_id=session.conversation_id,
        ) as invocation:
            result = await tentacle.run(
                None,
                conversation_address=_test_conversation_address(),
                invocation=invocation,
                output_type=STR_OUTPUT,
                deferred_suspender=suspender,
                deferred_tool_results=DeferredToolResults(
                    approvals={"call_tp_1": approved}, metadata=suspended.metadata
                ),
            )
        if approved:
            assert session.decision is not None
            assert isinstance(result.output, DeferredToolRequests)
            assert result.output.metadata["call_tp_1"]["kind"] == TELEPORT_DEFER_KIND
        else:
            assert session.decision is None
            assert result.output == "Staying here."


@pytest.mark.usefixtures("in_memory_engine")
async def test_a_question_batched_with_a_teleport_suspends_whole() -> None:
    """The normal approval flow presents the question and teleport approval together."""

    threads = FakeThreadManager()

    async def both(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        yield {
            0: DeltaToolCall(
                name="ask_questions",
                json_args=json.dumps({"questions": [{"question": "which one?"}]}),
                tool_call_id="call_ask_1",
            ),
            1: DeltaToolCall(
                name="gateway_teleport",
                json_args=json.dumps({"hint": "carrying on over here"}),
                tool_call_id="call_tp_1",
            ),
        }

    agent: Agent[AgentDeps, ScriptedOutput] = Agent(
        FunctionModel(stream_function=both, model_name="scripted"),
        deps_type=AgentDeps,
        output_type=[str, DeferredToolRequests],
        capabilities=[
            AskCapability(),
            *core_tool_capabilities(
                OctomateSession(
                    user_profile=an_owned_profile(),
                    nerves=Nerves(),
                    channel_routes={},
                    current_agent_id="inkling",
                    channels={"im": FakeChannelTentacle()},
                    conversation_address=ChannelAddress(
                        channel_tentacle_id="im",
                        chat_type="dm",
                        chat_id="alice",
                        user_id="alice",
                    ),
                    files=threads.files,
                    projects=a_workspace_manager().projects,
                    threads=threads,
                    users=threads.users,
                )
            ),
        ],
        system_prompt=SYSTEM_PROMPT,
    )
    conversations = FakeConversationManager()
    conversation = FakeConversation(
        thread_id=_THREAD,
        agent_tentacle_id="inkling",
        permission_mode="default",
    )
    conversations.store[(_THREAD, "inkling", "")] = conversation
    suspender = StubSuspender()

    async with invocation_for(
        _tentacle(agent, conversations),
        conversation_address=_test_conversation_address(),
        thread_id=_THREAD,
    ) as invocation:
        await _tentacle(agent, conversations).run(
            "ask me and then move us",
            conversation_address=_test_conversation_address(),
            invocation=invocation,
            output_type=STR_OUTPUT,
            deferred_suspender=suspender,
        )

    assert "approvals go through without one" not in str(conversation.messages)
    [suspended] = suspender.suspended
    assert [call.tool_name for call in suspended.calls] == ["ask_questions"]
    assert [call.tool_name for call in suspended.approvals] == ["gateway_teleport"]


@pytest.mark.parametrize(
    ("interactive", "permission_mode", "expected"),
    [
        # A human is there, so only what the posture speaks about is answered and
        # the rest of the batch is theirs.
        (True, "dontAsk", [PostureResolver]),
        (True, "bypassPermissions", [PostureResolver]),
        # `default` and an undeclared posture both fall to the human whole.
        (True, "default", []),
        (True, None, []),
        # Nobody to ask and no suspender, so a catch-all closes the chain and every
        # batch comes out covered. The posture still speaks first when there is one.
        (False, None, [DeclineResolver]),
        (False, "bypassPermissions", [PostureResolver, DeclineResolver]),
    ],
)
def test_which_deferrals_inkling_answers_itself(
    interactive: bool,
    permission_mode: str | None,
    expected: list[type[object]],
) -> None:
    conversation = FakeConversation(
        thread_id=_THREAD,
        agent_tentacle_id="inkling",
        permission_mode=permission_mode,
    )
    deferrals = InklingDeferrals(
        interactive=interactive, configured="default", fallback=None
    )

    chain = deferrals(cast("Conversation", conversation))

    assert [type(resolver) for resolver in chain] == expected


async def test_the_posture_speaks_first_and_the_catch_all_takes_what_is_left() -> None:
    """The chain's whole point, on the one batch that needs both: a bypassing
    accomplice grants its approval through the posture, and the teleport nobody has
    an opinion about is closed out by the catch-all rather than parked for a human
    who is not there."""
    conversations = FakeConversationManager()
    conversations.store[(_THREAD, "inkling", "")] = FakeConversation(
        thread_id=_THREAD,
        agent_tentacle_id="inkling",
        permission_mode="bypassPermissions",
    )
    requests = DeferredToolRequests(
        calls=[
            ToolCallPart(tool_name="ask_questions", args={}, tool_call_id="c1"),
            ToolCallPart(tool_name="teleport", args={}, tool_call_id="c2"),
        ],
        approvals=[ToolCallPart(tool_name="dangerous", args={}, tool_call_id="a1")],
        metadata={"c1": {"kind": ASK_DEFERR_KIND}, "c2": {"kind": TELEPORT_DEFER_KIND}},
    )
    node: ResolveDeferred[ScriptedOutput, None] = ResolveDeferred(
        requests=requests, result=AgentRunResult(requests)
    )
    ctx: GraphRunContext[ReactState, ReactDeps[ScriptedOutput, None]] = GraphRunContext(
        state=ReactState(
            conversation_address=_test_conversation_address(),
            conversation=await conversations.ensure(
                _THREAD, agent_tentacle_id="inkling"
            ),
        ),
        deps=ReactDeps(
            agent=cast("Agent[None, ScriptedOutput]", object()),
            conversation_manager=conversations,
            agent_deps=None,
            choose_resolvers=InklingDeferrals(
                interactive=False, configured="default", fallback=None
            ),
        ),
    )

    nxt = await node.run(ctx)

    # Covered between them, so the loop carries on rather than parking anything.
    assert isinstance(nxt, RunAgent)
    results = nxt.deferred_results
    assert results is not None
    # The posture answered first and its answers stand — the catch-all only filled
    # the gap it left.
    assert results.approvals["a1"] is True
    assert "approvals go through without one" in cast(str, results.calls["c1"])
    assert "no user to ask" in cast(str, results.calls["c2"])


async def test_a_posture_switched_mid_run_lands_on_the_next_round() -> None:
    """The whole point of reading the posture at each deferral: a switch made while
    the run is going binds the round after it, not the run after it.

    Both postures decline the ask, so what tells them apart is the reason the agent
    is given — and both reasons are in one run's history here."""
    turns: list[ScriptedTurn | str] = [
        ScriptedTurn(
            tool_name="ask_questions",
            args={"questions": [{"question": "first?"}]},
            tool_call_id="call_ask_1",
        ),
        ScriptedTurn(
            tool_name="ask_questions",
            args={"questions": [{"question": "second?"}]},
            tool_call_id="call_ask_2",
        ),
        "proceeding without answers",
    ]
    conversations = FakeConversationManager()
    conversation = FakeConversation(
        thread_id=_THREAD,
        agent_tentacle_id="inkling",
        permission_mode="bypassPermissions",
    )
    conversations.store[(_THREAD, "inkling", "")] = conversation

    turn = 0

    def switching(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        nonlocal turn
        # The console's ⇧⇥ landing between the first deferral and the second.
        if turn == 1:
            conversation.permission_mode = "dontAsk"
        current = turns[turn]
        turn += 1
        return emit_scripted_turn(current)

    agent: Agent[AgentDeps, ScriptedOutput] = Agent(
        FunctionModel(stream_function=switching, model_name="scripted"),
        deps_type=AgentDeps,
        output_type=[str, DeferredToolRequests],
        capabilities=[AskCapability()],
        system_prompt=SYSTEM_PROMPT,
    )

    async with invocation_for(
        _tentacle(agent, conversations),
        conversation_address=_test_conversation_address(),
        thread_id=_THREAD,
    ) as invocation:
        result = await _tentacle(agent, conversations).run(
            "hi octomate",
            conversation_address=_test_conversation_address(),
            invocation=invocation,
            output_type=STR_OUTPUT,
        )

    assert result.output == "proceeding without answers"
    recorded = str(conversation.messages)
    assert "approvals go through without one" in recorded
    assert "do not want questions or approval prompts" in recorded


async def test_non_interactive_run_declines_deferrals_and_continues() -> None:
    """A non-interactive inkling run resolves every deferral as a decline
    in-process — the loop continues to a final answer instead of parking a
    DeferredToolRequests output."""
    agent, script = build_scripted_agent(
        [
            ScriptedTurn(
                tool_name="ask_questions",
                args={"questions": [{"question": "what's your name?"}]},
                tool_call_id="call_ask_1",
            ),
            "proceeding without answers",
        ]
    )
    conversations = FakeConversationManager()
    tentacle = _tentacle(agent, conversations)

    async with invocation_for(
        tentacle, conversation_address=_test_conversation_address(), thread_id=_THREAD
    ) as invocation:
        result = await tentacle.run(
            "hi octomate",
            conversation_address=_test_conversation_address(),
            invocation=invocation,
            output_type=STR_OUTPUT,
            interactive=False,
        )

    assert result.output == "proceeding without answers"
    assert script.cursor == 2
    # The decline reached the model as the ask tool's return.
    recorded = str(conversations.store[(_THREAD, "inkling", "")].messages)
    assert "no user" in recorded


async def test_inkling_tentacle_invokes_suspender_on_deferred_request() -> None:
    """The real InklingTentacle -> react graph must invoke a supplied suspender
    when the run yields DeferredToolRequests (the persist+present contract)."""

    agent, _ = build_scripted_agent(
        [
            ScriptedTurn(
                tool_name="ask_questions",
                args={"questions": [{"question": "what's your name?"}]},
                tool_call_id="call_ask_1",
            ),
        ]
    )
    conversations = FakeConversationManager()
    tentacle = _tentacle(agent, conversations)
    suspender = StubSuspender()

    outputs: list[object] = []
    async with (
        invocation_for(
            tentacle,
            conversation_address=_test_conversation_address(),
            thread_id=_THREAD,
        ) as invocation,
        tentacle.run_stream_events(
            "hi octomate",
            conversation_address=_test_conversation_address(),
            invocation=invocation,
            output_type=STR_OUTPUT,
            deferred_suspender=suspender,
        ) as stream,
    ):
        async for event in stream:
            if isinstance(event, AgentRunResultEvent):
                outputs.append(event.result.output)

    assert len(suspender.suspended) == 1
    assert isinstance(suspender.suspended[0], DeferredToolRequests)
    assert suspender.suspended[0] is outputs[-1]


async def test_inkling_tentacle_stream_events_forwards_graph_events() -> None:
    agent, script = build_scripted_agent(
        [
            "all done!",
        ]
    )
    conversations = FakeConversationManager()
    tentacle = _tentacle(agent, conversations)

    captured_events: list[InklingTestEvent] = []
    async with (
        invocation_for(
            tentacle,
            conversation_address=_test_conversation_address(),
            thread_id=_THREAD,
        ) as invocation,
        tentacle.run_stream_events(
            "hi octomate",
            conversation_address=_test_conversation_address(),
            invocation=invocation,
            output_type=STR_OUTPUT,
        ) as stream,
    ):
        async for event in stream:
            captured_events.append(event)

    result_events = [
        event for event in captured_events if isinstance(event, AgentRunResultEvent)
    ]
    assert result_events
    assert result_events[-1].result.output == "all done!"
    assert isinstance(captured_events[0], RunReadyEvent)
    assert sum(isinstance(event, RunReadyEvent) for event in captured_events) == 1
    assert script.cursor == 1


async def test_inkling_startup_failure_precedes_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent, _ = build_scripted_agent(["unused"])
    tentacle = _tentacle(agent, FakeConversationManager())
    monkeypatch.setattr(agent, "iter", Mock(side_effect=RuntimeError("startup failed")))
    address = _test_conversation_address()
    async with (
        invocation_for(
            tentacle, conversation_address=address, thread_id=_THREAD
        ) as invocation,
        tentacle.run_stream_events(
            "hi octomate", conversation_address=address, invocation=invocation
        ) as stream,
    ):
        with pytest.raises(RuntimeError, match="startup failed"):
            await anext(stream)


async def test_run_resumes_via_resume_turn_when_deferred_results_passed() -> None:
    """`run` with deferred_tool_results starts the graph from ResumeTurn: the
    resolved answers feed the recorded deferral and the loop continues."""

    agent, script = build_scripted_agent(
        [
            ScriptedTurn(
                tool_name="ask_questions",
                args={"questions": [{"question": "what's your name?"}]},
                tool_call_id="call_ask_1",
            ),
            "all done!",
        ]
    )
    conversations = FakeConversationManager()
    tentacle = _tentacle(agent, conversations)

    async with invocation_for(
        tentacle, conversation_address=_test_conversation_address(), thread_id=_THREAD
    ) as invocation:
        first = await tentacle.run(
            "hi octomate",
            conversation_address=_test_conversation_address(),
            invocation=invocation,
            output_type=STR_OUTPUT,
        )
    assert isinstance(first.output, DeferredToolRequests)

    results = DeferredToolResults()
    results.calls["call_ask_1"] = ["Ada"]
    async with invocation_for(
        tentacle, conversation_address=_test_conversation_address(), thread_id=_THREAD
    ) as invocation:
        resumed = await tentacle.run(
            conversation_address=_test_conversation_address(),
            invocation=invocation,
            output_type=STR_OUTPUT,
            deferred_tool_results=results,
        )

    assert resumed.output == "all done!"
    assert script.cursor == 2
    assert len(conversations.runs) == 2


async def test_subagent_run_mounts_the_tentacle_capabilities_too() -> None:
    """An accomplice gets the tentacle's own capabilities, same as a plain run,
    plus whatever its spawner adds. `interactive=False` governs interaction, not
    what is mounted: the human-facing tools are still offered, they just decline
    in-process instead of parking a batch nobody is there to answer."""
    seen_tools: list[list[str]] = []

    async def probe(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str]:
        seen_tools.append([tool.name for tool in info.function_tools])
        yield "ok"

    agent: Agent[AgentDeps, ScriptedOutput] = Agent(
        FunctionModel(stream_function=probe, model_name="probe"),
        deps_type=AgentDeps,
        output_type=[str, DeferredToolRequests],
        system_prompt=SYSTEM_PROMPT,
    )
    conversations = FakeConversationManager()
    host = host_with_conversations(conversations=conversations)
    tentacle = InklingTentacle(
        "inkling",
        host,
        config=inkling_config("test"),
        agent=cast(Agent[AgentDeps, InklingOutput], agent),
        capabilities=[AskCapability()],
        deps=host.managers,
    )

    async with invocation_for(
        tentacle, conversation_address=_test_conversation_address(), thread_id=_THREAD
    ) as invocation:
        await tentacle.run(
            "hi",
            conversation_address=_test_conversation_address(),
            invocation=invocation,
            output_type=STR_OUTPUT,
        )
    parent = await conversations.ensure(_THREAD, agent_tentacle_id="inkling")
    child = await conversations.ensure(
        _THREAD,
        agent_tentacle_id="inkling",
        subagent_id="probe",
        parent_conversation_id=parent.id,
    )
    async with invocation_for(
        tentacle,
        conversation_address=_test_conversation_address(),
        thread_id=_THREAD,
        conversation_id=child.id,
    ) as invocation:
        await tentacle.subagent_run(
            "work the brief",
            conversation_address=_test_conversation_address(),
            invocation=invocation,
        )

    def selected_tool() -> str:
        return "probe"

    async with invocation_for(
        tentacle,
        conversation_address=_test_conversation_address(),
        thread_id=_THREAD,
        conversation_id=child.id,
    ) as invocation:
        await tentacle.subagent_run(
            "work with the selected tool",
            conversation_address=_test_conversation_address(),
            invocation=invocation,
            capabilities=[Toolset(FunctionToolset([selected_tool], id="probe"))],
        )

    interactive_tools, accomplice_tools, chosen_tools = seen_tools
    assert "ask_questions" in interactive_tools
    # The accomplice is served the same set, without having asked for any of it.
    assert accomplice_tools == interactive_tools
    # What the spawner passes is added to that set, not substituted for it — so a
    # spawner must not pass a capability the tentacle already holds, since two
    # toolsets offering one name is a hard error.
    assert "selected_tool" in chosen_tools
    assert "ask_questions" in chosen_tools


async def test_inkling_loads_local_todo_tools_without_mcp() -> None:
    offered: list[AgentInfo] = []

    async def respond_stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        offered.append(info)
        if len(offered) == 1:
            yield {0: DeltaToolCall(name="load_capability", json_args='{"id":"todos"}')}
            return
        assert any(
            isinstance(part, UserPromptPart)
            and isinstance(part.content, str)
            and "## Task management" in part.content
            for message in messages
            for part in message.parts
        )
        yield "ok"

    agent = Agent(
        FunctionModel(stream_function=respond_stream, model_name="probe"),
        deps_type=type(None),
        capabilities=[TodoCapability(conversation_id=uuid7())],
    )
    await agent.run("hi")
    initial, loaded = offered
    assert [tool.name for tool in initial.function_tools] == ["load_capability"]
    tools = {tool.name: tool for tool in loaded.function_tools}
    assert set(tools) - {"load_capability"} == {
        "read_todos",
        "write_todos",
        "add_todo",
        "update_todo_status",
        "remove_todo",
        "add_subtask",
        "set_dependency",
        "get_available_tasks",
    }
    assert set(tools["add_todo"].parameters_json_schema["properties"]) == {
        "content",
        "active_form",
    }


@pytest.mark.usefixtures("in_memory_engine")
async def test_inkling_default_output_is_segments() -> None:
    """The real inkling contract: with no output_type override the reply is a
    list of output segments (TestModel auto-generates from the segment schema)."""

    agent = _inkling_agent()
    conversations = FakeConversationManager()
    host = host_with_conversations(conversations=conversations)
    tentacle = InklingTentacle(
        "inkling",
        host,
        config=inkling_config("test"),
        agent=agent,
        deps=host.managers,
    )

    async with invocation_for(
        tentacle, conversation_address=_test_conversation_address(), thread_id=_THREAD
    ) as invocation:
        result = await tentacle.run(
            "hi octomate",
            conversation_address=_test_conversation_address(),
            invocation=replace(
                invocation,
                model=TestModel(
                    call_tools=[],
                    custom_output_args=[
                        {"type": "markdown", "data": {"text": "hello from the reef"}}
                    ],
                ),
            ),
        )

    assert isinstance(result.output, list)
    assert all(isinstance(segment, Segment) for segment in result.output)
    assert [str(segment) for segment in result.output] == ["hello from the reef"]


@pytest.mark.usefixtures("in_memory_engine")
async def test_inkling_applies_its_configured_request_limit() -> None:
    agent = _inkling_agent()
    conversations = FakeConversationManager()
    probe = UsageLimitProbe()
    host = host_with_conversations(conversations=conversations)
    tentacle = InklingTentacle(
        "inkling",
        host,
        config=inkling_config("test"),
        agent=agent,
        capabilities=[probe],
        request_limit=17,
        deps=host.managers,
    )

    async with invocation_for(
        tentacle, conversation_address=_test_conversation_address(), thread_id=_THREAD
    ) as invocation:
        await tentacle.run(
            "hi octomate",
            conversation_address=_test_conversation_address(),
            invocation=replace(invocation, model=TestModel(call_tools=[])),
            output_type=STR_OUTPUT,
        )

    assert probe.request_limit == 17


async def test_inkling_loop_propagates_graph_error_streaming() -> None:
    """A model/graph error during a streamed run must surface to the caller
    rather than be swallowed by the background graph task (which would otherwise
    cancel the consumer mid-event and mask the real error)."""

    conversations = FakeConversationManager()
    tentacle = _tentacle(_boom_agent(), conversations)

    # The block cannot shrink to one statement: what is asserted is that the error
    # escapes the streaming loop rather than the call that opened it.
    with pytest.raises(RuntimeError, match="model boom"):  # noqa: PT012
        async with (
            invocation_for(
                tentacle,
                conversation_address=_test_conversation_address(),
                thread_id=_THREAD,
            ) as invocation,
            tentacle.run_stream_events(
                "hi octomate",
                conversation_address=_test_conversation_address(),
                invocation=invocation,
            ) as stream,
        ):
            async for _ in stream:
                pass

    assert len(conversations.runs) == 1
    assert "hi octomate" in str(conversations.runs[0][2])


async def test_inkling_loop_propagates_graph_error_collected_run() -> None:
    """`run` collects graph events internally; a graph error must still surface
    to the caller rather than be lost in the background task."""

    conversations = FakeConversationManager()
    tentacle = _tentacle(_boom_agent(), conversations)

    with pytest.raises(RuntimeError, match="model boom"):
        async with invocation_for(
            tentacle,
            conversation_address=_test_conversation_address(),
            thread_id=_THREAD,
        ) as invocation:
            await tentacle.run(
                "hi octomate",
                conversation_address=_test_conversation_address(),
                invocation=invocation,
                output_type=STR_OUTPUT,
            )

    assert len(conversations.runs) == 1
    assert "hi octomate" in str(conversations.runs[0][2])


@pytest.mark.parametrize("phase", ["model", "tool"])
@pytest.mark.parametrize("target", ["thread", "invocation"])
async def test_signal_interrupts_the_model_stream(
    in_memory_engine: AsyncEngine,
    target: Literal["thread", "invocation"],
    phase: str,
) -> None:
    ready, closed = asyncio.Event(), asyncio.Event()

    async def stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        if phase == "tool" and not ready.is_set():
            yield {
                0: DeltaToolCall(name="work", json_args="{}", tool_call_id="work-stop")
            }
            return
        try:
            yield "Working"
            if phase == "model" and not ready.is_set():
                ready.set()
                await asyncio.Event().wait()
        finally:
            if phase == "model":
                closed.set()

    async def work() -> str:
        ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()
        return "finished"

    host = Octomate()
    agent = host.connect(
        InklingTentacle(
            "inkling",
            host,
            config=inkling_config("test", gateway=False),
            models={"test": FunctionModel(stream_function=stream)},
            deps=host.managers,
        )
    )
    agent.capabilities.append(Toolset(FunctionToolset([work])))
    host.connect(
        MainOnlyChannelTentacle(config=ChannelConfig(type="fake", agents=[agent.id]))
    )
    owner = await a_user("alice", profiles={"im": "alice"})
    message = MessageEvent(
        tentacle_id="im",
        chat_type="dm",
        chat_id="alice",
        user_id="alice",
        sender=an_owned_profile(user=owner),
        segments=[TextSegment(data={"text": "Work"})],
    )
    await interrupt_and_wait(
        agent, DrivenAwakeSignal([message], agent_id=agent.id), ready, target=target
    )
    assert closed.is_set()
    async with async_session() as session:
        [run] = await session.list(AgentRun)
    saved = await agent.deps.conversations.get(run.conversation_id)
    assert len(saved.runs) == 1
    assert saved.runs[0].messages
    address = DrivenAwakeSignal([message]).address
    async with invocation_for(
        agent,
        conversation_address=address,
        thread_id=saved.thread_id,
        conversation_id=saved.id,
        model="test",
    ) as invocation:
        result = await agent.run(
            "Continue",
            conversation_address=address,
            invocation=invocation,
            output_type=str,
        )
    assert result.output == "Working"
    resumed = await host.conversations.get(saved.id)
    assert len(resumed.runs) == 2


async def test_prepared_upload_is_passed_to_inklings_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[ModelMessage] = []

    async def respond(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str]:
        sent.extend(messages)
        yield "done"

    agent, _ = build_scripted_agent(["done"])
    agent.model = FunctionModel(stream_function=respond, model_name="scripted")
    conversations = FakeConversationManager()
    tentacle = _tentacle(agent, conversations)
    image = BinaryContent(data=b"image", media_type="image/png")
    uploaded = UploadedFile(
        file_id="file-image", provider_name="openai", media_type="image/png"
    )
    prepare = AsyncMock(return_value=["describe", uploaded])
    monkeypatch.setattr(InklingInk, "prepare_prompt", prepare)
    async with invocation_for(
        tentacle, conversation_address=_test_conversation_address(), thread_id=_THREAD
    ) as invocation:
        result = await tentacle.run(
            ["describe", image],
            conversation_address=_test_conversation_address(),
            invocation=invocation,
            output_type=STR_OUTPUT,
        )
    assert result.output == "done"
    prepare.assert_awaited_once_with(["describe", image], agent.model)
    assert any(
        isinstance(part, UserPromptPart) and part.content == ["describe", uploaded]
        for message in sent
        for part in message.parts
    )
    assert any(
        isinstance(part, UserPromptPart) and part.content == ["describe", image]
        for message in result.all_messages()
        for part in message.parts
    )
