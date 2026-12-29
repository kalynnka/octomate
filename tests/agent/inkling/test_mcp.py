"""Inkling uses the served MCP contract with user credentials and core-owned scope."""

import json
from collections.abc import AsyncIterator
from contextlib import nullcontext
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from pydantic import JsonValue
from pydantic_ai.capabilities import Toolset
from pydantic_ai.messages import ModelMessage, ToolReturnPart
from pydantic_ai.models.function import (
    AgentInfo,
    DeltaToolCall,
    DeltaToolCalls,
    FunctionModel,
)
from pydantic_ai.models.test import TestModel
from pydantic_ai.tools import DeferredToolRequests
from pydantic_ai.toolsets import FunctionToolset
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config.base import OctomateConfig
from octomate.events import TodoSnapshotEvent
from octomate.managers.gateway import OctomateSession
from octomate.managers.todos import TodoManager
from octomate.mcp.gateway import CONVERSATION_HEADER
from octomate.nerve import Nerves
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.messages import ModelRequest
from octomate.schemas.segments import MessageSegment
from octomate.schemas.triage import AgentRoute
from octomate.tentacles.agent import AgentDeps
from octomate.types.model import ModelMeta
from tentacles.inkling import InklingTentacle
from tentacles.inkling.agent import Agent
from tentacles.inkling.base import InklingOutput
from tests.support.agents import FakeAgent, inkling_config
from tests.support.invocations import invocation_for
from tests.support.managers import FakeConversationManager, host_with_conversations
from tests.support.mcp import served_inkling_mcp
from tests.support.users import a_api_key, a_user, an_owned_profile, auth_config
from tests.tools.test_mcp_serving import over, served


async def a_turn(*, authenticated: bool = True) -> tuple[Octomate, OctomateSession]:
    owner = await a_user("alice", profiles={"im": "alice"})
    host = Octomate(
        config=OctomateConfig(auth=auth_config() if authenticated else None)
    )
    address = ChannelAddress(
        channel_tentacle_id="im", chat_type="dm", chat_id="alice", user_id="alice"
    )
    thread = await host.threads.ensure(address, owner_id=owner.id)
    conversation = await host.conversations.ensure(
        thread.id, agent_tentacle_id="inkling"
    )
    profile = await host.users.profile("im", "alice")
    assert profile is not None
    scope = OctomateSession(
        channel_routes={},
        current_agent_id="inkling",
        conversation_id=conversation.id,
        thread_id=thread.id,
        conversation_address=address,
        user_profile=profile,
        nerves=host.nerves,
        files=host.files,
        invocations=host.invocations,
        projects=host.projects,
        threads=host.threads,
        users=host.users,
    )
    return host, scope


@pytest.mark.parametrize("with_mcp", [False, True])
async def test_inkling_streams_local_todos_independently_of_mcp(
    with_mcp: bool,
    in_memory_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, scope = await a_turn()
    steps = iter(
        (
            ("load_capability", {"id": "todos"}),
            (
                "add_todo",
                {
                    "content": "Check the boundary",
                    "active_form": "Checking the boundary",
                },
            ),
        )
    )
    offered: list[list[str]] = []

    async def respond(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        offered.append([tool.name for tool in info.function_tools])
        call = next(steps, None)
        if call is not None:
            name, arguments = call
            yield {0: DeltaToolCall(name=name, json_args=json.dumps(arguments))}
        else:
            yield "Done"

    model = FunctionModel(stream_function=respond, model_name="scripted")
    agent: Agent[AgentDeps, InklingOutput] = Agent(
        model,
        deps_type=AgentDeps,
        output_type=[str, list[MessageSegment], DeferredToolRequests],
    )
    inkling = InklingTentacle(
        "inkling",
        host,
        config=inkling_config("scripted"),
        agent=agent,
        deps=host.managers,
    )
    assert scope.thread_id is not None
    assert scope.conversation_address is not None
    async with (
        served_inkling_mcp(host, monkeypatch) if with_mcp else nullcontext(),
        inkling,
        host.gateway.driving(scope) if with_mcp else nullcontext(),
        invocation_for(
            inkling,
            conversation_address=scope.conversation_address,
            thread_id=scope.thread_id,
            conversation_id=scope.conversation_id,
            owner_id=scope.user_profile.user_id,
        ) as invocation,
        inkling.run_stream_events(
            "Make a plan",
            invocation=invocation,
            conversation_address=scope.conversation_address,
        ) as stream,
    ):
        snapshots = [
            event async for event in stream if isinstance(event, TodoSnapshotEvent)
        ]
    assert "add_todo" not in offered[0]
    assert "add_todo" in offered[1]
    assert ("gateway_inspect" in offered[0]) is with_mcp
    [created] = snapshots
    assert scope.conversation_id is not None
    assert created.conversation_id == scope.conversation_id
    persisted = await TodoManager().list_todos(scope.conversation_id)
    assert [todo.ref for todo in persisted] == [created.items[0].ref]
    assert host.auth is not None
    assert scope.user_profile.user_id is not None
    assert await host.auth.list_api_keys(scope.user_profile.user_id) == []


async def test_anonymous_inkling_run_does_not_mount_core_mcp_tools() -> None:
    seen: list[str] = []

    async def respond(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str]:
        seen.extend(tool.name for tool in info.function_tools)
        yield "Bare agent"

    host = host_with_conversations(conversations=FakeConversationManager())
    model = FunctionModel(stream_function=respond, model_name="scripted")
    agent: Agent[AgentDeps, InklingOutput] = Agent(
        model,
        deps_type=AgentDeps,
        output_type=[str, list[MessageSegment], DeferredToolRequests],
    )
    inkling = InklingTentacle(
        "inkling",
        host,
        config=inkling_config("scripted"),
        agent=agent,
        deps=host.managers,
    )
    scope = OctomateSession(
        user_profile=an_owned_profile(),
        nerves=Nerves(),
        channel_routes={},
        current_agent_id="inkling",
        files=host.files,
        projects=host.projects,
        threads=host.threads,
        users=host.users,
    )
    async with invocation_for(
        inkling,
        conversation_address=ChannelAddress(
            channel_tentacle_id="im",
            chat_type="dm",
            chat_id="anonymous",
            user_id="anonymous",
        ),
        thread_id=uuid7(),
        conversation_id=scope.conversation_id,
    ) as invocation:
        result = await inkling.run(
            "Hello",
            invocation=invocation,
            conversation_address=ChannelAddress(
                channel_tentacle_id="im",
                chat_type="dm",
                chat_id="anonymous",
                user_id="anonymous",
            ),
        )
    assert result.output == "Bare agent"
    assert seen == []


async def test_registered_inkling_run_requires_configured_authentication(
    in_memory_engine: AsyncEngine,
) -> None:
    host, scope = await a_turn(authenticated=False)
    inkling = InklingTentacle(
        "inkling",
        host,
        config=inkling_config("test"),
        models={"test": TestModel()},
        deps=host.managers,
    )
    assert scope.thread_id is not None
    assert scope.conversation_address is not None

    async with host.gateway.driving(scope):
        with pytest.raises(ValueError, match="require configured authentication"):
            async with invocation_for(
                inkling,
                conversation_address=scope.conversation_address,
                thread_id=scope.thread_id,
                conversation_id=scope.conversation_id,
                owner_id=scope.user_profile.user_id if scope.user_profile else None,
            ) as invocation:
                await inkling.run(
                    "Use my tools",
                    invocation=invocation,
                    conversation_address=scope.conversation_address,
                )


async def test_mcp_accomplices_leave_parent_run_attribution_to_core_persistence(
    in_memory_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, initial = await a_turn()
    child = FakeAgent(
        id="claude", octomate=host, injected_models={"opus": "fake-model"}
    )
    host.connect(child)
    child.reception_output = "Three findings"
    scope = replace(
        initial,
        agents={"claude": child},
        channel_routes={
            "im": [
                AgentRoute(
                    agent_id="claude",
                    model="opus",
                    meta=ModelMeta(description="audit", efforts=()),
                )
            ]
        },
    )
    assert scope.user_profile is not None
    owner = await host.users.owner(scope.user_profile)
    assert owner is not None
    await a_api_key(owner, "agent-token", scopes=["mcp"])
    linked = AsyncMock()
    monkeypatch.setattr(host.conversations, "link_parent_run", linked)

    async with (
        served(host),
        host.gateway.driving(scope),
        over(
            host,
            host,
            {
                "Authorization": "Bearer agent-token",
                CONVERSATION_HEADER: str(scope.conversation_id),
            },
        ) as client,
    ):
        result = await client.call_tool(
            "gateway_commission",
            {
                "name": "audit",
                "agent_id": "claude",
                "model": "opus",
                "brief": "Audit the boundary",
            },
            meta={"tool_call_id": "call-commission", "run_id": "untrusted-parent"},
        )
        assert result.data == "Three findings"
        assert linked.call_args.kwargs["parent_run_id"] is None
        assert linked.call_args.kwargs["parent_tool_call_id"] == "call-commission"
        assert child.turns[0].thread_id == scope.thread_id
        await client.call_tool(
            "gateway_whisper",
            {"name": "audit", "message": "Check again"},
            meta={"tool_call_id": "call-whisper"},
        )
        assert child.turns[-1].prompt == "Check again"
        assert linked.call_args.kwargs["parent_tool_call_id"] == "call-whisper"
        assert linked.call_args.kwargs["parent_run_id"] is None
        await client.call_tool(
            "gateway_whisper",
            {"name": "audit", "message": "No call identity"},
        )
        assert child.turns[-1].prompt == "No call identity"
        assert linked.call_args.kwargs["parent_tool_call_id"] is None


@pytest.mark.parametrize("outcome", ["complete", "resume", "error"])
async def test_mcp_accomplices_link_to_the_run_that_returns_their_tool_result(
    in_memory_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    host, initial = await a_turn()

    async def report(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str]:
        yield "Child report"

    child = InklingTentacle(
        "helper",
        host,
        config=inkling_config("test", gateway=False),
        models={"test": FunctionModel(stream_function=report)},
        deps=host.managers,
    )
    host.connect(child)
    scope = replace(
        initial,
        agents={"helper": child},
        channel_routes={
            "im": [
                AgentRoute(
                    agent_id="helper",
                    model="test",
                    meta=ModelMeta(description="audit", efforts=()),
                )
            ]
        },
    )
    calls: list[tuple[str, dict[str, JsonValue], str]] = [
        (
            "gateway_commission",
            {"name": "audit", "agent_id": "helper", "model": "test", "brief": "Audit"},
            "call-commission",
        )
    ]
    if outcome == "resume":
        calls.extend(
            [
                ("approve_step", {}, "call-approval"),
                (
                    "gateway_whisper",
                    {"name": "audit", "message": "Follow up"},
                    "call-whisper",
                ),
            ]
        )
    steps = iter(calls)

    async def respond(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        call = next(steps, None)
        if call is None:
            if outcome == "error":
                raise RuntimeError("model failed after commissioning")
            yield "Done"
            return
        name, arguments, tool_call_id = call
        yield {
            0: DeltaToolCall(
                name=name, json_args=json.dumps(arguments), tool_call_id=tool_call_id
            )
        }

    def approve_step() -> str:
        """Continue after approval."""
        return "Approved"

    model = FunctionModel(stream_function=respond)
    agent: Agent[AgentDeps, InklingOutput] = Agent(
        model,
        deps_type=AgentDeps,
        output_type=[str, list[MessageSegment], DeferredToolRequests],
        capabilities=[Toolset(FunctionToolset([approve_step], requires_approval=True))],
    )
    inkling = InklingTentacle(
        "inkling",
        host,
        config=inkling_config("test", permission_mode="bypassPermissions"),
        agent=agent,
        deps=host.managers,
    )
    assert scope.thread_id is not None
    assert scope.conversation_address is not None
    assert scope.conversation_id is not None
    async with served_inkling_mcp(host, monkeypatch), host.gateway.driving(scope):
        with (
            pytest.raises(RuntimeError, match="model failed")
            if outcome == "error"
            else nullcontext()
        ):
            async with invocation_for(
                inkling,
                conversation_address=scope.conversation_address,
                thread_id=scope.thread_id,
                conversation_id=scope.conversation_id,
                owner_id=scope.user_profile.user_id if scope.user_profile else None,
            ) as invocation:
                await inkling.run(
                    "Delegate the audit",
                    invocation=invocation,
                    conversation_address=scope.conversation_address,
                )

    parent = await host.conversations.get(scope.conversation_id)
    owners = {
        part.tool_call_id: run.id
        for run in parent.runs
        for message in run.messages
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, ToolReturnPart)
    }
    [accomplice] = await host.conversations.subagents(scope.conversation_id)
    stored = await host.conversations.get(accomplice.id)
    expected = {"call-commission"}
    if outcome == "resume":
        expected.add("call-whisper")
        assert owners["call-commission"] != owners["call-whisper"]
    assert {run.parent_tool_call_id for run in stored.runs} == expected
    for run in stored.runs:
        assert run.parent_tool_call_id is not None
        assert run.parent_run_id == owners[run.parent_tool_call_id]
