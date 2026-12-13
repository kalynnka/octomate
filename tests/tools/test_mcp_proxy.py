from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import httpx2
import pytest
from arcanus import Relation
from fastmcp import Client, Context, FastMCP
from fastmcp.exceptions import NotFoundError, ToolError
from fastmcp.server.dependencies import get_context, get_http_headers
from fastmcp.server.providers import Provider
from fastmcp.tools import Tool as FastMcpTool
from fastmcp.tools import ToolResult
from fastmcp.tools.base import RawStructuredToolResult
from mcp.types import (
    CallToolRequest,
    CallToolRequestParams,
    CallToolResult,
    ServerNotification,
    TextContent,
    Tool,
    ToolListChangedNotification,
)
from pydantic import JsonValue, TypeAdapter
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.database import async_session
from octomate.mcp.proxy import SEARCH_MCP_TOOLS, InstalledMcpProvider
from octomate.mcp.server import (
    DISABLE_MCP,
    ENABLE_MCP,
    INSTALL_MCP,
    UNINSTALL_MCP,
)
from octomate.schemas.mcp import McpServerSummary, NoAuthMcp, OAuthMcp
from octomate.schemas.user import UserProfile
from tests.channels.slack.test_mcp import into
from tests.support.managers import fixed_session
from tests.support.mcp import tentacles_mcp
from tests.support.users import a_user
from tests.tools.test_mcp import ENCRYPTION_KEY, a_turn, an_upstream
from tests.tools.test_mcp_manager import connected, install_request

TOOL_LIST = TypeAdapter(list[Tool])
TOOL_RESULT = TypeAdapter(CallToolResult)


@pytest.fixture(autouse=True)
async def db(in_memory_engine: AsyncEngine) -> None:
    return


@pytest.mark.parametrize("error", [ToolError("unauthorized"), RuntimeError("broken")])
async def test_discovery_preserves_other_session_errors(error: Exception) -> None:
    provider = InstalledMcpProvider(Octomate().mcp, AsyncMock(side_effect=error))

    with pytest.raises(type(error), match=str(error)):
        await provider.list_tools()


async def test_fastmcp_reuses_catalogs_across_calls_and_clients() -> None:
    host = Octomate()
    user = await a_user()
    scope = a_turn(UserProfile(user_id=user.id, user=Relation(user)))
    instance = await host.mcp.install(user.id, install_request())
    server = FastMCP("root")
    server.mount(tentacles_mcp(fixed_session(scope), manager=host.mcp))
    upstream, _ = an_upstream("answer")

    async with (
        connected(host.mcp, upstream) as requests,
        Client(server, mode="legacy", cache=False) as client,
    ):
        await client.list_tools()
        await client.list_tools()
        assert requests.methods.count("initialize") == 1
        assert requests.methods.count("tools/list") == 1
        for _ in range(2):
            await client.call_tool("personal_research_answer", {})
        assert requests.methods.count("tools/list") == 1
        async with Client(server, mode="legacy") as another:
            result = await another.session.send_request(
                CallToolRequest(
                    params=CallToolRequestParams(name="personal_research_answer")
                ),
                TOOL_RESULT,
            )
            assert not result.is_error
        assert requests.methods.count("tools/list") == 1
        assert requests.methods.count("tools/call") == 3
        assert requests.closed == 4
        await host.mcp.disable(user.id, instance.id)
        denied = await client.session.send_request(
            CallToolRequest(
                params=CallToolRequestParams(name="personal_research_answer")
            ),
            TOOL_RESULT,
        )
        assert denied.is_error
        assert requests.methods.count("tools/call") == 3

        @upstream.tool
        def added() -> str:
            return "new catalog"

        await host.mcp.enable(user.id, instance.id)
        result = await client.session.send_request(
            CallToolRequest(
                params=CallToolRequestParams(name="personal_research_added")
            ),
            TOOL_RESULT,
        )
        assert result.structured_content == {"result": "new catalog"}
        assert requests.methods.count("tools/list") == 2


async def test_same_namespace_catalogs_stay_owner_bound() -> None:
    host = Octomate(oauth_encryption_key=ENCRYPTION_KEY)
    alice, bob = await a_user("alice"), await a_user("bob")
    for user in (alice, bob):
        await host.mcp.install(user.id, install_request(user.username))
    servers = {
        user.username: tentacles_mcp(
            fixed_session(a_turn(UserProfile(user_id=user.id, user=Relation(user)))),
            manager=host.mcp,
        )
        for user in (alice, bob)
    }

    def answer() -> str:
        return get_http_headers(include={"authorization"})["authorization"]

    class OwnerTools(Provider):
        async def get_tasks(self) -> list[FastMcpTool]:
            return []

        async def _list_tools(self) -> list[FastMcpTool]:
            owner = get_http_headers(include={"authorization"})["authorization"]
            return [
                FastMcpTool.from_function(answer, name=owner.removeprefix("Bearer "))
            ]

    upstream = FastMCP("owner-catalogs", providers=[OwnerTools()])
    async with connected(host.mcp, upstream):
        for owner, other in (("alice", "bob"), ("bob", "alice"), ("alice", "bob")):
            server = servers[owner]
            names = {tool.name for tool in await server.list_tools()}
            assert f"personal_research_{owner}" in names
            assert f"personal_research_{other}" not in names
            with pytest.raises(NotFoundError):
                await server.call_tool(f"personal_research_{other}", {})
            result = await server.call_tool(f"personal_research_{owner}", {})
            assert result.structured_content == {"result": f"Bearer {owner}"}


async def test_independent_installations_are_discovered_concurrently() -> None:
    host = Octomate(oauth_encryption_key=ENCRYPTION_KEY)
    user = await a_user()
    scope = a_turn(UserProfile(user_id=user.id, user=Relation(user)))
    for name in ("first", "second"):
        await host.mcp.install(
            user.id,
            install_request(name).model_copy(update={"namespace": f"personal/{name}"}),
        )
    started: list[str] = []
    both_started = asyncio.Event()

    def answer() -> str:
        return "found"

    class ConcurrentTools(Provider):
        async def get_tasks(self) -> list[FastMcpTool]:
            return []

        async def _list_tools(self) -> list[FastMcpTool]:
            started.append(get_http_headers(include={"authorization"})["authorization"])
            if len(started) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=1)
            return [FastMcpTool.from_function(answer)]

    upstream = FastMCP("concurrent-discovery", providers=[ConcurrentTools()])
    server = tentacles_mcp(fixed_session(scope), manager=host.mcp)
    async with (
        connected(host.mcp, upstream) as requests,
        Client(server, mode="legacy") as client,
    ):
        names = {tool.name for tool in await client.list_tools()}
    assert {"personal_first_answer", "personal_second_answer"} <= names
    assert sorted(started[:2]) == ["Bearer first", "Bearer second"]
    assert requests.methods.count("tools/list") == 2


async def test_local_tools_do_not_discover_unrelated_upstreams() -> None:
    host = Octomate()
    user = await a_user()
    scope = a_turn(UserProfile(user_id=user.id, user=Relation(user)))
    await host.mcp.install(user.id, install_request())
    root = FastMCP("root")
    root.mount(tentacles_mcp(fixed_session(scope), manager=host.mcp))
    projects = FastMCP("projects")

    @projects.tool
    def get() -> str:
        return "local project"

    root.mount(projects, namespace="projects")
    upstream, _ = an_upstream("answer")
    async with (
        connected(host.mcp, upstream) as requests,
        Client(root, mode="legacy", cache=False) as client,
    ):
        # Send directly so client-side output validation does not list tools first.
        result = await client.session.send_request(
            CallToolRequest(params=CallToolRequestParams(name="projects_get")),
            TOOL_RESULT,
        )
        assert not result.is_error
        assert not requests.methods
        await client.list_tools()
        assert requests.methods.count("tools/list") == 1
        await client.call_tool("projects_get", {})
        assert requests.methods.count("tools/list") == 1
        await client.list_tools()
        assert requests.methods.count("tools/list") == 1


async def test_tool_lookup_uses_the_installation_namespace() -> None:
    host = Octomate()
    user = await a_user()
    scope = a_turn(UserProfile(user_id=user.id, user=Relation(user)))
    async with async_session() as session:
        session.add(
            NoAuthMcp(
                user_id=user.id,
                name="Research",
                namespace="team/research_tools",
                url="https://mcp.example/mcp",
            )
        )
        await session.commit()
    server = tentacles_mcp(fixed_session(scope), manager=host.mcp)
    upstream, _ = an_upstream("answer")

    async with connected(host.mcp, upstream), Client(server, mode="legacy") as client:
        assert "team_research_tools_answer" in {
            tool.name for tool in await client.list_tools()
        }
        result = await client.call_tool("team_research_tools_answer", {})
        assert not result.is_error


async def test_modern_client_can_discover_and_call_a_legacy_only_installation() -> None:
    host = Octomate(oauth_encryption_key=ENCRYPTION_KEY)
    user = await a_user()
    scope = a_turn(UserProfile(user_id=user.id, user=Relation(user)))
    await host.mcp.install(user.id, install_request("owner-token"))
    server = tentacles_mcp(fixed_session(scope), manager=host.mcp)
    upstream, credentials = an_upstream("answer")

    async with connected(host.mcp, upstream) as requests:

        async def legacy_only(request: httpx2.Request) -> httpx2.Response:
            if request.headers.get("MCP-Protocol-Version") == "2026-07-28":
                return httpx2.Response(
                    400,
                    json={
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": -32600,
                            "message": "Unsupported protocol version",
                        },
                    },
                )
            return await requests.handle_async_request(request)

        host.mcp.httpx_client_factory = into(httpx2.MockTransport(legacy_only))
        async with Client(server, mode="2026-07-28", cache=False) as client:
            assert "personal_research_answer" in {
                tool.name for tool in await client.list_tools()
            }
            result = await client.call_tool("personal_research_answer", {})
            assert not result.is_error
    assert credentials == ["Bearer owner-token"]


async def test_unauthorized_installation_is_omitted_without_discovery_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    host = Octomate(oauth_encryption_key=ENCRYPTION_KEY)
    user = await a_user()
    scope = a_turn(UserProfile(user_id=user.id, user=Relation(user)))
    await host.mcp.install(user.id, install_request())
    async with async_session() as session:
        session.add(
            OAuthMcp(
                user_id=user.id,
                name="Not connected",
                namespace="personal/not-connected",
                url="https://mcp.example/mcp",
            )
        )
        await session.commit()
    server = tentacles_mcp(fixed_session(scope), manager=host.mcp)
    upstream, _ = an_upstream("answer")

    async with connected(host.mcp, upstream), Client(server) as client:
        names = {tool.name for tool in await client.list_tools()}
        assert "personal_research_answer" in names
        assert not any(name.startswith("personal_not-connected_") for name in names)
    assert not [
        record for record in caplog.records if record.name == "octomate.mcp.proxy"
    ]


async def test_same_host_installations_keep_distinct_names_and_credentials() -> None:
    host = Octomate(oauth_encryption_key=ENCRYPTION_KEY)
    alice, bob = await a_user("alice"), await a_user("bob")
    alice_scope, bob_scope = [
        a_turn(UserProfile(user_id=user.id, user=Relation(user)))
        for user in (alice, bob)
    ]
    alice_server, bob_server = [
        tentacles_mcp(fixed_session(scope), manager=host.mcp)
        for scope in (alice_scope, bob_scope)
    ]
    for namespace, token in (("work", "first"), ("work_space", "second")):
        await host.mcp.install(
            alice.id,
            install_request(token).model_copy(
                update={"namespace": f"personal/{namespace}"}
            ),
        )
    upstream, credentials = an_upstream("answer")

    @upstream.tool(description="A tool whose name overlaps another installation.")
    def extra_answer() -> str:
        return "separate tool"

    async with connected(host.mcp, upstream):
        names = {tool.name for tool in await alice_server.list_tools()}
        assert {
            "personal_work_answer",
            "personal_work_extra_answer",
            "personal_work_space_answer",
            "personal_work_space_extra_answer",
        } <= names
        await alice_server.call_tool("personal_work_answer", {})
        await alice_server.call_tool("personal_work_space_answer", {})
        assert credentials == ["Bearer first", "Bearer second"]
        assert not any(
            tool.name.startswith("personal_") for tool in await bob_server.list_tools()
        )
        search = await bob_server.call_tool(SEARCH_MCP_TOOLS, {"pattern": "personal_"})
        assert search.content == []
        with pytest.raises(NotFoundError):
            await bob_server.call_tool("personal_work_answer", {})


async def test_underscore_namespace_collisions_require_app_context() -> None:
    host = Octomate(oauth_encryption_key=ENCRYPTION_KEY)
    user = await a_user()
    scope = a_turn(UserProfile(user_id=user.id, user=Relation(user)))
    instances = [
        await host.mcp.install(
            user.id,
            install_request(name).model_copy(update={"namespace": f"personal/{name}"}),
        )
        for name in ("work", "work_space")
    ]
    upstream, credentials = an_upstream("answer")

    @upstream.tool
    def space_answer() -> str:
        return "first installation's other tool"

    provider = InstalledMcpProvider(host.mcp, fixed_session(scope))
    server = tentacles_mcp(fixed_session(scope), manager=host.mcp)
    name = "personal_work_space_answer"
    async with connected(host.mcp, upstream), Client(server) as client:
        with pytest.raises(ToolError, match="Ambiguous MCP tool name"):
            await provider.list_tools()
        with pytest.raises(ToolError, match="Ambiguous MCP tool name"):
            await provider.get_tool(name)
        first = await client.call_tool(
            name, {}, meta={"octomate/installationId": str(instances[0].id)}
        )
        assert first.content == [
            TextContent(type="text", text="first installation's other tool")
        ]
        await client.call_tool(
            name, {}, meta={"octomate/installationId": str(instances[1].id)}
        )
        assert credentials == ["Bearer work_space"]


@pytest.mark.parametrize(
    ("schema", "value"),
    [
        ({"type": ["object", "null"]}, {"answer": "found"}),
        ({"type": ["null", "array"], "items": {"type": "string"}}, ["found"]),
        ({"oneOf": [{"type": "object"}, {"type": "null"}]}, {"answer": "found"}),
    ],
)
async def test_proxy_mirrors_protocol_for_discovery_and_calls(
    schema: dict[str, JsonValue], value: JsonValue
) -> None:
    host = Octomate()
    user = await a_user()
    scope = a_turn(UserProfile(user_id=user.id, user=Relation(user)))
    await host.mcp.install(user.id, install_request())
    server = tentacles_mcp(fixed_session(scope), manager=host.mcp)
    calls: list[str] = []
    legacy_schema: dict[str, JsonValue] = {
        "type": "object",
        "properties": {"result": schema},
        "required": ["result"],
    }

    def answer(ctx: Context) -> ToolResult:
        assert ctx.request_context is not None
        protocol = ctx.request_context.protocol_version
        calls.append(protocol)
        headers = get_http_headers(include={"authorization", "x-octomate-private"})
        assert "authorization" not in headers
        assert "x-octomate-private" not in headers
        if protocol == "2026-07-28":
            return RawStructuredToolResult(content=[], structured_content=value)
        return ToolResult(structured_content={"result": value})

    class ProtocolTools(Provider):
        async def get_tasks(self) -> list[FastMcpTool]:
            return []

        async def _list_tools(self) -> list[FastMcpTool]:
            context = get_context().request_context
            assert context is not None
            return [
                FastMcpTool.from_function(answer, output_schema=None).model_copy(
                    update={
                        "output_schema": (
                            schema
                            if context.protocol_version == "2026-07-28"
                            else legacy_schema
                        )
                    }
                )
            ]

    upstream = FastMCP("versioned-tools", providers=[ProtocolTools()])
    app = server.http_app(stateless_http=True, json_response=True)
    async with (
        connected(host.mcp, upstream),
        Client(server, mode="legacy", cache=False) as legacy,
        Client(server, mode="2026-07-28", cache=False) as modern,
        app.router.lifespan_context(app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url="http://octomate",
            headers={
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2025-06-18",
                "Authorization": "Bearer frontend-only",
                "X-Octomate-Private": "frontend-only",
            },
        ) as older,
    ):
        for client, expected_schema, expected_value in (
            (modern, schema, value),
            (legacy, legacy_schema, {"result": value}),
            (modern, schema, value),
        ):
            tools = await client.list_tools()
            tool = next(t for t in tools if t.name == "personal_research_answer")
            assert tool.output_schema == expected_schema
            result = await client.call_tool(tool.name, {})
            assert result.structured_content == expected_value
        assert calls == ["2026-07-28", "2025-11-25", "2026-07-28"]
        listed = await older.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        assert listed.status_code == 200
        tool = next(
            t
            for t in listed.json()["result"]["tools"]
            if t["name"] == "personal_research_answer"
        )
        assert tool["outputSchema"] == legacy_schema
        called = await older.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": tool["name"], "arguments": {}},
            },
        )
        assert called.status_code == 200
        assert called.json()["result"]["structuredContent"] == {"result": value}
        assert calls[-1] == "2025-11-25"


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
@pytest.mark.parametrize(
    "arguments",
    [
        {"pattern": "personal_.*another"},
        {"query": "another"},
        {"query": "another", "pattern": "personal_.*"},
    ],
)
async def test_catalog_and_search_follow_manual_refresh_without_invocation_wrappers(
    mode: str, arguments: dict[str, str]
) -> None:
    host = Octomate()
    user = await a_user()
    scope = a_turn(UserProfile(user_id=user.id, user=Relation(user)))
    server = tentacles_mcp(fixed_session(scope), manager=host.mcp)
    upstream, calls = an_upstream("answer")
    async with (
        connected(host.mcp, upstream),
        Client(server, mode=mode, cache=False) as client,
    ):
        initial = {tool.name for tool in await client.list_tools()}
        assert SEARCH_MCP_TOOLS in initial
        assert "mcp_call_tool" not in initial
        assert "call_tool" not in initial
        for wrapper in ("mcp_call_tool", "call_tool"):
            with pytest.raises(ToolError, match="Unknown tool"):
                await client.call_tool(wrapper, {"name": "answer", "arguments": {}})

        instance = await host.mcp.install(user.id, install_request())
        assert {tool.name for tool in await client.list_tools()} == {
            *initial,
            "personal_research_answer",
        }

        @upstream.tool(
            title="Another tool",
            description="Find a newly added capability.",
            annotations={"readOnlyHint": True},
            meta={"provider/detail": {"preserved": True}},
        )
        def another(query: str) -> dict[str, str]:
            return {"query": query}

        assert "personal_research_another" not in {
            tool.name for tool in await client.list_tools()
        }
        await host.mcp.catalog(
            user,
            mcp_id=instance.id,
            mode="legacy" if mode == "legacy" else "auto",
            refresh=True,
        )
        before = await client.list_tools()
        found = await client.call_tool(SEARCH_MCP_TOOLS, arguments)
        assert isinstance(found.content[0], TextContent)
        [definition] = TOOL_LIST.validate_json(found.content[0].text)
        assert definition == next(
            t for t in before if t.name == "personal_research_another"
        )
        source = await upstream.get_tool("another")
        assert source is not None
        assert definition == source.to_mcp_tool().model_copy(
            update={"name": "personal_research_another"}
        )
        assert await client.list_tools() == before
        assert calls == []
        result = await client.call_tool(definition.name, {"query": "specific"})
        assert result.structured_content == {"query": "specific"}

        upstream.disable(names={"another"})
        await host.mcp.catalog(
            user,
            mcp_id=instance.id,
            mode="legacy" if mode == "legacy" else "auto",
            refresh=True,
        )
        assert not (await client.call_tool(SEARCH_MCP_TOOLS, arguments)).content
        assert {tool.name for tool in await client.list_tools()} == {
            *initial,
            "personal_research_answer",
        }
        with pytest.raises(ToolError, match="Unknown tool"):
            await client.call_tool(definition.name, {"query": "removed"})
        await host.mcp.disable(user.id, instance.id)
        assert {tool.name for tool in await client.list_tools()} == initial
        await host.mcp.enable(user.id, instance.id)
        assert "personal_research_answer" in {
            tool.name for tool in await client.list_tools()
        }
        await host.mcp.uninstall(user.id, instance.id)
        assert {tool.name for tool in await client.list_tools()} == initial


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
async def test_management_emits_only_supported_list_change_notifications(
    mode: str,
) -> None:
    host = Octomate()
    user = await a_user()
    scope = a_turn(UserProfile(user_id=user.id, user=Relation(user)))
    server = tentacles_mcp(fixed_session(scope), manager=host.mcp)
    upstream, _ = an_upstream("answer")
    changed = asyncio.Event()

    async def receive(message: ServerNotification | Exception) -> None:
        if isinstance(message, ToolListChangedNotification):
            changed.set()

    async with (
        connected(host.mcp, upstream),
        Client(server, mode=mode, message_handler=receive) as client,
    ):
        result = await client.call_tool(
            INSTALL_MCP,
            {
                "name": "Research",
                "namespace": "research",
                "url": "https://mcp.example/mcp",
            },
        )
        installed = McpServerSummary.model_validate(result.structured_content)
        if mode == "legacy":
            await asyncio.wait_for(changed.wait(), timeout=1)
        else:
            assert not changed.is_set()
        for action in (DISABLE_MCP, ENABLE_MCP, UNINSTALL_MCP):
            changed.clear()
            await client.call_tool(action, {"mcp_id": str(installed.id)})
            if mode == "legacy":
                await asyncio.wait_for(changed.wait(), timeout=1)
            else:
                assert not changed.is_set()
