from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Literal
from unittest.mock import AsyncMock

import httpx2
import pytest
import uvicorn
from arcanus import Relation
from fastmcp import Client, Context, FastMCP
from fastmcp.server.dependencies import get_http_headers
from httpcore2._backends.anyio import AnyIOBackend
from sqlalchemy.ext.asyncio import AsyncEngine
from sse_starlette.sse import AppStatus

from octomate import Octomate
from octomate.mcp.transport import PublicMcpNetwork
from octomate.schemas.user import UserProfile
from tests.channels.slack.test_mcp import into
from tests.support.managers import fixed_session
from tests.support.mcp import tentacles_mcp
from tests.support.users import a_user
from tests.tools.test_mcp import ENCRYPTION_KEY, a_turn
from tests.tools.test_mcp_manager import Requests, install_request


@pytest.fixture(autouse=True)
async def db(in_memory_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(AppStatus, "should_exit", False)
    monkeypatch.setattr(AppStatus, "enable_automatic_graceful_drain", False)


@asynccontextmanager
async def served(
    server: FastMCP, *, stateless: bool, json_response: bool = False
) -> AsyncGenerator[str]:
    app = server.http_app(stateless_http=stateless, json_response=json_response)
    runner = uvicorn.Server(
        uvicorn.Config(app, ws="none", log_config=None, timeout_graceful_shutdown=2)
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        task = asyncio.create_task(runner.serve(sockets=[sock]))
        try:
            yield f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        finally:
            runner.should_exit = True
            await asyncio.wait_for(task, timeout=5)


@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize("stateless", [False, True])
@pytest.mark.parametrize("ttl", [None, 60])
async def test_http_frontends_use_fastmcp_isolated_sessions(
    mode: Literal["auto", "legacy"], stateless: bool, ttl: int | None
) -> None:
    host = Octomate()
    user = await a_user()
    scope = a_turn(UserProfile(user_id=user.id, user=Relation(user)))
    upstream = FastMCP("upstream", cache_ttl=ttl)
    session_headers: list[str | None] = []

    @upstream.tool
    def answer() -> str:
        session_headers.append(
            get_http_headers(include={"mcp-session-id"}).get("mcp-session-id")
        )
        return "ready"

    async with served(upstream, stateless=stateless) as upstream_url:
        await host.mcp.install(
            user.id, install_request().model_copy(update={"url": upstream_url})
        )
        frontend = tentacles_mcp(fixed_session(scope), manager=host.mcp)
        async with httpx2.AsyncHTTPTransport() as transport:
            requests = Requests(transport)
            host.mcp.httpx_client_factory = into(requests)
            async with served(frontend, stateless=True) as url:
                for _ in range(3):
                    async with Client(url, mode=mode, cache=False) as client:
                        await client.list_tools()
                        result = await client.call_tool("personal_research_answer", {})
                        assert result.data == "ready"
                assert requests.methods.count("tools/call") == 3
                assert requests.methods.count("tools/list") == 1
                assert requests.methods.count("initialize") == 4 * (mode == "legacy")
                # Preparation and proxied calls negotiate separate capability profiles.
                assert requests.methods.count("server/discover") == (
                    (2 if ttl else 4) if mode == "auto" else 0
                )
                if mode == "auto":
                    assert session_headers == [None] * 3
                assert requests.closed == 4
            assert requests.closed == 4


@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize("json_response", [False, True])
async def test_fresh_clients_reuse_tcp_and_application_shutdown_closes_pool(
    monkeypatch: pytest.MonkeyPatch,
    mode: Literal["auto", "legacy"],
    json_response: bool,
) -> None:
    connect = AsyncMock(wraps=AnyIOBackend().connect_tcp)
    monkeypatch.setattr(PublicMcpNetwork, "connect_tcp", connect)
    host = Octomate(oauth_encryption_key=ENCRYPTION_KEY)
    close = AsyncMock(wraps=host.mcp.http_transport._pool.aclose)
    monkeypatch.setattr(host.mcp.http_transport._pool, "aclose", close)
    user = await a_user()
    scope = a_turn(UserProfile(user_id=user.id, user=Relation(user)))
    upstream = FastMCP("pooled-http")

    @upstream.tool
    def identify() -> str:
        return get_http_headers(include={"authorization"})["authorization"]

    async with (
        served(upstream, stateless=True, json_response=json_response) as url,
        host.lifespan(host),
    ):
        async with asyncio.TaskGroup() as tasks:
            for token in ("first", "second"):
                tasks.create_task(
                    host.mcp.install(
                        user.id,
                        install_request(token).model_copy(
                            update={"url": url, "namespace": f"research-{token}"}
                        ),
                    )
                )
        frontend = FastMCP("frontend")
        frontend.mount(tentacles_mcp(fixed_session(scope), manager=host.mcp))
        async with Client(frontend, mode=mode, cache=False) as client:
            await client.list_tools()
            warmed_connections = connect.await_count
            assert warmed_connections > 0
            for token in ("first", "second", "first"):
                result = await client.call_tool(
                    f"personal_research-{token}_identify", {}
                )
                assert result.structured_content == {"result": f"Bearer {token}"}
                close.assert_not_awaited()
            assert connect.await_count == warmed_connections
            async with asyncio.TaskGroup() as tasks:
                calls = [
                    tasks.create_task(
                        client.call_tool(f"personal_research-{token}_identify", {})
                    )
                    for token in ("first", "second")
                ]
            assert [call.result().structured_content for call in calls] == [
                {"result": "Bearer first"},
                {"result": "Bearer second"},
            ]
            close.assert_not_awaited()
    close.assert_awaited_once()


async def test_overlapping_frontends_keep_progress_and_elicitation_separate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(PublicMcpNetwork, "connect_tcp", AnyIOBackend.connect_tcp)
    host = Octomate()
    user = await a_user()
    scope = a_turn(UserProfile(user_id=user.id, user=Relation(user)))
    upstream = FastMCP("callbacks")
    started, finish = asyncio.Event(), asyncio.Event()
    progress: dict[str, list[str | None]] = {"first": [], "second": []}

    @upstream.tool
    async def identify(name: str, ctx: Context) -> str:
        if name == "first":
            started.set()
            await finish.wait()
        await ctx.report_progress(1, 1, name)
        response = await ctx.elicit(name, str)
        return response.data if response.action == "accept" else response.action

    async with served(upstream, stateless=False) as upstream_url:
        await host.mcp.install(
            user.id, install_request().model_copy(update={"url": upstream_url})
        )
        frontend = tentacles_mcp(fixed_session(scope), manager=host.mcp)
        async with host.mcp.http_transport as transport:
            requests = Requests(transport)
            host.mcp.httpx_client_factory = into(requests)

            async def call(name: str) -> None:
                async def report(
                    current: float, total: float | None, message: str | None
                ) -> None:
                    progress[name].append(message)

                elicitation = AsyncMock(return_value={"value": name})
                async with Client(
                    frontend,
                    mode="legacy",
                    elicitation_handler=elicitation,
                    progress_handler=report,
                ) as client:
                    await client.list_tools()
                    result = await client.call_tool(
                        "personal_research_identify", {"name": name}
                    )
                    assert result.data == name
                    elicitation.assert_awaited_once()
                    assert elicitation.call_args.args[0] == name

            async with asyncio.timeout(10):
                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(call("first"))
                    await started.wait()
                    second = tasks.create_task(call("second"))
                    await second
                    finish.set()
                assert progress == {"first": ["first"], "second": ["second"]}
                assert requests.methods.count("initialize") == 3
                assert requests.closed == 3


async def test_unsupported_get_does_not_prevent_tool_results(
    caplog: pytest.LogCaptureFixture,
) -> None:
    host = Octomate()
    user = await a_user()
    scope = a_turn(UserProfile(user_id=user.id, user=Relation(user)))
    upstream = FastMCP("post-only")
    retried = asyncio.Event()

    @upstream.tool
    async def answer() -> str:
        await asyncio.wait_for(retried.wait(), timeout=5)
        return "ready"

    class PostOnly(Requests):
        def __init__(self, transport: httpx2.AsyncBaseTransport) -> None:
            super().__init__(transport)
            self.gets: dict[str, int] = {}

        async def handle_async_request(
            self, request: httpx2.Request
        ) -> httpx2.Response:
            if request.method == "GET":
                session = request.headers["mcp-session-id"]
                self.gets[session] = self.gets.get(session, 0) + 1
                if self.gets[session] == 2:
                    retried.set()
                return httpx2.Response(405, request=request)
            return await super().handle_async_request(request)

    async with served(upstream, stateless=False) as upstream_url:
        await host.mcp.install(
            user.id, install_request().model_copy(update={"url": upstream_url})
        )
        frontend = tentacles_mcp(fixed_session(scope), manager=host.mcp)
        async with httpx2.AsyncHTTPTransport() as transport:
            requests = PostOnly(transport)
            host.mcp.httpx_client_factory = into(requests)
            with caplog.at_level(logging.INFO, logger="mcp.client.streamable_http"):
                async with Client(frontend, mode="legacy") as client:
                    await client.list_tools()
                    result = await client.call_tool("personal_research_answer", {})
                    assert result.data == "ready"
                assert requests.methods.count("initialize") == 2
                assert requests.methods.count("tools/call") == 1
                assert max(requests.gets.values()) == 2
                assert requests.closed == 2
            assert caplog.text.count("GET stream disconnected, reconnecting") >= 1
