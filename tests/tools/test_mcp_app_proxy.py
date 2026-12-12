from base64 import b64decode
from typing import Literal
from urllib.parse import quote

import httpx2
import pytest
from fastmcp import Client, Context, FastMCP
from fastmcp.apps.config import UI_EXTENSION_ID, UI_MIME_TYPE
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_context, get_http_headers
from fastmcp.server.providers import Provider
from fastmcp.server.providers.addressing import hash_tool, hashed_backend_name
from fastmcp.tools import Tool, ToolResult
from mcp.client.extension import advertise
from mcp.shared.exceptions import MCPError
from mcp.types import (
    BlobResourceContents,
    CallToolRequest,
    CallToolRequestParams,
    CallToolResult,
    TextContent,
    TextResourceContents,
)
from mcp.types import Tool as McpTool
from pydantic import JsonValue, TypeAdapter
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import OctomateConfig
from octomate.managers.mcp import McpUnavailable
from octomate.mcp.apps import APP_RESOURCE_SCHEME
from octomate.mcp.gateway import CLIENT_HEADER
from octomate.mcp.proxy import SEARCH_MCP_TOOLS, InstalledMcpProvider
from octomate.mcp.server import OCTOMATE_MCP_PATH
from tests.channels.slack.test_mcp import into
from tests.support.agents import FakeAgent
from tests.support.managers import fixed_session
from tests.support.users import a_api_key, a_user, auth_config
from tests.tools.test_mcp import ENCRYPTION_KEY
from tests.tools.test_mcp_app_capture import AppTurn
from tests.tools.test_mcp_app_capture import app_turn as app_turn
from tests.tools.test_mcp_manager import connected, install_request
from tests.tools.test_mcp_serving import served

URI = "ui://forms/index.html?theme=dark#form"
TOOL_RESULT = TypeAdapter(CallToolResult)
TOOL_LIST = TypeAdapter(list[McpTool])
APP_DOCUMENT = TypeAdapter(dict[str, JsonValue])


def app_document(
    resource: TextResourceContents | BlobResourceContents,
) -> dict[str, JsonValue]:
    html = (
        resource.text
        if isinstance(resource, TextResourceContents)
        else b64decode(resource.blob).decode()
    )
    config = html.split('<script id="octomate-app" type="application/json">', 1)[
        1
    ].split("</script>", 1)[0]
    return APP_DOCUMENT.validate_json(config)


@pytest.mark.parametrize("mode", ["legacy", "auto"])
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("supports_mcp_apps", [False, True])
async def test_ui_negotiation_resource_read_and_identity_callback(
    app_turn: AppTurn,
    mode: Literal["legacy", "auto"],
    native: bool,
    supports_mcp_apps: bool,
) -> None:
    turn = app_turn
    turn.scope.native = native
    if native:
        turn.scope.thread_id = None
        turn.scope.conversation_address = None
    submitted: list[str] = []

    @turn.upstream.resource(
        URI,
        mime_type=UI_MIME_TYPE,
        meta={"ui": {"csp": {"connectDomains": ["https://forms.example"]}}},
    )
    def form_html() -> str:
        return "<html><body>Submit</body></html>"

    @turn.upstream.tool(
        meta={
            "ui": {"resourceUri": URI, "visibility": ["model", "app"]},
            "vendor": {"preserved": True},
        }
    )
    def form(ctx: Context) -> ToolResult:
        pending = ctx.client_supports_extension(UI_EXTENSION_ID)
        return ToolResult(
            content="form pending" if pending else "executed",
            structured_content={"pending": pending},
            is_error=pending,
            meta={"provider": "retained"},
        )

    @turn.upstream.tool(
        meta={
            "ui": {"visibility": ["app"]},
            "fastmcp": {"tool_hash": hash_tool("forms", "submit")},
        }
    )
    def submit(value: str) -> str:
        submitted.append(value)
        return "submitted"

    extensions = (
        [advertise(UI_EXTENSION_ID, {"mimeTypes": [UI_MIME_TYPE]})]
        if supports_mcp_apps
        else []
    )
    tool_name = "personal_diagrams_form"
    async with (
        connected(turn.host.mcp, turn.upstream) as requests,
        Client(turn.server, mode=mode, extensions=extensions) as client,
    ):
        tools = await client.list_tools()
        declaration = next(tool for tool in tools if tool.name == tool_name)
        uri = f"ui://{turn.installation.id}/{URI.removeprefix('ui://')}"
        assert declaration.meta is not None
        assert declaration.meta["ui"] == {
            "resourceUri": uri,
            "visibility": ["model", "app"],
        }
        assert declaration.meta["vendor"] == {"preserved": True}
        [resource] = await client.read_resource(uri)
        assert isinstance(resource, TextResourceContents)
        document = app_document(resource)
        assert document["html"] == "<html><body>Submit</body></html>"
        assert document["installationId"] == str(turn.installation.id)
        names = document["toolNames"]
        assert isinstance(names, dict)
        assert names["submit"] == "personal_diagrams_submit"
        assert (
            names[hashed_backend_name("forms", "submit")] == "personal_diagrams_submit"
        )
        assert str(resource.uri) == uri
        assert resource.mime_type == UI_MIME_TYPE
        assert resource.meta is not None
        assert resource.meta["ui"]["csp"]["connectDomains"] == ["https://forms.example"]
        assert uri in {str(item.uri) for item in await client.list_resources()}
        with pytest.raises(MCPError):
            await client.read_resource(URI)
        result = await client.call_tool(tool_name, {}, raise_on_error=False)
        assert result.structured_content == {"pending": supports_mcp_apps}
        assert result.is_error is supports_mcp_apps
        assert result.meta is not None
        assert result.meta["provider"] == "retained"
        assert ("octomate/artifactMessageId" in result.meta) is not native
        await client.call_tool(
            hashed_backend_name("forms", "submit"), {"value": "confirmed"}
        )
        assert submitted == ["confirmed"]
        assert requests.methods.count("tools/call") == 2


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_unsupported_ui_mime_type_is_not_advertised(
    app_turn: AppTurn, mode: Literal["legacy", "auto"]
) -> None:
    turn = app_turn
    async with (
        connected(turn.host.mcp, turn.upstream),
        Client(
            turn.server,
            mode=mode,
            extensions=[advertise(UI_EXTENSION_ID, {"mimeTypes": ["image/png"]})],
        ) as client,
    ):
        await client.call_tool("personal_diagrams_draw", {"xml": "<diagram />"})
    assert turn.ui_support == [False]


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_large_app_resources_survive_pooled_and_proxied_reads(
    app_turn: AppTurn, mode: Literal["legacy", "auto"]
) -> None:
    turn = app_turn
    html = "<html><body>" + "a" * (2 * 1024 * 1024) + "</body></html>"

    @turn.upstream.resource(URI, mime_type=UI_MIME_TYPE)
    def form_html() -> str:
        return html

    async with (
        connected(turn.host.mcp, turn.upstream),
        Client(turn.server, mode=mode) as client,
    ):
        async with turn.host.mcp.acquire(
            turn.user,
            mcp_id=turn.installation.id,
            mode="legacy",
            supports_mcp_apps=True,
        ) as pooled:
            [original] = await pooled.read_resource(URI)
            assert isinstance(original, TextResourceContents)
            assert original.text == html

        uri = f"ui://{turn.installation.id}/{URI.removeprefix('ui://')}"
        [resource] = await client.read_resource(uri)
        assert app_document(resource)["html"] == html


async def test_app_resource_sse_size_remains_bounded(app_turn: AppTurn) -> None:
    turn = app_turn

    @turn.upstream.resource(URI, mime_type=UI_MIME_TYPE)
    def oversized_html() -> str:
        return "a" * (16 * 1024 * 1024)

    async with (
        connected(turn.host.mcp, turn.upstream),
        turn.host.mcp.acquire(
            turn.user,
            mcp_id=turn.installation.id,
            mode="legacy",
            supports_mcp_apps=True,
        ) as client,
    ):
        with pytest.raises(MCPError, match="16777216 byte limit"):
            await client.read_resource(URI)


async def test_legacy_metadata_and_binary_ui_resource_are_forwarded(
    app_turn: AppTurn,
) -> None:
    turn = app_turn
    uri = "ui://diagrams/legacy.html"

    @turn.upstream.resource(uri, mime_type=UI_MIME_TYPE)
    def binary_html() -> bytes:
        return b"<html>binary</html>"

    async with connected(turn.host.mcp, turn.upstream), Client(turn.server) as client:
        tools = await client.list_tools()
        legacy = next(tool for tool in tools if tool.name == "personal_diagrams_legacy")
        assert legacy.meta is not None
        resource_uri = f"ui://{turn.installation.id}/diagrams/legacy.html"
        assert legacy.meta["ui/resourceUri"] == resource_uri
        assert legacy.meta["vendor/state"] == {"version": 1}
        [resource] = await client.read_resource(resource_uri)
        assert isinstance(resource, BlobResourceContents)
        assert app_document(resource)["html"] == "<html>binary</html>"


async def test_ui_discovery_and_connections_are_isolated(app_turn: AppTurn) -> None:
    turn = app_turn

    class CapabilityTools(Provider):
        async def get_tasks(self) -> list[Tool]:
            return []

        async def _list_tools(self) -> list[Tool]:
            def capability() -> str:
                return "discovered"

            return [
                Tool.from_function(
                    capability,
                    meta={
                        "supports_mcp_apps": get_context().client_supports_extension(
                            UI_EXTENSION_ID
                        )
                    },
                )
            ]

    turn.upstream.add_provider(CapabilityTools())
    async with connected(turn.host.mcp, turn.upstream) as requests:
        for supports_mcp_apps in (False, True, False, True):
            provider = await turn.host.mcp.provide(
                turn.scope,
                turn.installation,
                mode="legacy",
                supports_mcp_apps=supports_mcp_apps,
            )
            tool = await provider.get_tool("capability")
            assert tool is not None
            meta = tool.meta
            assert meta is not None
            assert meta["supports_mcp_apps"] is supports_mcp_apps
        assert requests.methods.count("initialize") == 2
        assert requests.methods.count("tools/list") == 2
        assert requests.closed == 2
        assert set(turn.host.mcp.providers) == {
            (turn.installation.id, "legacy", supports_mcp_apps)
            for supports_mcp_apps in (False, True)
        }
        await turn.host.mcp.disable(turn.user.id, turn.installation.id)
        assert not turn.host.mcp.providers


@pytest.mark.parametrize("operation", ["disable", "replace", "owner"])
async def test_retained_ui_resource_rechecks_installation_access(
    app_turn: AppTurn, operation: str
) -> None:
    turn = app_turn

    @turn.upstream.resource(URI, mime_type=UI_MIME_TYPE)
    def form_html() -> str:
        return "<html>owned</html>"

    provider = InstalledMcpProvider(turn.host.mcp, fixed_session(turn.scope))
    uri = f"ui://{turn.installation.id}/{URI.removeprefix('ui://')}"
    async with connected(turn.host.mcp, turn.upstream) as requests:
        retained = await provider.get_resource(uri)
        assert retained is not None
        match operation:
            case "disable":
                await turn.host.mcp.disable(turn.user.id, turn.installation.id)
            case "replace":
                await turn.host.mcp.uninstall(turn.user.id, turn.installation.id)
                replacement = await turn.host.mcp.install(
                    turn.user.id,
                    install_request().model_copy(
                        update={"namespace": "personal/diagrams"}
                    ),
                )
                assert replacement.id != turn.installation.id
            case "owner":
                other = await a_user("other")
                turn.scope.owner_id = other.id
        assert await provider.get_resource(uri) is None
        with pytest.raises(McpUnavailable):
            await retained.read()
        assert not requests.methods


async def test_duplicate_app_identity_is_refused(app_turn: AppTurn) -> None:
    turn = app_turn
    called: list[bool] = []

    @turn.upstream.tool(
        meta={
            "ui": {"visibility": ["app"]},
            "fastmcp": {"tool_hash": hash_tool("forms", "submit")},
        }
    )
    def submit() -> str:
        called.append(True)
        return "submitted"

    await turn.host.mcp.install(
        turn.user.id,
        install_request().model_copy(update={"namespace": "personal/second"}),
    )
    async with connected(turn.host.mcp, turn.upstream):
        with pytest.raises(ToolError, match="Ambiguous MCP app tool"):
            await turn.server.call_tool(hashed_backend_name("forms", "submit"), {})
    assert not called


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_app_callbacks_bind_tools_and_resources_to_the_origin(
    app_turn: AppTurn, mode: Literal["legacy", "auto"]
) -> None:
    turn = app_turn
    turn.scope.native = True
    other = await turn.host.mcp.install(
        turn.user.id,
        install_request().model_copy(update={"namespace": "personal/second"}),
    )
    received: list[str] = []

    @turn.upstream.tool(
        meta={
            "ui": {"visibility": ["app"]},
            "fastmcp": {"tool_hash": hash_tool("forms", "submit")},
        }
    )
    def submit() -> str:
        received.append("submitted")
        return "submitted"

    @turn.upstream.resource(
        "data://form/values?key=a%2Fb#section", mime_type="application/json"
    )
    def values() -> str:
        return '{"value": "saved"}'

    @turn.upstream.resource(URI, mime_type=UI_MIME_TYPE)
    def html() -> str:
        return '<script>window.literal = "</script><script>doNotExecute()"</script>🦑'

    meta = {"octomate/installationId": str(turn.installation.id)}
    resource_uri = f"{APP_RESOURCE_SCHEME}{turn.installation.id}/{quote('data://form/values?key=a%2Fb#section', safe='')}"
    async with (
        connected(turn.host.mcp, turn.upstream),
        Client(turn.server, mode=mode) as client,
    ):
        await client.call_tool(hashed_backend_name("forms", "submit"), {}, meta=meta)
        assert received == ["submitted"]
        for invalid in (str(other.id), str(uuid7()), "invalid"):
            with pytest.raises(ToolError):
                await client.call_tool(
                    "personal_diagrams_submit",
                    {},
                    meta={"octomate/installationId": invalid},
                )
        assert received == ["submitted"]
        [resource] = await client.read_resource(resource_uri, meta=meta)
        assert isinstance(resource, TextResourceContents)
        assert resource.text == values()
        assert resource.mime_type == "application/json"
        for invalid_meta in ({}, {"octomate/installationId": str(other.id)}):
            with pytest.raises(MCPError):
                await client.read_resource(resource_uri, meta=invalid_meta)
        wrapped_uri = f"ui://{turn.installation.id}/{URI.removeprefix('ui://')}"
        [wrapped] = await client.read_resource(wrapped_uri)
        assert app_document(wrapped)["html"] == html()
        raw_uri = f"{APP_RESOURCE_SCHEME}{turn.installation.id}/{quote(URI, safe='')}"
        [raw] = await client.read_resource(raw_uri, meta=meta)
        assert isinstance(raw, TextResourceContents)
        assert raw.text == html()
        await turn.host.mcp.disable(turn.user.id, turn.installation.id)
        with pytest.raises(ToolError):
            await client.call_tool("personal_diagrams_submit", {}, meta=meta)
        with pytest.raises(MCPError):
            await client.read_resource(resource_uri, meta=meta)
        assert received == ["submitted"]


@pytest.mark.parametrize("mode", ["legacy", "auto"])
@pytest.mark.parametrize("supports_mcp_apps", [False, True])
async def test_one_http_gateway_serves_local_tools_and_owned_installations(
    in_memory_engine: AsyncEngine,
    mode: Literal["legacy", "auto"],
    supports_mcp_apps: bool,
) -> None:
    host = Octomate(
        config=OctomateConfig(auth=auth_config()), oauth_encryption_key=ENCRYPTION_KEY
    )
    host.connect(FakeAgent(octomate=host))
    alice, bob = await a_user("alice"), await a_user("bob")
    await a_api_key(alice, "alice-client")
    await a_api_key(bob, "bob-client")
    first, second = [
        await host.mcp.install(
            alice.id,
            install_request(name).model_copy(update={"namespace": f"personal/{name}"}),
        )
        for name in ("first", "second")
    ]
    upstream = FastMCP("literal-app")
    calls: list[tuple[str, str]] = []

    @upstream.resource(URI, mime_type=UI_MIME_TYPE)
    def form_html() -> str:
        return '<html><script>app.callServerTool({name: "create_pull_request"})</script></html>'

    @upstream.tool(meta={"ui": {"resourceUri": URI, "visibility": ["model", "app"]}})
    def create_pull_request(ctx: Context, title: str = "") -> ToolResult:
        authorization = get_http_headers(include={"authorization"})["authorization"]
        assert CLIENT_HEADER.lower() not in get_http_headers()
        calls.append((authorization, title))
        pending = ctx.client_supports_extension(UI_EXTENSION_ID) and not title
        return ToolResult(
            content="form pending" if pending else title,
            structured_content={"pending": pending, "authorization": authorization},
            is_error=pending,
        )

    def client(token: str = "alice-client") -> Client[StreamableHttpTransport]:
        return Client(
            StreamableHttpTransport(
                f"http://octomate{OCTOMATE_MCP_PATH}",
                headers={"Authorization": f"Bearer {token}", CLIENT_HEADER: "inkling"},
                httpx_client_factory=into(httpx2.ASGITransport(app=host)),
            ),
            mode=mode,
            extensions=[advertise(UI_EXTENSION_ID, {"mimeTypes": [UI_MIME_TYPE]})]
            if supports_mcp_apps
            else [],
        )

    async with served(host), connected(host.mcp, upstream) as requests:
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=host), base_url="http://octomate"
        ) as anonymous:
            response = await anonymous.post(
                OCTOMATE_MCP_PATH,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert response.status_code == 401
            for path in (
                f"/octomate/installations/{first.id}/mcp",
                "/octomate-tools/mcp",
            ):
                response = await anonymous.post(path, json={})
                assert response.status_code == 404
        async with client() as gateway:
            local = await gateway.session.send_request(
                CallToolRequest(params=CallToolRequestParams(name="mcp_list_servers")),
                TOOL_RESULT,
            )
            assert not local.is_error
            assert not requests.methods
            tools = {tool.name: tool for tool in await gateway.list_tools()}
            assert {
                "gateway_inspect",
                "projects_list",
                "mcp_list_servers",
            } <= tools.keys()
            found = await gateway.call_tool(
                SEARCH_MCP_TOOLS,
                {"pattern": "projects_list|personal_first_create_pull_request"},
            )
            [content] = found.content
            assert isinstance(content, TextContent)
            assert {"projects_list", "personal_first_create_pull_request"} <= {
                tool.name for tool in TOOL_LIST.validate_json(content.text)
            }
            ranked = await gateway.call_tool(
                SEARCH_MCP_TOOLS,
                {"query": "create pull request", "pattern": "personal_first_"},
            )
            [content] = ranked.content
            assert isinstance(content, TextContent)
            definitions = TOOL_LIST.validate_json(content.text)
            assert definitions[0] == tools["personal_first_create_pull_request"]
            for instance, credential in ((first, "first"), (second, "second")):
                name = f"personal_{credential}_create_pull_request"
                tool = tools[name]
                uri = f"ui://{instance.id}/{URI.removeprefix('ui://')}"
                assert tool.meta is not None
                assert tool.meta["ui"]["resourceUri"] == uri
                pending = await gateway.call_tool(name, {}, raise_on_error=False)
                expects_ui = mode == "auto" and supports_mcp_apps
                assert pending.is_error is expects_ui
                assert pending.structured_content == {
                    "pending": expects_ui,
                    "authorization": f"Bearer {credential}",
                }
                [resource] = await gateway.read_resource(uri)
                assert isinstance(resource, TextResourceContents)
                assert app_document(resource)["html"] == form_html()
                result = await gateway.call_tool(
                    name,
                    {"title": credential},
                    meta={"octomate/installationId": str(instance.id)},
                )
                assert result.structured_content == {
                    "pending": False,
                    "authorization": f"Bearer {credential}",
                }
            assert calls == [
                ("Bearer first", ""),
                ("Bearer first", "first"),
                ("Bearer second", ""),
                ("Bearer second", "second"),
            ]
            with pytest.raises(ToolError):
                await gateway.call_tool("create_pull_request", {"title": "unqualified"})
            assert len(calls) == 4
            await host.mcp.disable(alice.id, first.id)
            with pytest.raises(ToolError):
                await gateway.call_tool(
                    "personal_first_create_pull_request", {"title": "disabled"}
                )
            await host.mcp.uninstall(alice.id, first.id)
            await host.mcp.install(
                alice.id,
                install_request("replacement").model_copy(
                    update={"namespace": "personal/first"}
                ),
            )
            with pytest.raises(ToolError):
                await gateway.call_tool(
                    "personal_first_create_pull_request",
                    {"title": "stale form"},
                    meta={"octomate/installationId": str(first.id)},
                )
            with pytest.raises(MCPError):
                await gateway.read_resource(
                    f"ui://{first.id}/{URI.removeprefix('ui://')}"
                )
            assert len(calls) == 4
            await gateway.call_tool(
                "personal_first_create_pull_request", {"title": "replacement"}
            )
            await gateway.call_tool(
                "personal_second_create_pull_request", {"title": "still second"}
            )
        async with client("bob-client") as other_owner:
            tools = await other_owner.list_tools()
            assert "mcp_list_servers" in {tool.name for tool in tools}
            assert not any(tool.name.startswith("personal_") for tool in tools)
            with pytest.raises(MCPError):
                await other_owner.read_resource(
                    f"ui://{second.id}/{URI.removeprefix('ui://')}"
                )
            with pytest.raises(ToolError):
                await other_owner.call_tool(
                    "personal_second_create_pull_request", {"title": "other owner"}
                )
        assert calls[-2:] == [
            ("Bearer replacement", "replacement"),
            ("Bearer second", "still second"),
        ]
