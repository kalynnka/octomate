"""Opt-in loopback baseline: pytest tests/tools/benchmark_mcp_proxy.py -q -s.

Uses 290 synthetic remote tools and disposable test databases. Measures HTTP
and proxy work, excluding caller authentication, TLS and live-provider latency.
Latency is reported rather than asserted; this file is not collected by default.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from importlib.metadata import version
from math import ceil
from statistics import median
from time import perf_counter
from typing import Literal
from unittest.mock import AsyncMock

import pytest
from arcanus import Relation
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.tools import Tool
from httpcore2._backends.anyio import AnyIOBackend
from mcp.types import TextContent
from mcp.types import Tool as McpTool
from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncEngine
from sse_starlette.sse import AppStatus

from octomate import Octomate
from octomate.managers.mcp import McpManager
from octomate.mcp.proxy import SEARCH_MCP_TOOLS
from octomate.mcp.transport import PublicMcpNetwork
from octomate.schemas.user import User, UserProfile
from tests.channels.slack.test_mcp import into
from tests.support.managers import fixed_session
from tests.support.mcp import tentacles_mcp
from tests.support.users import a_user
from tests.tools.test_mcp import a_turn
from tests.tools.test_mcp_manager import Requests, install_request
from tests.tools.test_mcp_pool import served

TOOL_LIST = TypeAdapter(list[McpTool])
OPERATIONS = (
    "list",
    "get",
    "search",
    "count",
    "export",
    "history",
    "status",
    "links",
    "members",
    "activity",
)
DOMAINS = (
    "issues",
    "projects",
    "teams",
    "users",
    "comments",
    "labels",
    "cycles",
    "milestones",
    "documents",
    "repositories",
    "branches",
    "commits",
    "pull_requests",
    "reviews",
    "releases",
    "tags",
    "workflows",
    "artifacts",
    "channels",
    "messages",
    "threads",
    "files",
    "canvases",
    "bookmarks",
    "events",
    "calendars",
    "contacts",
    "tasks",
    "dashboards",
)


@dataclass
class Baseline:
    host: Octomate
    user: User
    upstream: FastMCP
    upstream_url: str
    frontend_url: str
    requests: Requests
    connect: AsyncMock
    cache_ttl: int | None


@pytest.fixture(params=[None, 60], ids=["zero_ttl", "positive_ttl"])
async def baseline(
    in_memory_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> AsyncGenerator[Baseline]:
    monkeypatch.setattr(AppStatus, "should_exit", False)
    monkeypatch.setattr(AppStatus, "enable_automatic_graceful_drain", False)
    connect = AsyncMock(wraps=AnyIOBackend().connect_tcp)
    monkeypatch.setattr(PublicMcpNetwork, "connect_tcp", connect)
    host = Octomate()
    user = await a_user()
    scope = a_turn(UserProfile(user_id=user.id, user=Relation(user)))
    cache_ttl: int | None = request.param
    upstream = FastMCP("synthetic-catalog", cache_ttl=cache_ttl)

    async def lookup(
        query: str = "", limit: int = 20, include_archived: bool = False
    ) -> dict[str, str | int | bool]:
        return {"query": query, "limit": limit, "include_archived": include_archived}

    for domain in DOMAINS:
        for operation in OPERATIONS:
            upstream.add_tool(
                Tool.from_function(
                    lookup,
                    name=f"{operation}_{domain}",
                    description=f"{operation.title()} {domain.replace('_', ' ')} in the current account. "
                    "Filter by query, limit the number of results, and optionally include archived records.",
                )
            )
    assert len(await upstream.list_tools()) == 290
    requests = Requests(host.mcp.http_transport)
    host.mcp.httpx_client_factory = into(requests)
    async with (
        host.mcp.http_transport,
        served(upstream, stateless=True) as upstream_url,
    ):
        await host.mcp.install(
            user.id, install_request().model_copy(update={"url": upstream_url})
        )
        frontend = tentacles_mcp(fixed_session(scope), manager=host.mcp)
        async with served(frontend, stateless=True) as frontend_url:
            yield Baseline(
                host,
                user,
                upstream,
                upstream_url,
                frontend_url,
                requests,
                connect,
                cache_ttl,
            )


async def operation_bytes(
    client: Client[StreamableHttpTransport],
    operation: Literal["list", "search", "bm25", "combined", "call"],
    tool_name: str,
) -> int:
    if operation == "list":
        tools = await client.list_tools()
        assert tools
        return len(TOOL_LIST.dump_json(tools, by_alias=True, exclude_none=True))
    if operation in {"search", "bm25", "combined"}:
        arguments: dict[str, str] = {}
        if operation in {"search", "combined"}:
            arguments["pattern"] = r"^personal_research_.*_issues\b"
        if operation in {"bm25", "combined"}:
            arguments["query"] = "search issues"
        result = await client.call_tool_mcp(SEARCH_MCP_TOOLS, arguments)
        assert isinstance(result.content[0], TextContent)
        matches = TOOL_LIST.validate_json(result.content[0].text)
        assert len(matches) == 5
        assert any(tool.name == tool_name for tool in matches)
    else:
        result = await client.call_tool_mcp(tool_name, {"query": "baseline"})
        assert result.structured_content == {
            "query": "baseline",
            "limit": 20,
            "include_archived": False,
        }
    return len(result.model_dump_json(by_alias=True, exclude_none=True).encode())


@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize(
    ("route", "operation"),
    [
        ("direct", "list"),
        ("direct", "call"),
        ("proxy", "list"),
        ("proxy", "search"),
        ("proxy", "bm25"),
        ("proxy", "combined"),
        ("proxy", "call"),
    ],
)
async def test_sequential_baseline(
    baseline: Baseline,
    mode: Literal["auto", "legacy"],
    route: Literal["direct", "proxy"],
    operation: Literal["list", "search", "bm25", "combined", "call"],
) -> None:
    tool_name = (
        "search_issues" if route == "direct" else "personal_research_search_issues"
    )
    url = baseline.upstream_url if route == "direct" else baseline.frontend_url
    transport = (
        StreamableHttpTransport(url, httpx_client_factory=into(baseline.requests))
        if route == "direct"
        else StreamableHttpTransport(url)
    )
    opened = perf_counter()
    async with Client(transport, mode=mode, cache=False) as client:
        for phase, repetitions in (("cold", 1), ("warm", 10)):
            durations: list[float] = []
            methods_start = 0 if phase == "cold" else len(baseline.requests.methods)
            connections_start = 0 if phase == "cold" else baseline.connect.await_count
            sizes: list[int] = []
            for _ in range(repetitions):
                start = opened if phase == "cold" else perf_counter()
                sizes.append(await operation_bytes(client, operation, tool_name))
                durations.append((perf_counter() - start) * 1000)
            print(
                json.dumps(
                    {
                        "scenario": "sequential",
                        "discovery_ttl_seconds": baseline.cache_ttl or 0,
                        "route": route,
                        "mode": mode,
                        "operation": operation,
                        "phase": phase,
                        "samples": repetitions,
                        "latency_ms": [round(value, 3) for value in durations],
                        "p50_ms": round(median(durations), 3),
                        "p95_ms": round(
                            sorted(durations)[ceil(len(durations) * 0.95) - 1], 3
                        ),
                        "response_bytes": sizes,
                        "rpc": dict(Counter(baseline.requests.methods[methods_start:])),
                        "tcp_connections": baseline.connect.await_count
                        - connections_start,
                        "fastmcp": version("fastmcp-slim"),
                        "mcp": version("mcp"),
                    }
                )
            )


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_prepared_catalog_after_restart(
    baseline: Baseline, mode: Literal["auto", "legacy"]
) -> None:
    [instance] = await baseline.host.mcp.list(baseline.user.id)
    await baseline.host.mcp.catalog(baseline.user, mcp_id=instance.id, mode=mode)
    manager = McpManager(
        baseline.host.users,
        baseline.host.mcp.cipher,
        httpx_client_factory=baseline.host.mcp.httpx_client_factory,
    )
    scope = a_turn(UserProfile(user_id=baseline.user.id, user=Relation(baseline.user)))
    frontend = tentacles_mcp(fixed_session(scope), manager=manager)
    methods_start = len(baseline.requests.methods)
    connections_start = baseline.connect.await_count
    async with served(frontend, stateless=True) as url:
        opened = perf_counter()
        async with Client(url, mode=mode, cache=False) as client:
            cold_bytes = await operation_bytes(
                client, "list", "personal_research_search_issues"
            )
            cold_ms = (perf_counter() - opened) * 1000
            durations: list[float] = []
            for _ in range(10):
                start = perf_counter()
                await operation_bytes(client, "list", "personal_research_search_issues")
                durations.append((perf_counter() - start) * 1000)
    assert len(baseline.requests.methods) == methods_start
    assert baseline.connect.await_count == connections_start
    print(
        json.dumps(
            {
                "scenario": "prepared_catalog_after_restart",
                "mode": mode,
                "discovery_ttl_seconds": baseline.cache_ttl or 0,
                "cold_ms": round(cold_ms, 3),
                "warm_p50_ms": round(median(durations), 3),
                "warm_p95_ms": round(sorted(durations)[-1], 3),
                "response_bytes": cold_bytes,
                "upstream_rpc": 0,
                "upstream_tcp_connections": 0,
            }
        )
    )


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_overlapping_discovery_baseline(
    baseline: Baseline, mode: Literal["auto", "legacy"]
) -> None:
    async def list_tools() -> int:
        async with Client(baseline.frontend_url, mode=mode, cache=False) as client:
            return len(await client.list_tools())

    start = perf_counter()
    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(list_tools()) for _ in range(8)]
    counts = [task.result() for task in tasks]
    assert all(count == counts[0] for count in counts)
    assert counts[0] > 0
    print(
        json.dumps(
            {
                "scenario": "overlapping_discovery",
                "discovery_ttl_seconds": baseline.cache_ttl or 0,
                "mode": mode,
                "callers": len(tasks),
                "elapsed_ms": round((perf_counter() - start) * 1000, 3),
                "catalog_tools": counts[0],
                "rpc": dict(Counter(baseline.requests.methods)),
                "tcp_connections": baseline.connect.await_count,
            }
        )
    )


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_slow_upstream_contention_baseline(
    baseline: Baseline, mode: Literal["auto", "legacy"]
) -> None:
    occupied, release = asyncio.Event(), asyncio.Event()
    running = 0
    connections = baseline.host.mcp.http_transport._pool._max_connections

    @baseline.upstream.tool
    async def slow() -> str:
        nonlocal running
        running += 1
        if running == connections:
            occupied.set()
        await release.wait()
        return "slow"

    fast = FastMCP("independent-fast-upstream", cache_ttl=baseline.cache_ttl)

    @fast.tool
    async def ready() -> str:
        return "fast"

    async def release_connections() -> None:
        await asyncio.sleep(0.15)
        release.set()

    async with (
        served(fast, stateless=True) as url,
        Client(baseline.frontend_url, mode=mode, cache=False) as client,
    ):
        await baseline.host.mcp.install(
            baseline.user.id,
            install_request().model_copy(update={"url": url, "namespace": "fast"}),
        )
        await client.list_tools()
        start = perf_counter()
        idle_result = await client.call_tool("personal_fast_ready", {})
        idle_ms = (perf_counter() - start) * 1000
        assert idle_result.data == "fast"
        methods_start = len(baseline.requests.methods)
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            slow_calls = [
                group.create_task(client.call_tool("personal_research_slow", {}))
                for _ in range(connections)
            ]
            await occupied.wait()
            group.create_task(release_connections())
            start = perf_counter()
            result = await client.call_tool("personal_fast_ready", {})
            blocked_ms = (perf_counter() - start) * 1000
        assert result.data == "fast"
        assert all(call.result().data == "slow" for call in slow_calls)
    print(
        json.dumps(
            {
                "scenario": "slow_upstream_contention",
                "discovery_ttl_seconds": baseline.cache_ttl or 0,
                "mode": mode,
                "occupied_connections": connections,
                "release_after_ms": 150,
                "idle_fast_ms": round(idle_ms, 3),
                "contended_fast_ms": round(blocked_ms, 3),
                "rpc": dict(Counter(baseline.requests.methods[methods_start:])),
            }
        )
    )
