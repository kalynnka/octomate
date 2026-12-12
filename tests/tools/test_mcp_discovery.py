from __future__ import annotations

import asyncio
from typing import Literal

import httpx2
import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.providers import Provider
from fastmcp.tools import Tool
from mcp.shared.exceptions import MCPError
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.managers.mcp import McpUnavailable
from octomate.mcp.gateway import CLIENT_HEADER, CONVERSATION_HEADER
from tests.support.agents import FakeAgent
from tests.support.users import a_user
from tests.tools.test_mcp_manager import connected, install_request
from tests.tools.test_mcp_serving import (
    DRIVEN_BEARER,
    a_driven_deployment,
    a_driven_turn,
    over,
    served,
)


class BlockedTools(Provider):
    def __init__(self) -> None:
        super().__init__()
        self.started: asyncio.Event = asyncio.Event()
        self.release: asyncio.Event = asyncio.Event()
        self.failure: bool = False

    async def get_tasks(self) -> list[Tool]:
        return []

    async def _list_tools(self) -> list[Tool]:
        self.started.set()
        await self.release.wait()
        if self.failure:
            raise ToolError("discovery failed")

        def answer() -> str:
            return "ready"

        return [Tool.from_function(answer)]


@pytest.fixture(autouse=True)
async def db(in_memory_engine: AsyncEngine) -> None:
    return


@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize("listing", ["tools", "resources"])
async def test_missing_catalog_discovery_failure_reaches_downstream(
    mode: Literal["auto", "legacy"], listing: Literal["tools", "resources"]
) -> None:
    host = await a_driven_deployment()
    async with served(host) as (_, app):
        scope = await a_driven_turn(host)
        user = await scope.owner()
        instance = await host.mcp.install(user.id, install_request())
        async with (
            connected(host.mcp, FastMCP("empty")) as requests,
            over(
                host,
                app,
                {**DRIVEN_BEARER, CONVERSATION_HEADER: str(scope.conversation_id)},
                mode=mode,
            ) as client,
        ):
            upstream = requests.upstream
            requests.upstream = httpx2.MockTransport(
                lambda request: httpx2.Response(503, request=request)
            )
            list_catalog = (
                client.list_tools if listing == "tools" else client.list_resources
            )
            with pytest.raises(MCPError):
                await list_catalog()
            failed = await host.mcp.catalog_status(user, instance.id)
            profile = next(item for item in failed.profiles if item.mode == mode)
            assert not profile.available
            assert profile.revision is None
            assert profile.last_refresh is not None
            assert profile.last_refresh.status == "failure"

            requests.upstream = upstream
            await list_catalog()
            recovered = await host.mcp.catalog_status(user, instance.id)
            profile = next(item for item in recovered.profiles if item.mode == mode)
            assert profile.available
            assert profile.last_refresh is not None
            assert profile.last_refresh.status == "success"


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_overlapping_listings_and_lookups_reuse_discovery_until_expiry(
    mode: Literal["auto", "legacy"],
) -> None:
    host = Octomate()
    user = await a_user()
    instance = await host.mcp.install(user.id, install_request())
    blocked = BlockedTools()
    blocked.release.set()
    upstream = FastMCP("blocked", providers=[blocked])
    async with connected(host.mcp, upstream) as requests, asyncio.timeout(10):
        provider = await host.mcp.provide(user, instance, mode=mode)
        assert [tool.name for tool in await provider.list_tools()] == ["answer"]
        assert await provider.get_tool("answer") is not None
        assert [tool.name for tool in await provider.list_tools()] == ["answer"]
        assert requests.methods.count("tools/list") == 1
        assert (
            requests.methods.count(
                "server/discover" if mode == "auto" else "initialize"
            )
            == 1
        )
        assert requests.closed == 1

        blocked.started.clear()
        blocked.release.clear()
        assert provider._tools_cache is not None
        provider._tools_cache.timestamp -= 301
        async with asyncio.TaskGroup() as group:
            listings = [group.create_task(provider.list_tools()) for _ in range(4)]
            lookups = [group.create_task(provider.get_tool("answer")) for _ in range(4)]
            await blocked.started.wait()
            blocked.release.set()
        assert all(
            [tool.name for tool in task.result()] == ["answer"] for task in listings
        )
        assert all(task.result() is not None for task in lookups)
        assert requests.methods.count("tools/list") == 2
        assert requests.closed == 2


@pytest.mark.parametrize("dimension", ["owner", "installation", "mode", "apps"])
async def test_discovery_isolated_by_provider(
    dimension: Literal["owner", "installation", "mode", "apps"],
) -> None:
    host = Octomate()
    user = await a_user("alice")
    instance = await host.mcp.install(user.id, install_request())
    other = await a_user("bob") if dimension == "owner" else user
    other_instance = instance
    if dimension in {"owner", "installation"}:
        other_instance = await host.mcp.install(
            other.id, install_request().model_copy(update={"namespace": "other"})
        )
    blocked = BlockedTools()
    upstream = FastMCP("blocked", providers=[blocked])
    async with connected(host.mcp, upstream) as requests, asyncio.timeout(5):
        first = await host.mcp.provide(user, instance, mode="auto")
        second = await host.mcp.provide(
            other,
            other_instance,
            mode="legacy" if dimension == "mode" else "auto",
            supports_mcp_apps=dimension == "apps",
        )
        async with asyncio.TaskGroup() as group:
            tasks = [
                group.create_task(provider.list_tools()) for provider in (first, second)
            ]
            await blocked.started.wait()
            blocked.release.set()
        assert all(
            [tool.name for tool in task.result()] == ["answer"] for task in tasks
        )
        assert requests.methods.count("tools/list") == 2
        assert requests.closed == 2


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_failed_discovery_is_shared_and_next_listing_retries(
    mode: Literal["auto", "legacy"],
) -> None:
    host = Octomate()
    user = await a_user()
    instance = await host.mcp.install(user.id, install_request())
    blocked = BlockedTools()
    blocked.failure = True
    upstream = FastMCP("blocked", providers=[blocked])
    upstream.provider_error_strategy = "raise"
    async with connected(host.mcp, upstream) as requests, asyncio.timeout(5):
        provider = await host.mcp.provide(user, instance, mode=mode)

        async def fail() -> MCPError:
            with pytest.raises(MCPError) as error:
                await provider.list_tools()
            return error.value

        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(fail()) for _ in range(8)]
            await blocked.started.wait()
            blocked.release.set()
        assert all(str(task.result()) == str(tasks[0].result()) for task in tasks)
        assert requests.methods.count("tools/list") == 1
        assert requests.closed == 1
        blocked.failure = False
        assert [tool.name for tool in await provider.list_tools()] == ["answer"]
        assert requests.methods.count("tools/list") == 2
        assert requests.closed == 2


@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize("cancelled", ["first", "second", "both"])
async def test_cancelled_waiters_preserve_other_callers_and_release_unused_client(
    mode: Literal["auto", "legacy"], cancelled: Literal["first", "second", "both"]
) -> None:
    host = Octomate()
    user = await a_user()
    instance = await host.mcp.install(user.id, install_request())
    blocked = BlockedTools()
    upstream = FastMCP("blocked", providers=[blocked])
    async with connected(host.mcp, upstream) as requests, asyncio.timeout(5):
        provider = await host.mcp.provide(user, instance, mode=mode)
        joined = asyncio.Event()

        async def join() -> list[str]:
            joined.set()
            return [tool.name for tool in await provider.list_tools()]

        async with asyncio.TaskGroup() as group:
            first = group.create_task(join())
            await blocked.started.wait()
            joined.clear()
            second = group.create_task(join())
            await joined.wait()
            targets = {"first": [first], "second": [second], "both": [first, second]}[
                cancelled
            ]
            for task in targets:
                task.cancel()
            results = await asyncio.gather(*targets, return_exceptions=True)
            assert all(isinstance(result, asyncio.CancelledError) for result in results)
            if cancelled == "both":
                assert requests.closed == 1
            else:
                remaining = second if cancelled == "first" else first
                assert not remaining.done()
                assert requests.closed == 0
            blocked.release.set()
        if cancelled != "both":
            assert (second if cancelled == "first" else first).result() == ["answer"]
        assert requests.methods.count("tools/list") == 1
        assert requests.closed == 1
        assert [tool.name for tool in await provider.list_tools()] == ["answer"]
        expected = 2 if cancelled == "both" else 1
        assert requests.methods.count("tools/list") == expected
        assert requests.closed == expected


async def test_pending_discovery_does_not_bypass_authorization() -> None:
    host = Octomate()
    alice, bob = await a_user("alice"), await a_user("bob")
    instance = await host.mcp.install(alice.id, install_request())
    blocked = BlockedTools()
    upstream = FastMCP("blocked", providers=[blocked])
    async with connected(host.mcp, upstream) as requests, asyncio.timeout(5):
        provider = await host.mcp.provide(alice, instance, mode="auto")
        async with asyncio.TaskGroup() as group:
            pending = group.create_task(provider.list_tools())
            await blocked.started.wait()
            with pytest.raises(McpUnavailable):
                await host.mcp.provide(bob, instance, mode="auto")
            await host.mcp.disable(alice.id, instance.id)
            with pytest.raises(McpUnavailable):
                await host.mcp.provide(alice, instance, mode="auto")
            blocked.release.set()
        assert [tool.name for tool in pending.result()] == ["answer"]
        assert requests.methods.count("tools/list") == 1
        await host.mcp.enable(alice.id, instance.id)
        replacement = await host.mcp.provide(alice, instance, mode="auto")
        assert [tool.name for tool in await replacement.list_tools()] == ["answer"]
        assert requests.methods.count("tools/list") == 2


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
async def test_native_and_driven_http_clients_fill_and_reuse_catalog_on_request(
    mode: Literal["legacy", "2026-07-28"],
) -> None:
    host = await a_driven_deployment()
    host.connect(FakeAgent(id="codex"))
    scope = await a_driven_turn(host)
    await host.mcp.install(scope.owner_id, install_request())
    upstream = FastMCP("upstream")

    @upstream.tool
    def answer() -> str:
        return "ready"

    async with (
        connected(host.mcp, upstream) as requests,
        served(host) as (_, app),
        asyncio.timeout(5),
    ):
        assert not requests.methods
        assert not host.mcp.providers
        for headers in (
            {**DRIVEN_BEARER, CLIENT_HEADER: "codex"},
            {**DRIVEN_BEARER, CONVERSATION_HEADER: str(scope.conversation_id)},
        ):
            async with over(host, app, headers, mode=mode) as client:
                assert "personal_research_answer" in {
                    tool.name for tool in await client.list_tools()
                }
                assert requests.methods.count("tools/list") == 1
                result = await client.call_tool("personal_research_answer", {})
                assert result.data == "ready"
        assert requests.methods.count("tools/list") == 1
        assert requests.methods.count("tools/call") == 2
