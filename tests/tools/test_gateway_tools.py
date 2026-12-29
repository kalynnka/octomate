"""Shared MCP tool contracts, runtime projections, and caller-scoped behavior."""

from __future__ import annotations

import json
from contextlib import nullcontext
from dataclasses import asdict, replace
from unittest.mock import AsyncMock

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from octomate_protocol.gateway import GatewayTool
from pydantic import JsonValue
from pydantic_ai import ModelRetry, RunContext
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.config.channels import FastapiChannelConfig
from octomate.events import MessageSentEvent
from octomate.managers.files import FileManager
from octomate.managers.gateway import OctomateSession
from octomate.managers.mcp import McpManager
from octomate.managers.user import UserManager
from octomate.mcp.gateway import (
    NATIVE_TELEPORT_STARTED,
    TELEPORT_RECORDED,
    gateway_instructions,
    handoff_instructions,
)
from octomate.mcp.history import (
    HISTORY_LINE_CHARS,
    HISTORY_PAGE_LIMIT,
    HISTORY_QUERY_DESCRIPTION,
    history_instructions,
)
from octomate.mcp.proxy import SEARCH_MCP_TOOLS
from octomate.mcp.server import history_tool, octomate_instructions, octomate_mcp
from octomate.nerve import Nerve, Nerves, ThreadTopic
from octomate.schemas.conversation import ChannelAddress, ChatType
from octomate.schemas.events import MessageEvent
from octomate.schemas.segments import MarkdownSegment, TextSegment
from octomate.schemas.thread import ThreadKey
from octomate.schemas.triage import (
    AgentRoute,
    SchemeDecision,
    SummonDecision,
    TeleportDecision,
)
from octomate.schemas.user import UserProfile
from octomate.signals import NativeGatewaySignal, Signal
from octomate.tentacles.fastapi import FastapiTentacle
from octomate.types.model import ModelMeta
from tentacles.claude.mcp import sdk_tool
from tentacles.inkling.mcp import OctomateTools
from tests.support.agents import FakeAgent
from tests.support.channels import FakeChannelTentacle, RecordingSignals
from tests.support.managers import (
    FakeConversationManager,
    FakeThreadManager,
    RecordingWorkspaceManager,
    a_thread_manager,
    a_workspace_manager,
    an_invocation_manager,
    fixed_session,
)
from tests.support.mcp import core_tool_server
from tests.support.nerve import drawing, held
from tests.support.users import a_user, an_owned_profile

pytestmark = pytest.mark.usefixtures("in_memory_engine")


CLAUDE_ROUTE = AgentRoute(
    agent_id="claude",
    model="opus",
    meta=ModelMeta(description="coding work", efforts=("medium", "high")),
)

SUMMON_ARGUMENTS = {
    "agent_id": "claude",
    "model": "opus",
    "hint": "Working on it",
    "reason": "needs coding",
    "brief": "Please investigate the failing test.",
}


def a_turn(
    *, in_thread: bool = False
) -> tuple[FastMCP, OctomateSession, FakeChannelTentacle, FakeThreadManager]:
    """The gateway as a driven runtime mounts it for one turn on a group main, or in a
    thread of it — the shared surface a summon can take over: every call against one
    fixed session, delivering through the fakes handed back."""
    channel = FakeChannelTentacle()
    threads = FakeThreadManager()
    session = OctomateSession(
        user_profile=an_owned_profile(),
        channel_routes={"im": [CLAUDE_ROUTE]},
        current_agent_id="inkling",
        channels={"im": channel},
        nerves=channel.octomate.nerves,
        conversation_address=ChannelAddress(
            channel_tentacle_id="im",
            chat_type="thread" if in_thread else "group",
            chat_id="room",
            user_id="alice",
            channel_thread_id="t-1" if in_thread else None,
            shared=True,
        ),
        files=threads.files,
        projects=a_workspace_manager().projects,
        threads=threads,
        users=threads.users,
    )
    services = Octomate()
    server = octomate_mcp(
        fixed_session(session),
        threads,
        nerves=session.nerves,
        artifacts=services.artifacts,
        conversations=FakeConversationManager(),
        files=services.files,
        manager=McpManager(users=threads.users, cipher=None),
        projects=services.projects,
        skills=services.skills,
        users=threads.users,
        volumes=services.volumes,
    )
    return server, session, channel, threads


async def a_native_call(
    *, linked: bool = True
) -> tuple[
    FastMCP,
    OctomateSession,
    FakeChannelTentacle,
    FakeThreadManager,
    list[Signal],
]:
    """The gateway as the served endpoint builds it for one native call: no
    thread, no address, the session speaking for the registered user the
    verified bearer named — `linked` is whether that user has a real account
    on `im` for a destination to light up."""
    kicks: list[Signal] = []
    await a_user("luhui", profiles={"im": "alice"} if linked else {})
    users = UserManager()
    channel = FakeChannelTentacle()
    threads = FakeThreadManager()
    profile = await users.native_profile("coding", "luhui")
    assert profile is not None
    session = OctomateSession(
        channel_routes={"im": [CLAUDE_ROUTE]},
        current_agent_id="coding",
        channels={"im": channel},
        nerves=channel.octomate.nerves,
        files=threads.files,
        projects=a_workspace_manager().projects,
        threads=threads,
        users=users,
        user_profile=profile,
        native=True,
    )

    services = Octomate()
    server = octomate_mcp(
        fixed_session(session),
        threads,
        nerves=Nerves(signals=RecordingSignals(kicks)),
        artifacts=services.artifacts,
        conversations=FakeConversationManager(),
        files=services.files,
        manager=McpManager(users=threads.users, cipher=None),
        projects=services.projects,
        skills=services.skills,
        users=users,
        volumes=services.volumes,
    )
    return server, session, channel, threads, kicks


async def test_the_server_offers_the_shared_spells() -> None:
    server, _session, _channel, _threads = a_turn()

    tools = [
        tool
        for tool in await server.list_tools()
        if tool.name.startswith(("gateway_", "history_"))
    ]

    assert [tool.name for tool in tools] == [
        "gateway_inspect",
        "gateway_summon",
        "gateway_teleport",
        "gateway_scheme",
        "gateway_send",
        "gateway_commission",
        "gateway_whisper",
        "history_search",
        "history_read_before",
        "history_read_after",
    ]
    assert "gateway_dispel" not in {tool.name for tool in tools}
    assert "gateway_dismiss" not in {tool.name for tool in tools}
    assert "gateway_dispel" not in {tool.name for tool in tools}


@pytest.mark.parametrize("projection", ["mcp", "claude"])
@pytest.mark.parametrize("model", ["test", "opus"])
async def test_accomplices_run_and_resume_without_harness_specific_metadata(
    projection: str, model: str
) -> None:
    _, session, _, threads = a_turn()
    conversations = FakeConversationManager()
    assert session.conversation_address is not None
    thread_id = (await threads.ensure(session.conversation_address)).id
    parent = await conversations.ensure(
        thread_id, agent_tentacle_id=session.current_agent_id
    )
    agent = FakeAgent(
        id="research",
        injected_models={model: "selected-model"},
        conversations=conversations,
    )
    agent.adopt(RecordingWorkspaceManager())
    invocations = an_invocation_manager(session.users, agent.deps.workspaces)
    invocations.register(agent)
    agent.reception_output = "Three findings"
    session = replace(
        session,
        agents={agent.id: agent},
        invocations=invocations,
        channel_routes={
            "im": [
                AgentRoute(
                    agent_id=agent.id,
                    model=model,
                    meta=ModelMeta(description="research", efforts=("high",)),
                )
            ]
        },
        thread_id=thread_id,
        threads=threads,
        conversation_id=parent.id,
    )
    server = core_tool_server(session, conversations=conversations)
    tools = {tool.name: tool for tool in await server.list_tools()}
    calls: list[tuple[str, dict[str, JsonValue]]] = [
        (
            "gateway_commission",
            {
                "name": "audit",
                "agent_id": agent.id,
                "model": model,
                "effort": "high",
                "brief": "Audit the boundary",
            },
        ),
        ("gateway_whisper", {"name": "audit", "message": "Check again"}),
    ]
    async with Client(server) if projection == "mcp" else nullcontext() as client:
        for name, arguments in calls:
            if client is not None:
                result = await client.call_tool(name, arguments)
                assert result.data == "Three findings"
            else:
                response = await sdk_tool(tools[name], server).handler(arguments)
                assert response == {
                    "content": [{"type": "text", "text": "Three findings"}]
                }

    first, followup = agent.turns
    assert first.prompt == "Audit the boundary"
    assert first.model == "selected-model"
    assert first.effort == "high"
    assert first.interactive is False
    assert followup.prompt == "Check again"
    assert followup.conversation_id == first.conversation_id
    [child] = await conversations.subagents(parent.id)
    assert child.id == first.conversation_id
    assert child.parent_conversation_id == parent.id
    assert len(conversations.parent_links) == 2
    assert all(link[1:] == (None, None) for link in conversations.parent_links)


@pytest.mark.parametrize("name", ["gateway_commission", "gateway_whisper"])
async def test_accomplices_are_listed_but_require_an_active_conversation(
    name: str,
) -> None:
    server, _, _, _ = a_turn()
    arguments = (
        {"name": "audit", "agent_id": "claude", "model": "opus", "brief": "Work"}
        if name == "gateway_commission"
        else {"name": "audit", "message": "Continue"}
    )
    async with Client(server) as client:
        assert name in {tool.name for tool in await client.list_tools()}
        with pytest.raises(ToolError, match="require an active conversation"):
            await client.call_tool(name, arguments)


async def test_history_contracts_include_mcp_preview_limits() -> None:
    server, _session, _channel, _threads = a_turn()

    tools = {tool.name: tool for tool in await server.list_tools()}

    for name in ("history_search", "history_read_before", "history_read_after"):
        doc = tools[name].description
        assert doc is not None
        assert f"1 to {HISTORY_PAGE_LIMIT}, default 10" in doc
        assert f"{HISTORY_LINE_CHARS} characters" in doc
        assert "full-message" in doc
        limit = tools[name].parameters["properties"]["limit"]
        assert limit["minimum"] == 1
        assert limit["maximum"] == HISTORY_PAGE_LIMIT
        assert limit["default"] == 10
    client = MCPToolset(Client(server))
    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage())
    async with client:
        client_tools = await client.get_tools(ctx)
    for name, tool in client_tools.items():
        assert tool.tool_def.description == tools[name].description
        if name.startswith("history_"):
            assert (
                tool.tool_def.parameters_json_schema["properties"]["limit"]
                == (tools[name].parameters["properties"]["limit"])
            )
    # And the contract is the model-facing one, not a paraphrase.
    for name in ("gateway_summon", "gateway_commission"):
        agent_id = tools[name].parameters["properties"]["agent_id"]["description"]
        assert 'reveal="routes"' in agent_id
        assert "`inspect`" not in agent_id
    for name in ("gateway_summon", "gateway_scheme"):
        brief = tools[name].parameters["properties"]["brief"]
        assert brief["maxLength"] == 8_000
        assert "essential project context" in brief["description"]
        assert "optional background" in brief["description"]
    send = tools["gateway_send"].description or ""
    assert "`published`" in send
    assert "`delivered`" in send
    assert "`partial`" in send
    assert "`failure.segment_index`" in send
    assert "Never resend confirmed segments" in send


async def test_history_keyword_contract_reaches_agents() -> None:
    server, _, _, _ = a_turn()
    remote = await server.get_tool("history_search")
    assert remote is not None
    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage())
    client = MCPToolset(Client(server))
    async with client:
        tools = await client.get_tools(ctx)
    local = tools["history_search"].tool_def
    for schema in (local.parameters_json_schema, remote.parameters):
        assert set(schema["properties"]) == {"query", "actor_kind", "limit"}
        assert schema["required"] == ["query"]
        assert schema["properties"]["query"]["type"] == "string"
        assert schema["properties"]["query"]["description"] == HISTORY_QUERY_DESCRIPTION
        assert schema["properties"]["actor_kind"]["default"] is None
    for description in (local.description, remote.description):
        assert description is not None
        assert "Chinese, English, or mixed" in description
        assert "部署 配置" in description
        assert "fewer or different keywords" in description
        assert "every English term" not in description
        assert "spaces, punctuation, or line breaks" in description
    assert local.description == remote.description
    for instructions in (
        history_instructions(history_tool),
        octomate_instructions(),
    ):
        assert "Chinese, English, or mixed" in instructions
        assert "部署 配置" in instructions
        assert "full question" in instructions
        assert HISTORY_QUERY_DESCRIPTION in instructions


def test_gateway_instructions_use_served_names() -> None:
    mcp = gateway_instructions()
    combined = octomate_instructions()
    assert combined.startswith(mcp)
    assert "### Writing a brief" in combined
    for name in (
        "inspect",
        "summon",
        "teleport",
        "scheme",
        "send",
        "commission",
        "whisper",
    ):
        assert f"`gateway_{name}`" in mcp
        assert f"`{name}`" not in mcp
    assert "{" not in mcp
    # The complete MCP instructions add the baseline alongside runtime skills.
    assert "Writing a brief" not in mcp
    assert handoff_instructions() in combined
    assert "Follow any applicable handoff skill" in combined

    for instructions in (combined, mcp):
        text = " ".join(instructions.split())
        assert "answers this request and handles follow-ups here" in text
        assert "returns the new thread's address immediately" in text
        assert "waits for the report and returns it to you" in text
        assert "For Trunkline destinations, omit `channel` and `inside`" in text
        assert 'Trunkline accepts `channel` for `reveal="routes"` only' in text
        for argument in (
            "ChannelAddress",
            "destination=null",
            "new_thread=true",
            "new_thread=false",
            "channel_thread_id=null",
            'kind="here"',
            'kind="dm"',
        ):
            assert f"`{argument}`" in instructions
        assert "discovery is optional" in instructions
        assert "known address directly" in instructions
        for obsolete in (
            "`destination`: `here`",
            "`destination` is `thread`",
            '`destination="here"`',
            "`parent` chat ID",
            "Only from a group",
        ):
            assert obsolete not in instructions


async def test_inkling_search_preserves_served_tool_names() -> None:
    server, _, _, _ = a_turn()

    @server.tool(name="personal_demo_gateway_send")
    def installed() -> str:
        """A third-party tool mentioning `gateway_send`."""
        return "ok"

    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage())
    async with MCPToolset[None](Client(server)) as client:
        for served in (
            *(tool.mcp_name for tool in GatewayTool),
            "history_search",
            "history_read_before",
            "history_read_after",
            "mcp_list_tools",
            "personal_demo_gateway_send",
        ):
            arguments: dict[str, JsonValue] = {"pattern": f"^{served} "}
            original = await client.direct_call_tool(SEARCH_MCP_TOOLS, arguments)
            result = await OctomateTools.call(
                ctx, client.direct_call_tool, SEARCH_MCP_TOOLS, arguments
            )
            assert isinstance(original, list)
            [definition] = original
            assert definition["name"] == served
            assert result == original


async def test_inkling_preserves_the_gateway_inspect_hint() -> None:
    server, session, _, _ = a_turn(in_thread=True)
    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage())
    arguments: dict[str, JsonValue] = {
        **SUMMON_ARGUMENTS,
        "agent_id": session.current_agent_id,
    }
    async with MCPToolset[None](Client(server)) as client:
        with pytest.raises(
            ModelRetry, match='Call `gateway_inspect` with `reveal="routes"`'
        ):
            await OctomateTools.call(
                ctx, client.direct_call_tool, "gateway_summon", arguments
            )


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("gateway_summon", "Missing required argument `reason`."),
        ("personal_demo_gateway_summon", "Call `gateway_inspect` first."),
    ],
)
async def test_inkling_reraises_unchanged_retries(name: str, message: str) -> None:
    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage())
    refusal = ModelRetry(message)
    with pytest.raises(ModelRetry) as caught:
        await OctomateTools.call(ctx, AsyncMock(side_effect=refusal), name, {})
    assert caught.value is refusal


async def test_schemas_carry_no_runtime_state() -> None:
    # The same discipline as the Inkling toolset: tool definitions are cached
    # prompt segments, so nothing from any particular run may reach them — not
    # the session, which is injected, and not what it knows.
    server, _session, _channel, _threads = a_turn()

    for tool in await server.list_tools():
        rendered = json.dumps(tool.parameters)
        assert "session" not in tool.parameters.get("properties", {})
        for runtime_state in ("im", "alice", "room", "claude"):
            assert f'"{runtime_state}"' not in rendered


async def test_address_field_guidance_reaches_served_tool_schemas() -> None:
    server, _session, _channel, _threads = a_turn()
    tools = {tool.name: tool for tool in await server.list_tools()}
    channel = tools["gateway_inspect"].parameters["properties"]["channel"][
        "description"
    ]
    assert "For Trunkline destinations, omit `channel` and `inside`" in channel
    assert "`channel_tentacle_id`, including for Trunkline" in channel
    for name in ("gateway_summon", "gateway_teleport"):
        fields = tools[name].parameters["properties"]["destination"]["anyOf"][0][
            "properties"
        ]
        assert "not an Octomate thread" in fields["chat_id"]["description"]
        assert "linked identity" in fields["user_id"]["description"]
        assert (
            "never an Octomate Thread.id" in fields["channel_thread_id"]["description"]
        )
        assert "do not infer it from chat_type" in fields["shared"]["description"]
        assert fields["shared"]["default"] is False
        assert fields["channel_thread_id"]["default"] is None


async def test_installation_field_sources_reach_served_tool_schema() -> None:
    server, _session, _channel, _threads = a_turn()
    tools = {tool.name: tool for tool in await server.list_tools()}
    fields = tools["mcp_install"].parameters["properties"]
    assert "display name" in fields["name"]["description"]
    assert "returned namespace" in fields["namespace"]["description"]
    assert "copy url from mcp_list_tentacles" in fields["url"]["description"]
    assert "copy its id from mcp_list_tentacles" in fields["tentacle_id"]["description"]
    assert "Omit for a configured offering" in fields["auth"]["description"]


async def test_summon_records_the_decision_it_validated() -> None:
    server, session, _channel, _threads = a_turn(in_thread=True)

    async with Client(server) as client:
        result = await client.call_tool("gateway_summon", SUMMON_ARGUMENTS)

    assert result.data == "Summoning claude (opus) to take over here."
    assert session.decision == SummonDecision(
        action="summon",
        agent_id="claude",
        model="opus",
        effort=None,
        hint="Working on it",
        reason="needs coding",
        brief="Please investigate the failing test.",
    )


async def test_a_refusal_reaches_the_caller_as_the_same_sentence() -> None:
    server, session, _channel, _threads = a_turn(in_thread=True)

    async with Client(server) as client:
        with pytest.raises(ToolError) as refusal:
            await client.call_tool(
                "gateway_summon", {**SUMMON_ARGUMENTS, "agent_id": "nobody"}
            )

    # Verbatim — the sentence Inkling's `ModelRetry` carries, with no wrapper
    # prose around it.
    assert str(refusal.value).startswith("Invalid summon route (agent_id='nobody'")
    assert session.decision is None


async def test_arguments_are_validated_before_policy_runs() -> None:
    server, session, _channel, _threads = a_turn()

    async with Client(server) as client:
        # A non-string effort is the input under test: the server validates
        # against the tool's own schema before any policy is consulted.
        with pytest.raises(ToolError, match="effort"):
            await client.call_tool(
                "gateway_summon", {**SUMMON_ARGUMENTS, "effort": ["everything"]}
            )

    assert session.decision is None


async def test_a_brief_over_the_cap_is_refused_before_policy_runs() -> None:
    server, session, _channel, _threads = a_turn()

    async with Client(server) as client:
        # The cap is the tool's own schema, so the server refuses the brief as it
        # does any other bad argument, before the spell runs.
        with pytest.raises(ToolError, match="at most 8000 characters"):
            await client.call_tool(
                "gateway_summon", {**SUMMON_ARGUMENTS, "brief": "x" * 8_001}
            )

    assert session.decision is None


async def test_teleport_records_and_tells_the_runtime_to_wrap_up() -> None:
    server, session, _channel, _threads = a_turn()

    async with Client(server) as client:
        result = await client.call_tool(
            "gateway_teleport", {"hint": "carrying on in a thread", "resume": True}
        )

    assert result.data == TELEPORT_RECORDED
    assert isinstance(session.decision, TeleportDecision)
    assert session.decision.hint == "carrying on in a thread"
    assert session.decision.resume
    assert session.decision.destination == session.conversation_address


async def test_send_here_delivers_immediately_to_the_conversation() -> None:
    server, _session, channel, threads = a_turn()

    async with drawing(channel), Client(server) as client:
        result = await client.call_tool(
            "gateway_send",
            {"segments": [{"type": "markdown", "data": {"text": "halfway there"}}]},
        )

    assert result.data.status == "published"
    assert channel.recording_ink.sent
    [outbound] = threads.outbounds
    assert outbound.agent_tentacle_id == "inkling"
    assert outbound.segments == [MarkdownSegment(data={"text": "halfway there"})]


async def test_send_here_reaches_the_console_watching_a_trunkline_thread() -> None:
    """A send is a message, not part of the run: on the console it shows on the
    stream watching the thread, and the ledger row is what a reload reads."""
    octomate = Octomate()
    console = FastapiTentacle(
        "trunkline",
        octomate,
        config=FastapiChannelConfig(agents=["inkling"]),
        managers=octomate.managers,
    )
    console.self_profile = await console.ink.inspect()
    threads = FakeThreadManager()
    address = ChannelAddress(
        channel_tentacle_id="trunkline",
        chat_type="thread",
        chat_id="alice",
        user_id="alice",
        channel_thread_id="t-1",
    )
    session = OctomateSession(
        user_profile=an_owned_profile(),
        channel_routes={"trunkline": []},
        current_agent_id="claude",
        channels={"trunkline": console},
        nerves=octomate.nerves,
        conversation_address=address,
        files=octomate.files,
        projects=octomate.projects,
        threads=octomate.threads,
        users=octomate.users,
    )
    services = Octomate()
    server = octomate_mcp(
        fixed_session(session),
        threads,
        nerves=session.nerves,
        artifacts=services.artifacts,
        conversations=FakeConversationManager(),
        files=services.files,
        manager=McpManager(users=threads.users, cipher=None),
        projects=services.projects,
        skills=services.skills,
        users=threads.users,
        volumes=services.volumes,
    )
    async with octomate.nerves.events.subscribe(
        ThreadTopic(ThreadKey.model_validate(address))
    ) as live:
        async with Client(server) as client:
            result = await client.call_tool(
                "gateway_send",
                {"segments": [{"type": "markdown", "data": {"text": "halfway"}}]},
            )
        [shown] = [impulse.event for impulse in held(live)]

    assert result.data.status == "published"
    assert isinstance(shown, MessageSentEvent)
    assert shown.segments == [MarkdownSegment(data={"text": "halfway"})]
    [outbound] = threads.outbounds
    assert outbound.segments == shown.segments


async def test_send_to_dm_opens_it_and_lands_there() -> None:
    server, _session, channel, threads = a_turn()

    async with Client(server) as client:
        result = await client.call_tool(
            "gateway_send",
            {
                "segments": [{"type": "markdown", "data": {"text": "the summary"}}],
                "destination": {"kind": "dm"},
            },
        )

    assert result.data.status == "published"
    assert channel.opened_dms == ["alice"]
    [outbound] = threads.outbounds
    assert outbound.direction == "outbound"


async def test_send_to_unavailable_dm_does_not_deliver_here(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, session, channel, threads = a_turn()
    monkeypatch.setattr(channel, "open_dm", AsyncMock(return_value=None))
    publish = AsyncMock()
    monkeypatch.setattr(session, "publish", publish)

    async with Client(server) as client:
        with pytest.raises(ToolError, match="nothing was delivered"):
            await client.call_tool(
                "gateway_send",
                {
                    "segments": [{"type": "text", "data": {"text": "private details"}}],
                    "destination": {"kind": "dm"},
                },
            )

    assert threads.outbounds == []
    publish.assert_not_awaited()


async def test_a_native_session_inspects_only_crossings(
    in_memory_engine: AsyncEngine,
) -> None:
    server, _session, _channel, _threads, _kicks = await a_native_call()

    async with Client(server) as client:
        routes = await client.call_tool("gateway_inspect", {"reveal": "routes"})
        places = await client.call_tool("gateway_inspect", {"reveal": "destinations"})

    # No conversation of its own: nothing to route to here, and neither built-in
    # landing exists — everywhere it can go is the linked account's crossing.
    assert routes.data == "- (none)"
    assert json.loads(places.data) == [asdict(ChannelAddress("im", "dm", "", "alice"))]


async def test_a_native_session_with_no_linked_accounts_inspects_nowhere(
    in_memory_engine: AsyncEngine,
) -> None:
    server, session, _channel, _threads, kicks = await a_native_call(linked=False)

    async with Client(server) as client:
        result = await client.call_tool("gateway_inspect", {"reveal": "destinations"})
        with pytest.raises(ToolError) as refusal:
            await client.call_tool("gateway_summon", SUMMON_ARGUMENTS)

    # Registered, so the session knows who it speaks for — but the user has no
    # account anywhere a destination could light up.
    assert session.user_profile is not None
    assert result.data == "- (none)"
    # And a native session has nothing here to hand over, whoever is linked.
    assert "teleport it into a thread first" in str(refusal.value)
    assert kicks == []


async def test_a_native_teleport_is_refused_honestly(
    in_memory_engine: AsyncEngine,
) -> None:
    server, _session, _channel, _threads, kicks = await a_native_call()

    async with Client(server) as client:
        with pytest.raises(ToolError) as refusal:
            await client.call_tool("gateway_teleport", {"hint": "moving over"})

    assert str(refusal.value).startswith(
        "Native teleport requires an uploaded thread; use Trunkline to select it."
    )
    assert kicks == []


@pytest.mark.parametrize("named_by", ["argument", "meta"])
async def test_a_native_teleport_moves_the_session_it_names(
    in_memory_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, named_by: str
) -> None:
    """A native call names its own session — Claude Code through the argument
    Octomate's hook stamps in, Codex in every call's `_meta` — and the move goes
    ahead from that session's thread."""
    server, session, _channel, _threads, kicks = await a_native_call()
    thread = ChannelAddress("coding", "thread", "sess-1", "native")
    decision = TeleportDecision(
        agent_id="claude", hint="moving over", destination=thread
    )
    attach = AsyncMock(
        side_effect=lambda _: setattr(session, "conversation_address", thread)
    )
    monkeypatch.setattr(session, "attach_native_thread", attach)
    monkeypatch.setattr(
        session,
        "teleport",
        AsyncMock(side_effect=lambda **_: setattr(session, "decision", decision)),
    )

    async with Client(server) as client:
        result = await client.call_tool(
            "gateway_teleport",
            {"hint": "moving over"}
            | ({"session_id": "sess-1"} if named_by == "argument" else {}),
            meta={"threadId": "sess-1"} if named_by == "meta" else None,
        )

    attach.assert_awaited_once_with("sess-1")
    assert session.user_profile is not None
    assert kicks == [
        NativeGatewaySignal(
            decision=decision,
            agent_id="coding",
            user_profile=session.user_profile,
            owner_id=session.owner_id,
            source=thread,
        )
    ]
    assert result.data == NATIVE_TELEPORT_STARTED


async def test_a_native_send_here_is_refused(
    in_memory_engine: AsyncEngine,
) -> None:
    server, _session, _channel, threads, _kicks = await a_native_call()

    async with Client(server) as client:
        with pytest.raises(ToolError) as refusal:
            await client.call_tool(
                "gateway_send",
                {"segments": [{"type": "markdown", "data": {"text": "hello"}}]},
            )

    assert str(refusal.value) == (
        "This session has no conversation of its own to land a send on — "
        'use a destination with kind="dm" and an explicit connected channel ID.'
    )
    assert threads.outbounds == []


async def test_a_native_send_to_dm_is_refused(
    in_memory_engine: AsyncEngine,
) -> None:
    server, _session, _channel, threads, _kicks = await a_native_call()

    async with Client(server) as client:
        with pytest.raises(ToolError) as refusal:
            await client.call_tool(
                "gateway_send",
                {
                    "segments": [{"type": "markdown", "data": {"text": "hello"}}],
                    "destination": {"kind": "dm"},
                },
            )

    assert str(refusal.value).startswith(
        "This run has no single user whose direct messages could be opened."
    )
    assert threads.outbounds == []


async def test_a_native_send_delivers_to_a_crossing(
    in_memory_engine: AsyncEngine,
) -> None:
    server, _session, channel, threads, kicks = await a_native_call()

    async with Client(server) as client:
        result = await client.call_tool(
            "gateway_send",
            {
                "segments": [{"type": "markdown", "data": {"text": "for you"}}],
                "destination": {"kind": "dm", "channel": "im"},
            },
        )

    assert result.data.status == "published"
    assert channel.opened_dms == ["alice"]
    [outbound] = threads.outbounds
    # The ledger row is attributed to the native runtime, never to a session.
    assert outbound.agent_tentacle_id == "coding"
    assert kicks == []


async def test_a_native_summon_is_refused_and_kicks_nothing(
    in_memory_engine: AsyncEngine,
) -> None:
    """A summon takes the conversation over where it is; a native session has no
    conversation here to take over, so it teleports into a thread first."""
    server, session, _channel, _threads, kicks = await a_native_call()

    async with Client(server) as client:
        with pytest.raises(ToolError, match="teleport it into a thread first"):
            await client.call_tool("gateway_summon", SUMMON_ARGUMENTS)

    assert session.decision is None
    assert kicks == []


async def test_a_native_scheme_kicks_its_handoff_at_once(
    in_memory_engine: AsyncEngine,
) -> None:
    server, _session, _channel, _threads, kicks = await a_native_call()

    async with Client(server) as client:
        result = await client.call_tool(
            "gateway_scheme",
            {
                "hint": "carrying on with you directly",
                "brief": "The operator asked for a summary.",
                "destination": {"kind": "dm", "channel": "im"},
            },
        )

    assert result.data.startswith("Taking this to")
    [signal] = kicks
    assert isinstance(signal, NativeGatewaySignal)
    assert signal.agent_id == "coding"
    assert isinstance(signal.decision, SchemeDecision)
    assert signal.decision.brief == "The operator asked for a summary."
    assert signal.decision.destination.user_id == "alice"


async def a_turn_of_alices(in_memory_engine: AsyncEngine) -> FastMCP:
    """A driven turn answering alice in a sub-thread. Her history is the chat she
    spoke in, bob's replies there included; bob's own direct messages are not."""
    await a_user("alice", profiles={"im": "alice"})
    await a_user("bob", profiles={"im": "bob"})
    threads = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())

    def said(
        message_id: str,
        chat_id: str,
        user_id: str,
        text: str,
        *,
        chat_type: ChatType = "group",
    ) -> MessageEvent:
        return MessageEvent(
            tentacle_id="im",
            message_id=message_id,
            chat_type=chat_type,
            chat_id=chat_id,
            user_id=user_id,
            shared=chat_type == "group",
            sender=UserProfile(channel_user_id=user_id, name=user_id.title()),
            segments=[TextSegment(data={"text": text})],
        )

    await threads.record_inbounds([said("m1", "room", "alice", "find the auth bug")])
    await threads.record_inbounds(
        [said("m2", "room", "bob", "the bug is in login, " + "x" * 500)]
    )
    await threads.record_inbounds(
        [said("b1", "bob", "bob", "a bug of my own", chat_type="dm")]
    )
    alice = await threads.users.profile("im", "alice")
    assert alice is not None
    session = OctomateSession(
        nerves=Nerves(),
        channel_routes={"im": []},
        current_agent_id="claude",
        channels={"im": FakeChannelTentacle()},
        user_profile=alice,
        conversation_address=ChannelAddress(
            channel_tentacle_id="im", chat_type="dm", chat_id="landing", user_id="alice"
        ),
        files=threads.files,
        projects=a_workspace_manager().projects,
        threads=threads,
        users=threads.users,
    )
    services = Octomate()
    return octomate_mcp(
        fixed_session(session),
        threads,
        nerves=session.nerves,
        artifacts=services.artifacts,
        conversations=FakeConversationManager(),
        files=services.files,
        manager=McpManager(users=threads.users, cipher=None),
        projects=services.projects,
        skills=services.skills,
        users=threads.users,
        volumes=services.volumes,
    )


async def test_a_driven_turn_reads_every_thread_its_user_spoke_in(
    in_memory_engine: AsyncEngine,
) -> None:
    server = await a_turn_of_alices(in_memory_engine)

    async with Client(server) as client:
        hits = await client.call_tool("history_search", {"query": "bug"})
        after = await client.call_tool(
            "history_read_after", {"message_id": "#msg:m1", "limit": 1}
        )
        with pytest.raises(ToolError, match="no message #msg:b1"):
            await client.call_tool("history_read_after", {"message_id": "#msg:b1"})
        with pytest.raises(ToolError, match="at least one word"):
            await client.call_tool("history_search", {"query": "  "})

    lines = hits.data.splitlines()
    # Bob's own direct messages are not alice's history: two hits, not three.
    assert len(lines) == 2
    assert " human alice: find the auth bug" in lines[0]
    assert " human bob: the bug is in login, " in lines[1]
    # Bounded: a long message is clipped, not returned whole.
    assert lines[1].endswith("…")
    assert len(lines[1]) < 520
    assert " human bob: the bug is in login, " in after.data


@pytest.mark.parametrize(
    "limit", [-1, 0, 1, HISTORY_PAGE_LIMIT, HISTORY_PAGE_LIMIT + 1]
)
@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("history_search", {"query": "bug"}),
        ("history_read_before", {"message_id": "#msg:m2"}),
        ("history_read_after", {"message_id": "#msg:m1"}),
    ],
)
async def test_history_page_bounds(
    in_memory_engine: AsyncEngine, limit: int, name: str, args: dict[str, str]
) -> None:
    server = await a_turn_of_alices(in_memory_engine)
    async with Client(server) as client:
        result = await client.call_tool(
            name, {**args, "limit": limit}, raise_on_error=False
        )
    assert result.is_error == (limit < 1 or limit > HISTORY_PAGE_LIMIT)
    if not result.is_error:
        assert "bug" in result.data
        assert len(result.data.splitlines()) <= limit


async def test_a_native_session_reads_its_users_history(
    in_memory_engine: AsyncEngine,
) -> None:
    """A terminal session speaks for the registered person its bearer named, whose
    history is what their linked accounts said — read from the terminal as from
    any turn."""
    await a_user("luhui", profiles={"im": "alice"})
    users = UserManager()
    threads = a_thread_manager(files=FileManager(), nerve=Nerve(), users=users)
    await threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id="im",
                message_id="m1",
                chat_type="dm",
                chat_id="alice",
                user_id="alice",
                sender=UserProfile(channel_user_id="alice", name="Alice"),
                segments=[TextSegment(data={"text": "remember the auth bug"})],
            )
        ]
    )
    profile = await users.native_profile("coding", "luhui")
    assert profile is not None
    session = OctomateSession(
        nerves=Nerves(),
        channel_routes={"im": []},
        current_agent_id="coding",
        channels={"im": FakeChannelTentacle()},
        files=threads.files,
        projects=a_workspace_manager().projects,
        threads=threads,
        users=users,
        user_profile=profile,
        native=True,
    )
    services = Octomate()
    server = octomate_mcp(
        fixed_session(session),
        threads,
        nerves=session.nerves,
        artifacts=services.artifacts,
        conversations=FakeConversationManager(),
        files=services.files,
        manager=McpManager(users=threads.users, cipher=None),
        projects=services.projects,
        skills=services.skills,
        users=threads.users,
        volumes=services.volumes,
    )

    async with Client(server) as client:
        hits = await client.call_tool("history_search", {"query": "auth"})

    assert " human alice: remember the auth bug" in hits.data


async def test_chinese_mcp_search_reads_neighboring_messages(
    in_memory_engine: AsyncEngine,
) -> None:
    server = await a_turn_of_alices(in_memory_engine)
    threads = a_thread_manager(nerve=Nerve(), users=UserManager())
    event = MessageEvent(
        tentacle_id="im",
        message_id="chinese",
        chat_type="group",
        shared=True,
        chat_id="room",
        user_id="alice",
        sender=UserProfile(channel_user_id="alice", name="Alice"),
        segments=[TextSegment(data={"text": "今天讨论部署配置"})],
    )
    [hit] = await threads.record_inbounds([event])
    await threads.record_inbounds(
        [
            event.model_copy(
                update={
                    "message_id": "neighbor",
                    "segments": [TextSegment(data={"text": "后续配置细节"})],
                }
            )
        ]
    )
    await threads.record_inbounds(
        [
            event.model_copy(
                update={
                    "chat_id": "bob",
                    "user_id": "bob",
                    "sender": UserProfile(channel_user_id="bob", name="Bob"),
                }
            )
        ]
    )
    async with Client(server) as client:
        result = await client.call_tool("history_search", {"query": "部署 配置"})
        after = await client.call_tool(
            "history_read_after", {"message_id": str(hit.id), "limit": 1}
        )
    assert len(result.data.splitlines()) == 1
    assert str(hit.id) in result.data
    assert "今天讨论部署配置" in result.data
    assert "后续配置细节" in after.data
