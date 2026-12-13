"""Standard MCP app calls enforce visibility and retain SDK lifecycle behavior."""

import asyncio
from typing import Literal

import pytest
from fastmcp import Context
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.providers.addressing import hash_tool, hashed_backend_name
from fastmcp.tools import ToolResult
from mcp.shared.exceptions import MCPError
from mcp.types import (
    CallToolRequest,
    CallToolRequestParams,
    CallToolResult,
    TextContent,
)
from pydantic import JsonValue

from octomate.database import async_session
from octomate.schemas.artifacts import McpAppArtifact
from tests.tools.test_artifact_mcp import app_connection
from tests.tools.test_artifact_views import SavedApp
from tests.tools.test_artifact_views import saved_app as saved_app
from tests.tools.test_mcp_app_ledger import app_artifact as app_artifact
from tests.tools.test_mcp_app_ledger import app_entry as app_entry


@pytest.mark.parametrize(
    ("visibility", "allowed"),
    [
        (None, True),
        (["app"], True),
        (["model", "app"], True),
        (["model"], False),
        ([], False),
    ],
)
async def test_tool_visibility_is_checked_for_each_app_call(
    saved_app: SavedApp, visibility: list[str] | None, allowed: bool
) -> None:
    case = saved_app
    calls: list[str] = []

    @case.upstream.tool(
        meta={"ui": {"visibility": visibility} if visibility is not None else {}}
    )
    def submit(value: str) -> str:
        calls.append(value)
        return value

    async with app_connection(case) as (client, requests):
        result = await client.call_tool_mcp("submit", {"value": "new input"})
        assert result.is_error is not allowed
        assert calls == (["new input"] if allowed else [])
        assert requests.methods.count("tools/call") == int(allowed)
    async with async_session() as session:
        artifact = await session.get(McpAppArtifact, case.artifact.id)
    assert artifact is not None
    assert artifact.invocation == case.artifact.invocation


@pytest.mark.parametrize("mode", ["legacy", "auto"])
@pytest.mark.parametrize("is_error", [False, True])
async def test_tool_result_and_metadata_roundtrip_without_forwarding_caller_credentials(
    saved_app: SavedApp, mode: Literal["legacy", "auto"], is_error: bool
) -> None:
    case = saved_app
    received: list[dict[str, JsonValue]] = []
    expected = ToolResult(
        content=[TextContent(type="text", text="provider result")],
        structured_content={"value": None, "ready": True},
        meta={"ui": {"state": "retained"}},
        is_error=is_error,
    )

    @case.upstream.tool()
    def submit(value: str, ctx: Context) -> ToolResult:
        headers = get_http_headers(include_all=True)
        assert "authorization" not in headers
        assert "x-octomate-artifact" not in headers
        assert ctx.request_context is not None
        assert ctx.request_context.meta is not None
        received.append(
            {"value": value, "trace": ctx.request_context.meta["vendor/trace"]}
        )
        return expected

    async with app_connection(case, mode=mode) as (client, _):
        result = await client.call_tool_mcp(
            "submit", {"value": "new"}, meta={"vendor/trace": "opaque"}
        )
        assert result.is_error is is_error
        assert result.content == expected.content
        assert result.structured_content == expected.structured_content
        assert result.meta is not None
        assert result.meta["ui"] == {"state": "retained"}
        assert received == [{"value": "new", "trace": "opaque"}]


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_backend_identity_resolves_within_the_artifact_installation(
    saved_app: SavedApp, mode: Literal["legacy", "auto"]
) -> None:
    case = saved_app

    @case.upstream.tool(
        name="renamed_submit",
        meta={
            "ui": {"visibility": ["app"]},
            "fastmcp": {"tool_hash": hash_tool("forms", "submit")},
        },
    )
    def submit() -> str:
        return "submitted"

    async with app_connection(case, mode=mode) as (client, _):
        result = await client.call_tool_mcp(hashed_backend_name("forms", "submit"), {})
        assert not result.is_error
        assert result.content == [TextContent(type="text", text="submitted")]
        for name in (
            "gateway_inspect",
            "mcp_list_servers",
            "personal_other_submit",
            hashed_backend_name("other", "submit"),
        ):
            result = await client.call_tool_mcp(name, {})
            assert result.is_error


@pytest.mark.parametrize("version", [None, "1", "2"])
async def test_metadata_cannot_select_an_unlisted_model_only_version(
    saved_app: SavedApp, version: str | None
) -> None:
    case = saved_app

    @case.upstream.tool(
        name="submit", version="1", meta={"ui": {"visibility": ["model"]}}
    )
    def old() -> str:
        pytest.fail("Unlisted model-only versions must not run")

    @case.upstream.tool(
        name="submit", version="2", meta={"ui": {"visibility": ["app"]}}
    )
    def current() -> str:
        return "updated"

    async with app_connection(case) as (client, requests):
        result = await client.call_tool_mcp(
            "submit", {}, meta={"fastmcp": {"version": version}}
        )
        assert result.is_error is (version == "1")
        assert requests.methods.count("tools/call") == int(version != "1")


@pytest.mark.parametrize("mode", ["legacy", "auto"])
@pytest.mark.parametrize("oauth", [False, True])
async def test_stateless_cancellation_keeps_connection_usable(
    saved_app: SavedApp, mode: Literal["legacy", "auto"], oauth: bool
) -> None:
    case = saved_app
    started, cancelled = asyncio.Event(), asyncio.Event()
    release, finished = asyncio.Event(), asyncio.Event()

    @case.upstream.tool()
    async def wait() -> str:
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        finally:
            finished.set()
        return "completed"

    @case.upstream.tool()
    def ready() -> str:
        return "ready"

    async with (
        asyncio.timeout(10),
        app_connection(case, mode=mode, oauth=oauth) as (client, _),
        asyncio.TaskGroup() as group,
    ):
        assert client.transport.get_session_id() is None
        try:
            pending = group.create_task(client.call_tool_mcp("wait", {}))
            await started.wait()
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            if mode == "auto":
                await cancelled.wait()
            result = await client.call_tool_mcp("ready", {})
            assert not result.is_error
            if mode == "legacy":
                # A separate cancellation POST cannot address a stateless request.
                assert not finished.is_set()
                release.set()
                await finished.wait()
                assert not cancelled.is_set()
        finally:
            release.set()


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_repeated_artifact_calls_reuse_catalog_and_recheck_access(
    saved_app: SavedApp, mode: Literal["legacy", "auto"]
) -> None:
    case = saved_app

    @case.upstream.tool()
    def submit(value: str) -> str:
        return value

    async with app_connection(case, mode=mode) as (client, requests):
        for value in ("first", "second"):
            result = await client.session.send_request(
                CallToolRequest(
                    params=CallToolRequestParams(
                        name="submit", arguments={"value": value}
                    )
                ),
                CallToolResult,
            )
            assert not result.is_error
            assert result.content == [TextContent(type="text", text=value)]
        assert requests.methods.count("tools/list") == 1
        assert requests.methods.count("tools/call") == 2
        before = list(requests.methods)
        await case.host.mcp.disable(case.user.id, case.source.installation_id)
        with pytest.raises(MCPError, match="Artifact installation unavailable"):
            await client.session.send_request(
                CallToolRequest(
                    params=CallToolRequestParams(
                        name="submit", arguments={"value": "denied"}
                    )
                ),
                CallToolResult,
            )
        assert requests.methods == before
