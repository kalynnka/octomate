from typing import Literal
from unittest.mock import Mock

import httpx2
import pytest
from arcanus import Relation
from fastmcp import Client, FastMCP
from fastmcp.apps.config import UI_EXTENSION_ID, UI_MIME_TYPE
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.providers.addressing import hash_tool, hashed_backend_name
from fastmcp.tools import Tool
from mcp.client.extension import advertise
from mcp.shared.exceptions import MCPError
from mcp.types import TextContent, TextResourceContents
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.database import async_session
from octomate.managers.mcp import McpManager
from octomate.mcp.proxy import SEARCH_MCP_TOOLS, InstalledMcpProvider
from octomate.schemas.mcp import (
    McpCatalog,
    McpCatalogRefreshFailure,
    McpNamespaceUpdate,
)
from octomate.schemas.user import UserProfile
from tests.channels.slack.test_mcp import into
from tests.support.managers import fixed_session
from tests.support.mcp import tentacles_mcp
from tests.support.users import a_user
from tests.tools.test_mcp import a_turn
from tests.tools.test_mcp_manager import connected, install_request
from tests.tools.test_mcp_proxy import TOOL_LIST


@pytest.fixture(autouse=True)
async def db(in_memory_engine: AsyncEngine) -> None:
    return


@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize("apps", [False, True])
@pytest.mark.parametrize("stateless", [False, True])
async def test_fresh_http_proxy_uses_prepared_catalog_without_upstream_connections(
    mode: Literal["auto", "legacy"], apps: bool, stateless: bool
) -> None:
    host = Octomate()
    user = await a_user()
    instance = await host.mcp.install(user.id, install_request())
    scope = a_turn(UserProfile(user_id=user.id, user=Relation(user)))
    scope.native = True
    upstream = FastMCP("large")

    def search(query: str) -> str:
        return query

    for index in range(290):
        upstream.add_tool(
            Tool.from_function(
                search,
                name=f"search_{index}",
                description=f"Search collection {index}",
                meta={"vendor": {"collection": index}},
            )
        )
    selected = await upstream.get_tool("search_289")
    assert selected is not None
    selected.meta = {
        **(selected.meta or {}),
        "ui": {"resourceUri": "ui://research/app", "visibility": ["model", "app"]},
        "fastmcp": {"tool_hash": hash_tool("research", "search_289")},
    }

    @upstream.resource("ui://research/app", mime_type=UI_MIME_TYPE)
    def app_html() -> str:
        return "<html>Prepared catalog app</html>"

    @upstream.resource("data://private")
    def private() -> str:
        return "Not exposed"

    async with connected(host.mcp, upstream):
        await host.mcp.catalog(
            user,
            mcp_id=instance.id,
            mode=mode,
            # Legacy stateless requests do not retain initialize capabilities.
            supports_mcp_apps=apps and (not stateless or mode == "auto"),
        )

    factory = Mock(side_effect=AssertionError("Prepared discovery contacted upstream"))
    restarted = McpManager(host.users, host.mcp.cipher, httpx_client_factory=factory)
    server = tentacles_mcp(fixed_session(scope), manager=restarted)
    app = server.http_app(stateless_http=stateless, json_response=True)
    transport = StreamableHttpTransport(
        "http://frontend/mcp", httpx_client_factory=into(httpx2.ASGITransport(app=app))
    )
    async with (
        app.router.lifespan_context(app),
        Client(
            transport,
            mode=mode,
            cache=False,
            extensions=[advertise(UI_EXTENSION_ID, {"mimeTypes": [UI_MIME_TYPE]})]
            if apps
            else [],
        ) as client,
    ):
        tools = await client.list_tools()
        assert len([tool for tool in tools if tool.name.startswith("personal_")]) == 290
        declaration = next(t for t in tools if t.name == "personal_research_search_289")
        assert declaration.input_schema == selected.parameters
        assert declaration.output_schema == selected.output_schema
        assert declaration.meta is not None
        assert declaration.meta["vendor"] == {"collection": 289}
        uri = f"ui://{instance.id}/research/app"
        assert declaration.meta["ui"] == {
            "resourceUri": uri,
            "visibility": ["model", "app"],
        }
        assert [resource.uri for resource in await client.list_resources()] == [uri]
        found = await client.call_tool(
            SEARCH_MCP_TOOLS, {"pattern": r"^personal_research_search_289\b"}
        )
        assert isinstance(found.content[0], TextContent)
        assert TOOL_LIST.validate_json(found.content[0].text) == [declaration]
        assert await client.list_tools() == tools
        factory.assert_not_called()

        async with connected(restarted, upstream) as requests:
            for name in (
                declaration.name,
                hashed_backend_name("research", "search_289"),
            ):
                result = await client.call_tool(name, {"query": "exact call"})
                assert result.structured_content == {"result": "exact call"}
            [resource] = await client.read_resource(uri)
            assert isinstance(resource, TextResourceContents)
            assert "Prepared catalog app" in resource.text
            assert requests.methods.count("tools/call") == 2
            assert requests.methods.count("resources/read") == 1
            assert "tools/list" not in requests.methods
            assert "resources/list" not in requests.methods


async def test_missing_proxy_catalog_recovers_after_failed_discovery() -> None:
    host = Octomate()
    user = await a_user()
    instance = await host.mcp.install(user.id, install_request())
    scope = a_turn(UserProfile(user_id=user.id, user=Relation(user)))
    provider = InstalledMcpProvider(host.mcp, fixed_session(scope))
    upstream = FastMCP("recovering")

    @upstream.tool
    def answer() -> str:
        return "recovered"

    async with connected(host.mcp, upstream) as requests:
        transport = requests.upstream
        requests.upstream = httpx2.MockTransport(
            lambda request: httpx2.Response(503, request=request)
        )
        with pytest.RaisesGroup(MCPError):
            await provider.list_tools()
        async with async_session() as session:
            state = await session.one(McpCatalog, mcp_id=instance.id)
            assert state.snapshot is None
            assert isinstance(state.last_refresh, McpCatalogRefreshFailure)
        requests.upstream = transport
        [tool] = await provider.list_tools()
        assert tool.name == "personal_research_answer"
        request_count = len(requests.methods)
        assert await provider.get_tool(tool.name) is not None
        assert await provider.list_resources() == []
        assert len(requests.methods) == request_count
        async with async_session() as session:
            state = await session.one(McpCatalog, mcp_id=instance.id)
            assert state.snapshot is not None
            assert [tool.name for tool in state.snapshot.tools] == ["answer"]


@pytest.mark.parametrize("namespace", ["research", "work/research"])
async def test_renamed_namespace_reuses_catalog_and_routes_tool(namespace: str) -> None:
    host = Octomate()
    user = await a_user()
    instance = await host.mcp.install(user.id, install_request())
    scope = a_turn(UserProfile(user_id=user.id, user=Relation(user)))
    provider = InstalledMcpProvider(host.mcp, fixed_session(scope))
    upstream = FastMCP("research")

    @upstream.tool
    def answer() -> str:
        return "answered"

    async with connected(host.mcp, upstream) as requests:
        await host.mcp.catalog(user, mcp_id=instance.id, mode=provider.client_mode)
        await host.mcp.update_namespace(
            user, instance.id, McpNamespaceUpdate(namespace=namespace)
        )
        count = len(requests.methods)
        [tool] = await provider.list_tools()
        assert tool.name == f"{namespace.replace('/', '_')}_answer"
        assert await provider.get_tool("personal_research_answer") is None
        resolved = await provider.get_tool(tool.name)
        assert resolved is not None
        assert len(requests.methods) == count
        server = FastMCP("proxy")
        server.add_provider(provider)
        result = await server.call_tool(tool.name, {})
        assert result.content[0] == TextContent(type="text", text="answered")
