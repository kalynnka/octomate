"""Artifact discovery stays bound to its owner and original MCP installation."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx2
import pytest
from fastmcp import Client
from fastmcp.resources import ResourceContent, ResourceResult
from mcp.shared.exceptions import MCPError
from mcp.types import (
    ListPromptsResult,
    ListResourcesResult,
    ListResourceTemplatesResult,
    ListToolsResult,
    ReadResourceResult,
)
from pydantic import JsonValue
from uuid_utils.compat import uuid7

from octomate.auth import current_session, current_user
from octomate.database import async_session
from octomate.managers.auth import AuthManager
from octomate.schemas.artifacts import CapturedMcpAppSource, McpAppArtifact
from octomate.schemas.authorization import OAuthPrincipal
from octomate.schemas.mcp import McpAppResourceUI, NoAuthMcp, OAuthMcp
from octomate.schemas.oauth import OAuthConnection
from octomate.types.auth import OAuthScope
from tests.support.users import a_user, auth_config
from tests.tools.test_artifact_views import SavedApp
from tests.tools.test_artifact_views import saved_app as saved_app
from tests.tools.test_mcp_app_ledger import app_artifact as app_artifact
from tests.tools.test_mcp_app_ledger import app_entry as app_entry
from tests.tools.test_mcp_manager import connected

APP_READ_METHODS = {
    "tools": "list_tools_mcp",
    "resources": "list_resources_mcp",
    "resources/templates": "list_resource_templates_mcp",
    "resources/read?uri=ui://diagrams/app.html": "read_resource_mcp",
    "prompts": "list_prompts_mcp",
}


@pytest.mark.parametrize(
    ("meta", "visible"),
    [
        ({}, True),
        ({"ui": {}}, True),
        ({"ui": {"visibility": ["app"]}}, True),
        ({"ui": {"visibility": ["model", "app"]}}, True),
        ({"ui": {"visibility": ["model"]}}, False),
        ({"ui": {"visibility": []}}, False),
    ],
)
async def test_app_tool_discovery_filters_visibility_without_execution(
    saved_app: SavedApp, meta: dict[str, JsonValue], visible: bool
) -> None:
    case = saved_app

    @case.upstream.tool(meta=meta)
    def refresh() -> str:
        pytest.fail("Discovery must not execute tools")

    async with (
        connected(case.host.mcp, case.upstream) as requests,
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=case.host),
            base_url="https://console.example",
        ) as client,
    ):
        response = await client.get(f"{case.url}/mcp/tools")
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        assert [tool["name"] for tool in response.json()["tools"]] == (
            ["refresh"] if visible else []
        )
        assert requests.methods.count("tools/list") == 1
        assert "tools/call" not in requests.methods
        assert "resources/read" not in requests.methods


@pytest.mark.parametrize("visible", [False, True])
async def test_app_tools_preserve_pagination_and_metadata(
    saved_app: SavedApp, monkeypatch: pytest.MonkeyPatch, visible: bool
) -> None:
    case = saved_app
    result = ListToolsResult.model_validate(
        {
            "tools": [
                {
                    "name": "refresh",
                    "inputSchema": {"type": "object", "default": None},
                    "_meta": {
                        "ui": {"visibility": ["app"] if visible else ["model"]},
                        "vendor": {"retained": None},
                    },
                }
            ],
            "nextCursor": "opaque next/+==",
            "_meta": {"vendor": {"page": 2}},
        }
    )
    listing = AsyncMock(return_value=result)
    monkeypatch.setattr(Client, "list_tools_mcp", listing)
    async with (
        connected(case.host.mcp, case.upstream),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=case.host),
            base_url="https://console.example",
        ) as client,
    ):
        response = await client.get(
            f"{case.url}/mcp/tools", params={"cursor": "opaque previous/+=="}
        )
    assert response.status_code == 200, response.text
    expected = result.model_dump(mode="json", by_alias=True, exclude_unset=True)
    if not visible:
        expected["tools"] = []
    assert response.json() == expected
    listing.assert_awaited_once_with(cursor="opaque previous/+==")


@pytest.mark.parametrize("endpoint", APP_READ_METHODS)
@pytest.mark.parametrize(
    "state",
    [
        "anonymous",
        "other_user",
        "missing",
        "disabled",
        "removed",
        "reinstalled",
        "foreign_installation",
        "captured",
    ],
)
async def test_app_discovery_rejects_unavailable_sources(
    saved_app: SavedApp, state: str, endpoint: str
) -> None:
    case = saved_app
    url = f"{case.url}/mcp/{endpoint}"
    match state:
        case "anonymous":
            case.host.auth = AuthManager(auth_config())
            case.host.dependency_overrides.clear()
        case "other_user":
            other = await a_user("bob")
            case.host.dependency_overrides[current_user] = lambda: other
        case "missing":
            url = f"/api/artifacts/{uuid7()}/mcp/{endpoint}"
        case "disabled":
            await case.host.mcp.disable(case.user.id, case.source.installation_id)
        case "removed" | "reinstalled":
            await case.host.mcp.uninstall(case.user.id, case.source.installation_id)
        case "foreign_installation":
            other = await a_user("bob")
            async with async_session() as session:
                instance = NoAuthMcp(
                    user_id=other.id,
                    name="Other diagrams",
                    namespace=case.source.namespace,
                    url="https://mcp.example/mcp",
                )
                session.add(instance)
                artifact = await session.get(McpAppArtifact, case.artifact.id)
                assert artifact is not None
                artifact.source = case.source.model_copy(
                    update={"installation_id": instance.id}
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
    async with (
        connected(case.host.mcp, case.upstream) as requests,
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=case.host),
            base_url="https://console.example",
        ) as client,
    ):
        response = await client.get(url)
        assert response.status_code == (401 if state == "anonymous" else 404)
        assert requests.methods == []


@pytest.mark.parametrize("endpoint", APP_READ_METHODS)
@pytest.mark.parametrize("grant", [False, True])
async def test_app_discovery_requires_current_upstream_authorization(
    saved_app: SavedApp, grant: bool, endpoint: str
) -> None:
    case = saved_app
    await case.host.mcp.uninstall(case.user.id, case.source.installation_id)
    async with async_session() as session:
        instance = OAuthMcp(
            user_id=case.user.id,
            name="Diagrams",
            namespace=case.source.namespace,
            url="https://mcp.example/mcp",
        )
        session.add(instance)
        await session.flush()
        artifact = await session.get(McpAppArtifact, case.artifact.id)
        assert artifact is not None
        artifact.source = case.source.model_copy(
            update={"installation_id": instance.id}
        )
        if grant:
            session.add(
                OAuthConnection(
                    user_id=case.user.id,
                    mcp_id=instance.id,
                    connector_id="mcp",
                    status="invalid",
                    encrypted_tokens=b"revoked secret",
                )
            )
        await session.commit()
    async with (
        connected(case.host.mcp, case.upstream) as requests,
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=case.host),
            base_url="https://console.example",
        ) as client,
    ):
        response = await client.get(f"{case.url}/mcp/{endpoint}")
        assert response.status_code == 404
        assert "secret" not in response.text
        assert requests.methods == []


@pytest.mark.parametrize("endpoint", APP_READ_METHODS)
@pytest.mark.parametrize("scopes", [["api:read"], ["api:write"]])
async def test_app_discovery_applies_api_scopes(
    saved_app: SavedApp, scopes: list[OAuthScope], endpoint: str
) -> None:
    case = saved_app
    principal = OAuthPrincipal(
        grant_id=uuid7(),
        client_id=uuid7(),
        user_id=case.user.id,
        resource="https://console.example/api",
        scopes=scopes,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    case.host.dependency_overrides.clear()
    case.host.dependency_overrides[current_session] = lambda: principal
    async with (
        connected(case.host.mcp, case.upstream) as requests,
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=case.host),
            base_url="https://console.example",
        ) as client,
    ):
        response = await client.get(f"{case.url}/mcp/{endpoint}")
        assert response.status_code == (200 if "api:read" in scopes else 403)
        assert bool(requests.methods) is ("api:read" in scopes)


@pytest.mark.parametrize(("endpoint", "method"), APP_READ_METHODS.items())
async def test_app_discovery_hides_upstream_error_details(
    saved_app: SavedApp, monkeypatch: pytest.MonkeyPatch, endpoint: str, method: str
) -> None:
    case = saved_app
    monkeypatch.setattr(
        Client,
        method,
        AsyncMock(side_effect=MCPError(-32000, "secret")),
    )
    async with (
        connected(case.host.mcp, case.upstream),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=case.host),
            base_url="https://console.example",
        ) as client,
    ):
        response = await client.get(f"{case.url}/mcp/{endpoint}")
        assert response.status_code == 502
        assert response.json() == {"detail": "MCP app request failed"}
        assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("endpoint", APP_READ_METHODS)
async def test_app_discovery_rechecks_access_after_an_allowed_page(
    saved_app: SavedApp, endpoint: str
) -> None:
    case = saved_app
    async with (
        connected(case.host.mcp, case.upstream) as requests,
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=case.host),
            base_url="https://console.example",
        ) as client,
    ):
        assert (await client.get(f"{case.url}/mcp/{endpoint}")).status_code == 200
        methods = list(requests.methods)
        await case.host.mcp.disable(case.user.id, case.source.installation_id)
        response = await client.get(f"{case.url}/mcp/{endpoint}")
        assert response.status_code == 404
        assert requests.methods == methods


@pytest.mark.parametrize(
    ("endpoint", "result"),
    [
        (
            "resources",
            ListResourcesResult.model_validate(
                {
                    "resources": [
                        {"name": "data", "uri": "data://bundle", "_meta": {"x": None}}
                    ],
                    "nextCursor": "opaque next/+==",
                    "_meta": {"page": 2},
                }
            ),
        ),
        (
            "resources/templates",
            ListResourceTemplatesResult.model_validate(
                {
                    "resourceTemplates": [
                        {
                            "name": "data",
                            "uriTemplate": "data://bundle/{name}",
                            "_meta": {"x": None},
                        }
                    ],
                    "nextCursor": "opaque next/+==",
                    "_meta": {"page": 2},
                }
            ),
        ),
        (
            "prompts",
            ListPromptsResult.model_validate(
                {
                    "prompts": [{"name": "describe", "_meta": {"x": None}}],
                    "nextCursor": "opaque next/+==",
                    "_meta": {"page": 2},
                }
            ),
        ),
    ],
)
async def test_app_listings_preserve_pagination_and_metadata(
    saved_app: SavedApp,
    monkeypatch: pytest.MonkeyPatch,
    endpoint: str,
    result: ListResourcesResult | ListResourceTemplatesResult | ListPromptsResult,
) -> None:
    case = saved_app
    listing = AsyncMock(return_value=result)
    monkeypatch.setattr(Client, APP_READ_METHODS[endpoint], listing)
    async with (
        connected(case.host.mcp, case.upstream),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=case.host),
            base_url="https://console.example",
        ) as client,
    ):
        response = await client.get(
            f"{case.url}/mcp/{endpoint}", params={"cursor": "opaque previous/+=="}
        )
    assert response.status_code == 200, response.text
    assert response.json() == result.model_dump(
        mode="json", by_alias=True, exclude_unset=True
    )
    listing.assert_awaited_once_with(cursor="opaque previous/+==")


async def test_app_reads_static_and_templated_resources_without_executing_tools(
    saved_app: SavedApp,
) -> None:
    case = saved_app
    bundle = ResourceResult(
        [
            ResourceContent(
                "text ✓", mime_type="text/plain", meta={"encoding": "utf8"}
            ),
            ResourceContent(b"\x00\xff", mime_type="application/octet-stream"),
        ],
        meta={"vendor": {"complete": True}},
    )

    @case.upstream.resource("data://bundle", meta={"category": "test"})
    def data() -> ResourceResult:
        return bundle

    @case.upstream.resource("data://bundle/{name}")
    def named_data(name: str) -> str:
        return name

    @case.upstream.prompt()
    def describe() -> str:
        pytest.fail("Discovery must not render prompts")

    async with (
        connected(case.host.mcp, case.upstream) as requests,
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=case.host),
            base_url="https://console.example",
        ) as client,
    ):
        resources = await client.get(f"{case.url}/mcp/resources")
        assert resources.status_code == 200, resources.text
        assert any(
            resource["uri"] == "data://bundle"
            and resource["_meta"]["category"] == "test"
            for resource in resources.json()["resources"]
        ), resources.text
        templates = await client.get(f"{case.url}/mcp/resources/templates")
        assert templates.status_code == 200, templates.text
        assert templates.json()["resourceTemplates"][0]["uriTemplate"] == (
            "data://bundle/{name}"
        )
        prompts = await client.get(f"{case.url}/mcp/prompts")
        assert prompts.status_code == 200, prompts.text
        assert prompts.json()["prompts"][0]["name"] == "describe"
        assert "resources/read" not in requests.methods

        resource = await client.get(
            f"{case.url}/mcp/resources/read", params={"uri": "data://bundle"}
        )
        assert resource.status_code == 200, resource.text
        assert resource.headers["cache-control"] == "no-store"
        assert ReadResourceResult.model_validate(resource.json()).contents == (
            bundle.to_mcp_result("data://bundle").contents
        )
        assert resource.json()["_meta"]["vendor"] == {"complete": True}
        resource = await client.get(
            f"{case.url}/mcp/resources/read", params={"uri": "data://bundle/hello"}
        )
        assert resource.status_code == 200, resource.text
        assert resource.json()["contents"][0]["text"] == "hello"
        assert requests.methods.count("resources/read") == 2
        assert "tools/call" not in requests.methods
        assert "prompts/get" not in requests.methods


async def test_app_resource_read_preserves_complete_response(
    saved_app: SavedApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = saved_app
    uri = "file://provider//original%20path"
    result = ReadResourceResult.model_validate(
        {
            "contents": [
                {"uri": uri, "text": "text ✓", "_meta": {"x": None}},
                {"uri": uri, "blob": "AP8=", "mimeType": "application/octet-stream"},
            ],
            "_meta": {"vendor": {"optional": None}},
        }
    )
    read = AsyncMock(return_value=result)
    monkeypatch.setattr(Client, "read_resource_mcp", read)
    async with (
        connected(case.host.mcp, case.upstream),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=case.host),
            base_url="https://console.example",
        ) as client,
    ):
        response = await client.get(
            f"{case.url}/mcp/resources/read", params={"uri": uri}
        )
    assert response.status_code == 200, response.text
    assert response.json() == result.model_dump(
        mode="json", by_alias=True, exclude_unset=True
    )
    read.assert_awaited_once_with(uri)


@pytest.mark.parametrize("uri", [None, ""])
async def test_app_resource_read_requires_a_uri(
    saved_app: SavedApp, uri: str | None
) -> None:
    case = saved_app
    async with (
        connected(case.host.mcp, case.upstream) as requests,
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=case.host),
            base_url="https://console.example",
        ) as client,
    ):
        response = await client.get(
            f"{case.url}/mcp/resources/read",
            params={"uri": uri} if uri is not None else None,
        )
        assert response.status_code == 422
        assert requests.methods == []
