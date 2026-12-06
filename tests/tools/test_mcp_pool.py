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
from sqlalchemy.ext.asyncio import AsyncEngine
from sse_starlette.sse import AppStatus

from octomate import Octomate
from octomate.mcp.server import tentacles_mcp
from octomate.schemas.user import UserProfile
from tests.channels.slack.test_mcp import into
from tests.support.managers import fixed_session
from tests.support.users import a_user
from tests.tools.test_mcp import a_turn
from tests.tools.test_mcp_manager import Requests, install_request


@pytest.fixture(autouse=True)
async def db(in_memory_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(AppStatus, "should_exit", False)
    monkeypatch.setattr(AppStatus, "enable_automatic_graceful_drain", False)


@asynccontextmanager
async def served(server: FastMCP, *, stateless: bool) -> AsyncGenerator[str]:
    app = server.http_app(stateless_http=stateless)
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
async def test_http_frontends_use_fastmcp_isolated_sessions(
    mode: Literal["auto", "legacy"], stateless: bool
) -> None:
    host = Octomate()
    user = await a_user()
    scope = a_turn(UserProfile(user_id=user.id, user=Relation(user)))
    upstream = FastMCP("upstream")

    @upstream.tool
    def answer() -> str:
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
                        result = await client.call_tool("personal-research_answer", {})
                        assert result.data == "ready"
                assert requests.methods.count("tools/call") == 3
                assert requests.methods.count("initialize") == 9 * (mode == "legacy")
                assert requests.methods.count("server/discover") == 9 * (mode == "auto")
                assert requests.closed == 9
            assert requests.closed == 9


async def test_overlapping_frontends_keep_progress_and_elicitation_separate() -> None:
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
        async with httpx2.AsyncHTTPTransport() as transport:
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
                        "personal-research_identify", {"name": name}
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
                assert requests.methods.count("initialize") == 6
                assert requests.closed == 6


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
                    result = await client.call_tool("personal-research_answer", {})
                    assert result.data == "ready"
                assert requests.methods.count("initialize") == 3
                assert requests.methods.count("tools/call") == 1
                assert max(requests.gets.values()) == 2
                assert requests.closed == 3
            assert caplog.text.count("GET stream disconnected, reconnecting") >= 1
