from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Literal
from unittest.mock import Mock

import httpx2
import pytest
from arcanus.materia.sqlalchemy import AsyncSession
from fastmcp import FastMCP
from fastmcp.tools import Tool
from mcp.shared.exceptions import MCPError
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.database import async_session
from octomate.managers.mcp import McpCatalogChanged, McpManager, McpUnavailable
from octomate.schemas.mcp import Mcp, McpCatalog, McpCatalogRefreshFailure
from tests.support.users import a_user
from tests.tools.test_mcp_discovery import BlockedTools
from tests.tools.test_mcp_manager import connected, install_request


@pytest.fixture(autouse=True)
async def db(in_memory_engine: AsyncEngine) -> None:
    return


@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize("apps", [True, False])
async def test_fresh_manager_reads_290_tools_and_resources_without_a_connection(
    mode: Literal["auto", "legacy"],
    apps: bool,
) -> None:
    host = Octomate()
    user = await a_user()
    instance = await host.mcp.install(user.id, install_request())
    upstream = FastMCP("large", instructions="Use the selected workspace.")

    def answer(query: str) -> str:
        return query

    for index in range(290):
        upstream.add_tool(Tool.from_function(answer, name=f"search_{index}"))

    @upstream.resource("ui://research/app.html", mime_type="text/html;profile=mcp-app")
    def app() -> str:
        return "<html></html>"

    @upstream.resource("data://research/private")
    def unsupported() -> str:
        return "Not proxied"

    async with connected(host.mcp, upstream) as requests:
        first = await host.mcp.catalog(
            user, mcp_id=instance.id, mode=mode, supports_mcp_apps=apps
        )
        assert len(first.tools) == 290
        assert [resource.uri for resource in first.resources] == [
            "ui://research/app.html"
        ]
        assert requests.methods.count("tools/list") == 1
        assert requests.methods.count("resources/list") == 1

    async with async_session() as session:
        stored = await session.one(McpCatalog, mcp_id=instance.id)
        assert stored.snapshot is not None
        stored.snapshot = stored.snapshot.model_copy(
            update={"refreshed_at": datetime.now(UTC) - timedelta(days=365)}
        )
        await session.commit()
    factory = Mock(side_effect=AssertionError("Prepared catalog opened a connection"))
    restarted = McpManager(host.users, host.mcp.cipher, httpx_client_factory=factory)
    loaded = await restarted.catalog(
        user, mcp_id=instance.id, mode=mode, supports_mcp_apps=apps
    )
    assert loaded.revision == first.revision
    assert loaded.tools == first.tools
    assert loaded.resources == first.resources
    assert loaded.instructions == first.instructions
    factory.assert_not_called()


@pytest.mark.parametrize("prepared", [False, True])
async def test_failed_refresh_is_visible_and_preserves_a_valid_snapshot(
    prepared: bool,
) -> None:
    host = Octomate()
    user = await a_user()
    instance = await host.mcp.install(user.id, install_request())
    upstream = FastMCP("empty")
    async with connected(host.mcp, upstream) as requests:
        first = await host.mcp.catalog(user, mcp_id=instance.id) if prepared else None
        transport = requests.upstream

        async def reject(request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(503, text="secret upstream detail", request=request)

        requests.upstream = httpx2.MockTransport(reject)
        with pytest.raises(MCPError):
            await host.mcp.catalog(user, mcp_id=instance.id, refresh=prepared)
        async with async_session() as session:
            state = await session.one(McpCatalog, mcp_id=instance.id)
            assert state.snapshot == first
            assert isinstance(state.last_refresh, McpCatalogRefreshFailure)
            assert "secret upstream detail" not in state.last_refresh.error
        requests.upstream = transport
        recovered = await host.mcp.catalog(user, mcp_id=instance.id)
        assert recovered.tools == []
        assert recovered.resources == []
        if first is not None:
            assert recovered.revision == first.revision
        assert requests.methods.count("tools/list") == 1


@pytest.mark.parametrize("change", ["disable", "uninstall", "context"])
async def test_discovery_cannot_publish_after_installation_changes(
    change: Literal["disable", "uninstall", "context"],
) -> None:
    host = Octomate()
    user = await a_user()
    instance = await host.mcp.install(user.id, install_request())
    blocked = BlockedTools()
    upstream = FastMCP("blocked", providers=[blocked])
    async with connected(host.mcp, upstream), asyncio.timeout(5):
        pending = asyncio.create_task(host.mcp.catalog(user, mcp_id=instance.id))
        await blocked.started.wait()
        if change == "context":
            async with async_session() as session:
                stored = await session.get(Mcp, instance.id)
                assert stored is not None
                stored.instructions = "New installation context"
                await session.commit()
        elif change == "disable":
            await host.mcp.disable(user.id, instance.id)
        else:
            await host.mcp.uninstall(user.id, instance.id)
        blocked.release.set()
        with pytest.raises(
            McpCatalogChanged if change == "context" else McpUnavailable
        ):
            await pending
    async with async_session() as session:
        state = await session.one_or_none(McpCatalog, mcp_id=instance.id)
        assert state is None or state.snapshot is None


@pytest.mark.parametrize("failure", [False, True])
async def test_late_discovery_uses_another_managers_newer_snapshot(
    failure: bool,
) -> None:
    host = Octomate()
    user = await a_user()
    instance = await host.mcp.install(user.id, install_request())
    blocked = BlockedTools()
    blocked.failure = failure
    slow = FastMCP("slow", providers=[blocked])
    slow.provider_error_strategy = "raise"
    fast = FastMCP("fast", instructions="Newer snapshot")
    other = McpManager(host.users, host.mcp.cipher)
    async with connected(host.mcp, slow), connected(other, fast), asyncio.timeout(5):
        pending = asyncio.create_task(host.mcp.catalog(user, mcp_id=instance.id))
        await blocked.started.wait()
        winner = await other.catalog(user, mcp_id=instance.id, refresh=True)
        blocked.release.set()
        assert await pending == winner
        assert await host.mcp.catalog(user, mcp_id=instance.id) == winner
    async with async_session() as session:
        state = await session.one(McpCatalog, mcp_id=instance.id)
        assert state.snapshot == winner
        assert state.last_refresh is not None
        assert state.last_refresh.status == "success"


async def test_cached_catalog_rechecks_owner_and_installation_state() -> None:
    host = Octomate()
    owner, other = await a_user(), await a_user("other")
    instance = await host.mcp.install(owner.id, install_request())
    async with connected(host.mcp, FastMCP("empty")):
        await host.mcp.catalog(owner, mcp_id=instance.id)
    with pytest.raises(McpUnavailable):
        await host.mcp.catalog(other, mcp_id=instance.id)
    await host.mcp.disable(owner.id, instance.id)
    with pytest.raises(McpUnavailable):
        await host.mcp.catalog(owner, mcp_id=instance.id)
    await host.mcp.uninstall(owner.id, instance.id)
    with pytest.raises(McpUnavailable):
        await host.mcp.catalog(owner, mcp_id=instance.id)


@pytest.mark.parametrize("prepared", [False, True])
async def test_simultaneous_insert_or_publication_keeps_one_catalog(
    prepared: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = Octomate()
    user = await a_user()
    instance = await host.mcp.install(user.id, install_request())
    other = McpManager(host.users, host.mcp.cipher)
    async with connected(host.mcp, FastMCP("empty")), asyncio.timeout(5):
        other.httpx_client_factory = host.mcp.httpx_client_factory
        if prepared:
            await host.mcp.catalog(user, mcp_id=instance.id)
        commit = AsyncSession.commit
        waiting = 0
        ready = asyncio.Event()

        async def overlap(session: AsyncSession) -> None:
            nonlocal waiting
            waiting += 1
            if waiting == 2:
                ready.set()
            if waiting <= 2:
                await ready.wait()
            await commit(session)

        monkeypatch.setattr(AsyncSession, "commit", overlap)
        async with asyncio.TaskGroup() as group:
            tasks = [
                group.create_task(
                    manager.catalog(user, mcp_id=instance.id, refresh=prepared)
                )
                for manager in (host.mcp, other)
            ]
        assert tasks[0].result() == tasks[1].result()
        async with async_session() as session:
            state = await session.one(McpCatalog, mcp_id=instance.id)
            assert state.snapshot == tasks[0].result()


async def test_resource_listing_failure_does_not_publish_partial_tools() -> None:
    host = Octomate()
    user = await a_user()
    instance = await host.mcp.install(user.id, install_request())
    upstream = FastMCP("resources")
    async with connected(host.mcp, upstream) as requests:
        first = await host.mcp.catalog(user, mcp_id=instance.id)

        @upstream.tool
        def new_tool() -> str:
            return "new"

        transport = requests.upstream

        async def fail_resources(request: httpx2.Request) -> httpx2.Response:
            if b'"resources/list"' in await request.aread():
                return httpx2.Response(503, request=request)
            return await transport.handle_async_request(request)

        requests.upstream = httpx2.MockTransport(fail_resources)
        with pytest.raises(MCPError):
            await host.mcp.catalog(user, mcp_id=instance.id, refresh=True)
        assert await host.mcp.catalog(user, mcp_id=instance.id) == first
        assert requests.methods.count("tools/list") == 2
