"""Saved apps speak standard MCP over Octomate's single authenticated endpoint."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Literal

import httpx2
import pytest
from fastmcp import Client, FastMCP
from fastmcp.apps.config import UI_EXTENSION_ID, UI_MIME_TYPE
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.resources import ResourceContent, ResourceResult
from mcp.client.extension import advertise
from mcp.shared.exceptions import MCPError
from mcp.types import (
    CallToolRequest,
    CallToolRequestParams,
    CallToolResult,
    CompleteRequest,
    ListPromptsRequest,
    ListPromptsResult,
    ListResourcesRequest,
    ListResourcesResult,
    ListResourceTemplatesRequest,
    ListResourceTemplatesResult,
    ListToolsRequest,
    ListToolsResult,
    ReadResourceRequest,
    ReadResourceRequestParams,
    ReadResourceResult,
    Result,
)
from pydantic import AnyHttpUrl, SecretStr
from uuid_utils.compat import uuid7

from octomate.database import async_session
from octomate.managers.auth import AuthManager
from octomate.mcp.artifacts import ARTIFACT_HEADER
from octomate.mcp.base import OCTOMATE_MCP_PATH
from octomate.schemas.artifacts import CapturedMcpAppSource, McpAppArtifact
from octomate.schemas.mcp import McpAppResourceUI, NoAuthMcp, OAuthMcp
from octomate.schemas.oauth import OAuthConnection
from octomate.schemas.user import User
from tests.channels.slack.test_mcp import into
from tests.managers.test_authorization_routes import (
    ORIGIN,
    approve,
    exchange,
    register,
    start,
)
from tests.support.users import a_api_key, a_user, auth_config
from tests.tools.test_artifact_views import SavedApp
from tests.tools.test_artifact_views import saved_app as saved_app
from tests.tools.test_mcp_app_ledger import app_artifact as app_artifact
from tests.tools.test_mcp_app_ledger import app_entry as app_entry
from tests.tools.test_mcp_manager import Requests, connected

REQUESTS = [
    (ListToolsRequest(), ListToolsResult),
    (CallToolRequest(params=CallToolRequestParams(name="refresh")), CallToolResult),
    (ListResourcesRequest(), ListResourcesResult),
    (ListResourceTemplatesRequest(), ListResourceTemplatesResult),
    (
        ReadResourceRequest(
            params=ReadResourceRequestParams(uri="ui://diagrams/app.html")
        ),
        ReadResourceResult,
    ),
    (ListPromptsRequest(), ListPromptsResult),
]


@asynccontextmanager
async def app_connection(
    case: SavedApp,
    *,
    mode: Literal["auto", "legacy"] = "legacy",
    artifact: str | None = None,
    token: str = "app-token",
    authorized: bool = True,
    oauth: bool = False,
) -> AsyncGenerator[tuple[Client[StreamableHttpTransport], Requests]]:
    if case.host.auth is None:
        case.host.auth = AuthManager(auth_config())
    case.host.bearers.auth = case.host.auth
    path = OCTOMATE_MCP_PATH
    headers = {
        "Authorization": f"Bearer {token}",
        ARTIFACT_HEADER: artifact or str(case.artifact.id),
    }
    if oauth:
        case.host.auth.config.oauth_issuer_url = AnyHttpUrl(ORIGIN)
        case.host.dependency_overrides.clear()
        password = SecretStr("Test password1!")
        async with async_session() as database:
            owner = await database.get(User, case.user.id)
            assert owner is not None
            owner.password_hash = await case.host.auth.hash_password(password)
            await database.commit()
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=case.host), base_url=ORIGIN
        ) as browser:
            response = await browser.post(
                "/api/auth/login",
                json={
                    "username": case.user.username,
                    "password": password.get_secret_value(),
                },
                headers={"X-Octomate-Request": "1"},
            )
            assert response.status_code == 204
            client_id = await register(browser, scope="mcp")
            ticket = await start(
                browser, client_id, resource=f"{ORIGIN}{path}", scope="mcp"
            )
            code = await approve(browser, ticket, str(case.user.id))
            issued = await exchange(
                browser, client_id, code, resource=f"{ORIGIN}{path}"
            )
            assert issued.status_code == 200, issued.text
            headers["Authorization"] = f"Bearer {issued.json()['access_token']}"
    elif authorized:
        await a_api_key(case.user, token, scopes=["mcp"])
    origin = case.host.auth.config.oauth_issuer_url or "https://console.example"
    transport = StreamableHttpTransport(
        f"{str(origin).rstrip('/')}{path}",
        headers=headers,
        httpx_client_factory=into(httpx2.ASGITransport(app=case.host)),
    )
    async with (
        connected(case.host.mcp, case.upstream) as requests,
        case.host.fastmcp.router.lifespan_context(case.host.fastmcp),
        Client(
            transport,
            mode=mode,
            extensions=[advertise(UI_EXTENSION_ID, {"mimeTypes": [UI_MIME_TYPE]})],
        ) as client,
    ):
        yield client, requests


@pytest.mark.parametrize("mode", ["legacy", "auto"])
@pytest.mark.parametrize("oauth", [False, True])
async def test_app_uses_standard_mcp_for_discovery_calls_resources_and_prompts(
    saved_app: SavedApp, mode: Literal["legacy", "auto"], oauth: bool
) -> None:
    case = saved_app
    calls: list[str] = []

    @case.upstream.tool(meta={"ui": {"visibility": ["app"]}})
    def refresh(value: str) -> str:
        calls.append(value)
        return value

    @case.upstream.tool(meta={"ui": {"visibility": ["model"]}})
    def model_only() -> str:
        pytest.fail("Model-only tools must not be called")

    @case.upstream.resource("data://bundle")
    def data() -> ResourceResult:
        return ResourceResult(
            [
                ResourceContent(
                    "text ✓", mime_type="text/plain", meta={"vendor": "preserved"}
                ),
                ResourceContent(b"\x00\xff", mime_type="application/octet-stream"),
            ],
            meta={"vendor": {"complete": True}},
        )

    @case.upstream.resource("data://bundle/{name}")
    def named(name: str) -> str:
        return name

    @case.upstream.prompt()
    def describe(value: str) -> str:
        return f"Describe {value}"

    async with app_connection(case, mode=mode, oauth=oauth) as (client, requests):
        tools = await client.list_tools()
        assert [tool.name for tool in tools] == ["refresh"]
        assert calls == []
        result = await client.call_tool_mcp("refresh", {"value": "updated"})
        assert not result.is_error
        assert calls == ["updated"]
        assert {str(resource.uri) for resource in await client.list_resources()} == {
            "ui://diagrams/app.html",
            "data://bundle",
        }
        templates = await client.list_resource_templates()
        assert templates[0].uri_template == "data://bundle/{name}"
        result = await client.read_resource_mcp("data://bundle")
        assert result.contents == data().to_mcp_result("data://bundle").contents
        assert result.meta is not None
        assert result.meta["vendor"] == {"complete": True}
        result = await client.read_resource_mcp("data://bundle/hello")
        assert result.contents[0].model_dump()["text"] == "hello"
        assert [prompt.name for prompt in await client.list_prompts()] == ["describe"]
        prompt = await client.get_prompt("describe", {"value": "this"})
        assert prompt.messages[0].content.model_dump()["text"] == "Describe this"
        assert requests.methods.count("tools/call") == 1


@pytest.mark.parametrize(("message", "result_type"), REQUESTS)
@pytest.mark.parametrize("oauth", [False, True])
@pytest.mark.parametrize(
    "state",
    [
        "other_user",
        "missing",
        "disabled",
        "removed",
        "reinstalled",
        "foreign_installation",
        "captured",
        "oauth_missing",
        "oauth_invalid",
    ],
)
async def test_app_requests_reject_unavailable_sources(
    saved_app: SavedApp,
    message: ListToolsRequest
    | CallToolRequest
    | ListResourcesRequest
    | ListResourceTemplatesRequest
    | ReadResourceRequest
    | ListPromptsRequest,
    result_type: type[Result],
    state: str,
    oauth: bool,
) -> None:
    case = saved_app
    artifact_id = str(case.artifact.id)
    match state:
        case "other_user":
            case.user = await a_user("bob")
        case "missing":
            artifact_id = str(uuid7())
        case "disabled":
            await case.host.mcp.disable(case.user.id, case.source.installation_id)
        case "removed" | "reinstalled" | "oauth_missing" | "oauth_invalid":
            await case.host.mcp.uninstall(case.user.id, case.source.installation_id)
        case "foreign_installation":
            other = await a_user("bob")
            async with async_session() as session:
                installation = NoAuthMcp(
                    user_id=other.id,
                    name="Other",
                    namespace=case.source.namespace,
                    url="https://mcp.example/mcp",
                )
                session.add(installation)
                artifact = await session.get(McpAppArtifact, case.artifact.id)
                assert artifact is not None
                artifact.source = case.source.model_copy(
                    update={"installation_id": installation.id}
                )
                await session.commit()
        case "captured":
            async with async_session() as session:
                artifact = await session.get(McpAppArtifact, case.artifact.id)
                assert artifact is not None
                artifact.source = CapturedMcpAppSource(
                    file_id=uuid7(), ui=McpAppResourceUI()
                )
                await session.commit()
    if state == "reinstalled":
        async with async_session() as session:
            session.add(
                NoAuthMcp(
                    user_id=case.user.id,
                    name="Replacement",
                    namespace=case.source.namespace,
                    url="https://replacement.example/mcp",
                )
            )
            await session.commit()
    if state in {"oauth_missing", "oauth_invalid"}:
        async with async_session() as session:
            installation = OAuthMcp(
                user_id=case.user.id,
                name="Diagrams",
                namespace=case.source.namespace,
                url="https://mcp.example/mcp",
            )
            session.add(installation)
            await session.flush()
            artifact = await session.get(McpAppArtifact, case.artifact.id)
            assert artifact is not None
            artifact.source = case.source.model_copy(
                update={"installation_id": installation.id}
            )
            if state == "oauth_invalid":
                session.add(
                    OAuthConnection(
                        user_id=case.user.id,
                        mcp_id=installation.id,
                        connector_id="mcp",
                        status="invalid",
                        encrypted_tokens=b"revoked secret",
                    )
                )
            await session.commit()
    async with app_connection(case, artifact=artifact_id, oauth=oauth) as (
        client,
        requests,
    ):
        with pytest.raises(MCPError, match="Artifact installation unavailable"):
            await client.session.send_request(message, result_type)
        assert requests.methods == []


@pytest.mark.parametrize(("message", "result_type"), REQUESTS)
@pytest.mark.parametrize("oauth", [False, True])
async def test_app_rechecks_authorization_after_an_allowed_request(
    saved_app: SavedApp,
    message: ListToolsRequest
    | CallToolRequest
    | ListResourcesRequest
    | ListResourceTemplatesRequest
    | ReadResourceRequest
    | ListPromptsRequest,
    result_type: type[Result],
    oauth: bool,
) -> None:
    case = saved_app

    @case.upstream.tool()
    def refresh() -> str:
        return "updated"

    async with app_connection(case, oauth=oauth) as (client, requests):
        await client.session.send_request(message, result_type)
        before = list(requests.methods)
        await case.host.mcp.disable(case.user.id, case.source.installation_id)
        with pytest.raises(MCPError, match="Artifact installation unavailable"):
            await client.session.send_request(message, result_type)
        assert requests.methods == before


async def test_old_rest_operations_are_not_exposed(saved_app: SavedApp) -> None:
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=saved_app.host),
        base_url="https://console.example",
    ) as client:
        for path in (
            "tools",
            "resources",
            "resources/templates",
            "resources/read",
            "prompts",
        ):
            response = await client.get(f"{saved_app.url}/mcp/{path}")
            assert response.status_code == 404
        response = await client.post(
            f"{saved_app.url}/mcp/tools/call", json={"name": "refresh"}
        )
        assert response.status_code == 404


async def test_mcp_does_not_accept_browser_cookies(saved_app: SavedApp) -> None:
    case = saved_app
    async with app_connection(case, oauth=True) as (_, requests):
        assert case.host.auth is not None
        tokens = await case.host.auth.login(
            case.user.username, SecretStr("Test password1!")
        )
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=case.host), base_url=ORIGIN
        ) as browser:
            response = await browser.post(
                f"{OCTOMATE_MCP_PATH}/",
                headers={
                    "Cookie": f"octomate_access={tokens.access_token.get_secret_value()}",
                    "X-Octomate-Request": "1",
                    ARTIFACT_HEADER: str(case.artifact.id),
                    "Accept": "application/json, text/event-stream",
                },
                json={"jsonrpc": "2.0", "id": 10, "method": "tools/list"},
            )
        assert response.status_code == 401
        assert "Bearer" in response.headers["www-authenticate"]
        assert requests.methods == []


async def test_scoped_oauth_refuses_non_app_methods(saved_app: SavedApp) -> None:
    async with app_connection(saved_app, oauth=True) as (app, requests):
        with pytest.raises(MCPError, match="MCP app method unavailable"):
            await app.session.send_request(
                CompleteRequest.model_validate(
                    {
                        "method": "completion/complete",
                        "params": {
                            "ref": {"type": "ref/prompt", "name": "describe"},
                            "argument": {"name": "value", "value": ""},
                        },
                    }
                ),
                Result,
            )
        assert requests.methods == []


async def test_sdk_follows_upstream_catalog_pages(saved_app: SavedApp) -> None:
    case = saved_app
    case.upstream = FastMCP("paged", list_page_size=1)

    def tool() -> str:
        pytest.fail("Discovery must not execute tools")

    for name in ("first", "second"):
        case.upstream.tool(name=name, meta={"vendor": name})(tool)
    async with app_connection(case) as (client, requests):
        tools = await client.list_tools()
        assert {tool.name for tool in tools} == {"first", "second"}
        assert {tool.meta["vendor"] for tool in tools if tool.meta} == {
            "first",
            "second",
        }
        assert requests.methods.count("tools/list") == 2


@pytest.mark.parametrize("credential", ["missing", "invalid", "wrong_scope", "revoked"])
async def test_artifact_header_does_not_bypass_mcp_authentication(
    saved_app: SavedApp, credential: str
) -> None:
    case = saved_app
    case.host.auth = AuthManager(auth_config())
    case.host.bearers.auth = case.host.auth
    token = "mcp-token"
    if credential in {"wrong_scope", "revoked"}:
        key = await a_api_key(
            case.user,
            token,
            scopes=["hooks"] if credential == "wrong_scope" else ["mcp"],
        )
        if credential == "revoked":
            await case.host.auth.revoke_api_key(case.user.id, key.id)
    headers = {
        ARTIFACT_HEADER: str(case.artifact.id),
        "Accept": "application/json, text/event-stream",
    }
    if credential != "missing":
        headers["Authorization"] = f"Bearer {token}"
    async with (
        connected(case.host.mcp, case.upstream) as requests,
        case.host.fastmcp.router.lifespan_context(case.host.fastmcp),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=case.host),
            base_url="https://console.example",
        ) as client,
    ):
        response = await client.post(
            f"{OCTOMATE_MCP_PATH}/",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert response.status_code == 401
        assert requests.methods == []


async def test_artifact_selection_is_rechecked_per_request(saved_app: SavedApp) -> None:
    case = saved_app
    other = await a_user("bob")
    foreign = McpAppArtifact(
        owner_id=other.id,
        title=case.artifact.title,
        source=case.source,
        invocation=case.artifact.invocation,
    )
    async with async_session() as session:
        session.add(foreign)
        await session.commit()

    @case.upstream.tool()
    def refresh() -> str:
        return "updated"

    async with app_connection(case) as (client, requests):
        assert [tool.name for tool in await client.list_tools()] == ["refresh"]
        before = list(requests.methods)
        transport = StreamableHttpTransport(
            f"https://console.example{OCTOMATE_MCP_PATH}",
            headers={
                "Authorization": "Bearer app-token",
                ARTIFACT_HEADER: str(foreign.id),
            },
            httpx_client_factory=into(httpx2.ASGITransport(app=case.host)),
        )
        async with Client(transport, mode="legacy") as foreign_client:
            with pytest.raises(MCPError, match="Artifact installation unavailable"):
                await foreign_client.list_tools()
        assert requests.methods == before
        assert [tool.name for tool in await client.list_tools()] == ["refresh"]


@pytest.mark.parametrize(
    ("resource", "scope", "revoked", "allowed"),
    [
        (f"{ORIGIN}{OCTOMATE_MCP_PATH}", "mcp", False, True),
        (f"{ORIGIN}/api", "api:read", False, False),
        (f"{ORIGIN}{OCTOMATE_MCP_PATH}", "mcp", True, False),
    ],
)
async def test_artifact_connection_uses_the_existing_mcp_oauth_audience(
    saved_app: SavedApp, resource: str, scope: str, revoked: bool, allowed: bool
) -> None:
    case = saved_app
    config = auth_config()
    config.oauth_issuer_url = AnyHttpUrl(ORIGIN)
    auth = AuthManager(config)
    case.host.auth = auth
    case.host.bearers.auth = auth
    case.host.dependency_overrides.clear()
    password = SecretStr("Strong-password1!")
    async with async_session() as session:
        user = await session.get(User, case.user.id)
        assert user is not None
        user.password_hash = await auth.hash_password(password)
        await session.commit()
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=case.host), base_url=ORIGIN
    ) as browser:
        response = await browser.post(
            "/api/auth/login",
            json={
                "username": case.user.username,
                "password": password.get_secret_value(),
            },
            headers={"X-Octomate-Request": "1"},
        )
        assert response.status_code == 204
        client_id = await register(browser, scope=scope)
        ticket = await start(browser, client_id, resource=resource, scope=scope)
        code = await approve(browser, ticket, str(case.user.id))
        issued = await exchange(browser, client_id, code, resource=resource)
        assert issued.status_code == 200, issued.text
        token = issued.json()["access_token"]
        assert isinstance(token, str)
        if revoked:
            response = await browser.post(
                "/oauth/revoke", data={"client_id": client_id, "token": token}
            )
            assert response.status_code == 200
    if allowed:
        async with app_connection(case, token=token, authorized=False) as (client, _):
            result = await client.list_tools_mcp()
            assert result.tools == []
        return
    async with (
        connected(case.host.mcp, case.upstream) as requests,
        case.host.fastmcp.router.lifespan_context(case.host.fastmcp),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=case.host), base_url=ORIGIN
        ) as client,
    ):
        response = await client.post(
            f"{OCTOMATE_MCP_PATH}/",
            headers={
                "Authorization": f"Bearer {token}",
                ARTIFACT_HEADER: str(case.artifact.id),
                "Accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert response.status_code == 401
        assert requests.methods == []
