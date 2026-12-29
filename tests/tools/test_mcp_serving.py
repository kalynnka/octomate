"""Octomate serving its MCP server: one endpoint, `/mcp`, behind the
registered users' scoped API tokens, so a deployment with
no registered user serves it locked outright.

Spoken to over the wire — through the mounted app, bearer and all — which is how a
driven Codex turn or a native session reaches it; the gateway's own tools are
pinned in memory by `test_gateway_tools`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from functools import partial
from typing import Annotated, Literal, Self
from unittest.mock import AsyncMock, Mock, call

import httpx2
import pytest
from fastapi import Depends, FastAPI
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.base import Octomate
from octomate.config.agents import AgentConfig
from octomate.config.base import OctomateConfig
from octomate.config.channels import ChannelConfig
from octomate.dependencies import http_client
from octomate.events import (
    GatewayEvent,
    ReflexAsleepEvent,
    ReflexAwakeEvent,
    RunEndedEvent,
)
from octomate.managers.gateway import GatewayManager, GatewayRefusal, OctomateSession
from octomate.managers.invocation import Interruption
from octomate.mcp.dependencies import native_session
from octomate.mcp.gateway import CLIENT_HEADER, CONVERSATION_HEADER
from octomate.mcp.history import HISTORY_TOOLS
from octomate.mcp.oauth import CONFIRM_TOOL, CONNECT_TOOL, LINK_PROFILE_TOOL
from octomate.mcp.server import (
    DISABLE_MCP,
    ENABLE_MCP,
    INSTALL_MCP,
    LIST_MCP_TENTACLES,
    LIST_MCP_TOOLS,
    LIST_MCPS,
    OCTOMATE_MCP_PATH,
    REFRESH_MCP_CATALOG,
    SEARCH_MCP_TOOLS,
    UNINSTALL_MCP,
    history_tool,
    octomate_instructions,
)
from octomate.nerve import Nerves, ThreadTopic
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.mcp import McpInstallRequest
from octomate.schemas.thread import ThreadKey
from octomate.schemas.triage import SchemeDecision
from octomate.signals import NativeAwakeSignal, NativeGatewaySignal, SummonSignal
from octomate.tentacles.mcp import OAuthMcpTentacle
from octomate.types.model import ModelCatalog, ModelMeta
from tests.support.agents import FakeAgent
from tests.support.channels import FakeChannelTentacle, FakeOctomate
from tests.support.nerve import finished, held, settled
from tests.support.users import a_api_key, a_user, auth_config

LIST_TOOLS = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}

# Octomate's own families, in the order the server lists them.
OCTOMATE_TOOLS = [
    "gateway_inspect",
    "gateway_summon",
    "gateway_teleport",
    "gateway_scheme",
    "gateway_send",
    "gateway_commission",
    "gateway_whisper",
    "projects_list",
    "projects_get",
    "projects_create",
    "projects_update",
    "projects_promote",
    *map(history_tool, HISTORY_TOOLS),
]


@pytest.fixture(autouse=True)
async def db(in_memory_engine: AsyncEngine) -> None:
    return


@asynccontextmanager
async def served(
    octomate: Octomate | None = None,
) -> AsyncGenerator[tuple[Octomate, FastAPI]]:
    """Octomate's app with its MCP server up: the transport lives in the app
    lifespan, which Starlette never runs for a mounted app on its own. A context
    rather than a fixture because the transport's task group must be left from
    the task that entered it, and a fixture's teardown runs in another."""
    octomate = octomate or Octomate(config=OctomateConfig(auth=auth_config()))
    app = octomate
    async with app.router.lifespan_context(app), octomate.run_tentacles():
        yield octomate, app


async def test_http_client_dependency_is_shared_and_closed_with_the_service() -> None:
    octomate = Octomate()
    assert type(octomate.http_client._transport) is httpx2.AsyncHTTPTransport
    assert octomate.http_client._transport is not octomate.mcp.http_transport

    @octomate.get("/test/http-client")
    async def client_identity(
        client: Annotated[httpx2.AsyncClient, Depends(http_client)],
    ) -> dict[str, bool]:
        return {"shared": client is octomate.skills.http_client}

    async with (
        octomate.lifespan(octomate),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=octomate), base_url="http://octomate"
        ) as browser,
    ):
        for _ in range(2):
            assert (await browser.get("/test/http-client")).json() == {"shared": True}
        assert not octomate.http_client.is_closed
        assert not octomate.http_client.follow_redirects
        assert not octomate.http_client.trust_env
        assert octomate.http_client.timeout.read == 15
    assert octomate.http_client.is_closed


async def test_tentacles_start_after_api_lifespan_and_agents_before_channels() -> None:
    started: list[str] = []

    class DiscoveringAgent(FakeAgent):
        async def __aenter__(self) -> Self:
            self.deps.providers.register_models(
                self.id,
                ModelCatalog({"discovered": ModelMeta()}, default_model="discovered"),
            )
            started.append("agent")
            return await super().__aenter__()

    class ReadyChannel(FakeChannelTentacle):
        async def probe(self) -> None:
            assert list(self.octomate.agents["inkling"].catalog.models) == [
                "discovered"
            ]
            started.append("channel")
            await super().probe()

    octomate = Octomate()
    octomate.connect(ReadyChannel(octomate=octomate))
    octomate.connect(DiscoveringAgent(octomate=octomate, injected_models={}))

    async with octomate.lifespan(octomate):
        assert started == []
        async with octomate.run_tentacles():
            assert started == ["agent", "channel"]


def over(
    octomate: Octomate,
    app: FastAPI,
    headers: dict[str, str],
    *,
    mode: Literal["auto", "legacy", "2026-07-28"] = "auto",
) -> Client[StreamableHttpTransport]:
    """An MCP client speaking streamable HTTP into `app` without a socket."""

    def asgi(
        headers: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | None = None,
        follow_redirects: bool = True,
    ) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url="http://octomate",
            headers=headers,
            timeout=timeout,
            auth=auth,
            follow_redirects=follow_redirects,
        )

    return Client(
        StreamableHttpTransport(
            f"http://octomate{OCTOMATE_MCP_PATH}",
            headers=headers,
            httpx_client_factory=asgi,
        ),
        mode=mode,
    )


DRIVEN_BEARER = {"Authorization": "Bearer lu-token"}


async def a_driven_deployment() -> Octomate:
    """A deployment whose driven turns carry the persisted bearer for `lu`."""
    user = await a_user("lu", profiles={"im": "alice"})
    await a_api_key(user, "lu-token")
    return Octomate(config=OctomateConfig(auth=auth_config()))


async def a_driven_turn(octomate: Octomate) -> OctomateSession:
    """A turn at the gateway, as React registers one: the session a served call
    naming its conversation runs against, kicked by `lu`'s linked account."""
    profile = await octomate.users.profile("im", "alice")
    assert profile is not None
    session = OctomateSession(
        nerves=Nerves(),
        channel_routes={"im": []},
        current_agent_id="codex",
        channels={"im": FakeChannelTentacle(octomate=octomate)},
        conversation_id=uuid7(),
        conversation_address=ChannelAddress(
            channel_tentacle_id="im",
            chat_type="group",
            chat_id="room",
            user_id="alice",
            shared=True,
        ),
        files=octomate.files,
        projects=octomate.projects,
        threads=octomate.threads,
        users=octomate.users,
        user_profile=profile,
    )
    octomate.gateway.register(session)
    return session


class ToolsTentacle(FakeChannelTentacle, OAuthMcpTentacle):
    """A channel composing the MCP component: a provider the link tools know by
    its id, acting as the person who linked it — nobody has, so it lists
    nothing."""

    label = "Tools"
    upstream = "https://tools.example/mcp"
    instructions = "## Tools\n\nA fake provider's own contract.\n"


def test_every_tentacle_composing_mcp_is_a_provider_and_its_type_is_proxied_once() -> (
    None
):
    octomate = Octomate(config=OctomateConfig(auth=auth_config()))
    octomate.connect(ToolsTentacle(id="a", octomate=octomate))
    octomate.connect(ToolsTentacle(id="b", octomate=octomate))

    instructions = octomate_instructions()

    assert [entry.id for entry in octomate.mcp.available()] == ["a", "b"]
    assert "oauth_connect" in instructions
    assert "A fake provider's own contract." not in instructions
    assert "`a` (Tools)" not in instructions


def test_instructions_describe_only_user_scoped_discovery() -> None:
    instructions = octomate_instructions()
    assert "current user's installed MCPs" in instructions
    assert "Task management" not in instructions
    assert "write_todos" not in instructions
    assert "oauth_connect" in instructions


async def test_a_provider_adds_the_link_tools_and_lists_nothing_of_its_own() -> None:
    # Initial discovery exposes local helpers even before an account is linked.
    octomate = await a_driven_deployment()
    octomate.connect(ToolsTentacle(id="a", octomate=octomate))
    async with served(octomate) as (octomate, app):
        session = await a_driven_turn(octomate)
        async with over(
            octomate,
            app,
            {**DRIVEN_BEARER, CONVERSATION_HEADER: str(session.conversation_id)},
        ) as client:
            tools = await client.list_tools()
            with pytest.raises(ToolError, match="unavailable"):
                await client.call_tool(CONNECT_TOOL, {"provider": "nope"})

    assert [tool.name for tool in tools] == [
        *OCTOMATE_TOOLS,
        LIST_MCP_TENTACLES,
        LIST_MCPS,
        INSTALL_MCP,
        ENABLE_MCP,
        DISABLE_MCP,
        UNINSTALL_MCP,
        REFRESH_MCP_CATALOG,
        LIST_MCP_TOOLS,
        CONNECT_TOOL,
        CONFIRM_TOOL,
        LINK_PROFILE_TOOL,
        "skill_install",
        "skill_remove",
        "artifact_create",
        "artifact_get",
        "artifact_list",
        "artifact_search",
        "artifact_update",
        "artifact_delete",
        SEARCH_MCP_TOOLS,
    ]
    # Codex runs a tool that says it only reads without asking first.
    assert [
        tool.name
        for tool in tools
        if tool.annotations is not None and tool.annotations.read_only_hint
    ] == [
        "gateway_inspect",
        "projects_list",
        "projects_get",
        *map(history_tool, HISTORY_TOOLS),
        LIST_MCP_TENTACLES,
        LIST_MCPS,
        LIST_MCP_TOOLS,
        "artifact_get",
        "artifact_list",
        "artifact_search",
        SEARCH_MCP_TOOLS,
    ]


@pytest.mark.parametrize("host", ["octomate", "127.0.0.1:8000"])
@pytest.mark.parametrize("query", ["", "?probe=a%2Fb"])
async def test_a_bare_deployment_is_served_locked(host: str, query: str) -> None:
    # No registered user: the endpoint still exists, and nothing at all opens
    # it — every bearer there is names a person, and none is registered.
    async with served() as (_, app):
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://octomate"
        ) as http:
            response = await http.post(
                f"{OCTOMATE_MCP_PATH}{query}",
                json=LIST_TOOLS,
                headers={"Accept": "application/json, text/event-stream", "Host": host},
            )
            assert response.status_code == 401
            assert "location" not in response.headers
            assert OCTOMATE_MCP_PATH == "/mcp"
            assert (await http.post("/octomate/mcp")).status_code == 404


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="no-header"),
        pytest.param({"Authorization": "Bearer wrong"}, id="wrong-secret"),
        pytest.param({"Authorization": "the-hook-secret"}, id="bare-secret-no-scheme"),
    ],
)
async def test_the_server_refuses_an_unauthenticated_call(
    headers: dict[str, str],
) -> None:
    async with (
        served() as (_, app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url="http://octomate",
            follow_redirects=True,
        ) as http,
    ):
        response = await http.post(
            OCTOMATE_MCP_PATH,
            json=LIST_TOOLS,
            headers={"Accept": "application/json, text/event-stream", **headers},
        )

    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Bearer")


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
async def test_mcp_requests_can_alternate_between_replicas_without_sessions(
    mode: Literal["legacy", "2026-07-28"],
) -> None:
    first = await a_driven_deployment()
    second = Octomate(config=OctomateConfig(auth=auth_config()))
    for host in (first, second):
        host.connect(FakeAgent(id="codex", octomate=host))
    transports = [httpx2.ASGITransport(app=first), httpx2.ASGITransport(app=second)]
    destinations: list[int] = []

    async def route(request: httpx2.Request) -> httpx2.Response:
        destination = len(destinations) % len(transports)
        destinations.append(destination)
        assert "mcp-session-id" not in request.headers
        response = await transports[destination].handle_async_request(request)
        assert "mcp-session-id" not in response.headers
        return response

    async with served(first), served(second), asyncio.timeout(10):
        async with Client(
            StreamableHttpTransport(
                f"http://octomate{OCTOMATE_MCP_PATH}",
                headers={**DRIVEN_BEARER, CLIENT_HEADER: "codex"},
                httpx_client_factory=lambda headers=None, timeout=None, auth=None, follow_redirects=False: (
                    httpx2.AsyncClient(
                        transport=httpx2.MockTransport(route),
                        headers=headers,
                        timeout=timeout,
                        auth=auth,
                        follow_redirects=follow_redirects,
                    )
                ),
            ),
            mode=mode,
            cache=False,
        ) as client:
            assert LIST_MCPS in {tool.name for tool in await client.list_tools()}
            for _ in range(2):
                result = await client.call_tool(LIST_MCPS, {})
                assert result.data == []
    assert set(destinations) == {0, 1}


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
async def test_an_api_token_opens_the_shared_spells_and_the_history_tools(
    mode: Literal["legacy", "2026-07-28"],
) -> None:
    async with served(await a_driven_deployment()) as (octomate, app):
        async with over(octomate, app, DRIVEN_BEARER, mode=mode) as client:
            tools = await client.list_tools()
            assert await client.list_resources() == []

    assert [tool.name for tool in tools] == [
        *OCTOMATE_TOOLS,
        LIST_MCP_TENTACLES,
        LIST_MCPS,
        INSTALL_MCP,
        ENABLE_MCP,
        DISABLE_MCP,
        UNINSTALL_MCP,
        REFRESH_MCP_CATALOG,
        LIST_MCP_TOOLS,
        CONNECT_TOOL,
        CONFIRM_TOOL,
        LINK_PROFILE_TOOL,
        "skill_install",
        "skill_remove",
        "artifact_create",
        "artifact_get",
        "artifact_list",
        "artifact_search",
        "artifact_update",
        "artifact_delete",
        SEARCH_MCP_TOOLS,
    ]


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
async def test_a_served_call_runs_against_the_turn_its_header_names(
    mode: Literal["legacy", "2026-07-28"],
) -> None:
    async with served(await a_driven_deployment()) as (octomate, app):
        session = await a_driven_turn(octomate)
        async with over(
            octomate,
            app,
            {**DRIVEN_BEARER, CONVERSATION_HEADER: str(session.conversation_id)},
            mode=mode,
        ) as client:
            result = await client.call_tool(
                "gateway_inspect", {"reveal": "destinations"}
            )
            with pytest.raises(ToolError, match="Unknown tool"):
                await client.call_tool(
                    "add_todo", {"content": "Test", "active_form": "Testing"}
                )
            # Naming a channel browses it instead, and this one runs nobody.
            with pytest.raises(ToolError, match="No connected agent serves"):
                await client.call_tool(
                    "gateway_inspect",
                    {"reveal": "destinations", "channel": "im", "inside": "200"},
                )

    addresses = TypeAdapter(list[ChannelAddress]).validate_json(result.data)
    assert addresses == await session.inspect("destinations")


async def test_a_driven_turn_answers_only_its_kickers_bearer() -> None:
    # `hui` is registered too, but the turn was kicked by `lu`: a valid API
    # token opens the endpoint, and the gateway still refuses to let it drive
    # someone else's session.
    user = await a_user("lu", profiles={"im": "alice"})
    await a_api_key(user, "lu-token")
    user = await a_user("hui")
    await a_api_key(user, "hui-token")
    octomate = Octomate(config=OctomateConfig(auth=auth_config()))
    async with served(octomate) as (octomate, app):
        session = await a_driven_turn(octomate)
        header = {CONVERSATION_HEADER: str(session.conversation_id)}
        async with over(
            octomate, app, {"Authorization": "Bearer hui-token", **header}
        ) as client:
            with pytest.raises(ToolError, match="not this bearer's to drive"):
                await client.call_tool("gateway_inspect", {"reveal": "routes"})


async def test_a_call_naming_no_turn_is_refused() -> None:
    async with served(await a_driven_deployment()) as (octomate, app):
        await a_driven_turn(octomate)

        async with over(octomate, app, DRIVEN_BEARER) as client:
            with pytest.raises(ToolError, match="names no identity"):
                await client.call_tool("gateway_inspect", {"reveal": "routes"})

        stray = {**DRIVEN_BEARER, CONVERSATION_HEADER: "not-a-uuid"}
        async with over(octomate, app, stray) as client:
            with pytest.raises(ToolError, match="not a conversation id"):
                await client.call_tool("gateway_inspect", {"reveal": "routes"})

        unknown = {**DRIVEN_BEARER, CONVERSATION_HEADER: str(uuid7())}
        async with over(octomate, app, unknown) as client:
            with pytest.raises(ToolError, match="No turn of conversation"):
                await client.call_tool("gateway_inspect", {"reveal": "routes"})


async def test_idle_driven_discovery_is_empty_without_hiding_call_refusals(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logging.getLogger("fastmcp"), "propagate", True)
    async with served(await a_driven_deployment()) as (octomate, app):
        session = await a_driven_turn(octomate)
        installations = AsyncMock(return_value=[])
        monkeypatch.setattr(octomate.mcp, "list", installations)
        async with over(
            octomate,
            app,
            {**DRIVEN_BEARER, CONVERSATION_HEADER: str(session.conversation_id)},
        ) as client:
            active = await client.list_tools()
            installations.assert_awaited_once_with(session.owner_id, enabled=True)
            installations.reset_mock()
            octomate.gateway.unregister(session)
            caplog.clear()

            idle = await client.list_tools()

            assert [tool.name for tool in idle] == [tool.name for tool in active]
            installations.assert_not_awaited()
            assert "Error during list_tools" not in caplog.text
            with pytest.raises(ToolError, match="No turn of conversation"):
                await client.call_tool("gateway_inspect", {"reveal": "routes"})

            octomate.gateway.register(session)
            await client.list_tools()
            installations.assert_awaited_once_with(session.owner_id, enabled=True)


async def a_native_deployment() -> FakeOctomate:
    """A registered native Claude session with a linked account on `im`."""
    user = await a_user("luhui", profiles={"im": "alice"})
    await a_api_key(user, "luhui-token")
    octomate = FakeOctomate(
        config=OctomateConfig.model_validate(
            {"agents": {"claude": {}}, "auth": auth_config()}
        ),
    )
    octomate.connect(FakeAgent(id="other"))
    octomate.connect(FakeAgent(id="claude"))
    octomate.connect(
        FakeChannelTentacle(
            octomate=octomate,
            config=ChannelConfig(
                type="fake",
                agents=["other"],
            ),
        )
    )
    return octomate


NATIVE = {CLIENT_HEADER: "claude"}
USER_BEARER = {"Authorization": "Bearer luhui-token"}


async def test_concurrent_native_calls_inject_their_own_sessions() -> None:
    octomate = Octomate(config=OctomateConfig(auth=auth_config()))
    octomate.connect(FakeAgent(id="claude"))
    for username in ("alice", "bob"):
        user = await a_user(username)
        await a_api_key(user, f"{username}-token")
        instance = await octomate.mcp.install(
            user.id,
            McpInstallRequest.model_validate(
                {
                    "name": username,
                    "namespace": "work",
                    "url": "https://mcp.example/mcp",
                    "auth": {"kind": "none"},
                }
            ),
        )
        await octomate.mcp.disable(user.id, instance.id)

    async with (
        served(octomate) as (octomate, app),
        over(octomate, app, {**NATIVE, "Authorization": "Bearer alice-token"}) as alice,
        over(octomate, app, {**NATIVE, "Authorization": "Bearer bob-token"}) as bob,
    ):
        tools = {tool.name: tool for tool in await alice.list_tools()}
        assert "scope" not in tools[LIST_MCPS].input_schema.get("properties", {})
        assert "scope" not in tools[LIST_MCP_TOOLS].input_schema.get("properties", {})
        results = await asyncio.gather(
            alice.call_tool(LIST_MCPS, {}), bob.call_tool(LIST_MCPS, {})
        )
    for username, result in zip(("alice", "bob"), results, strict=True):
        assert result.structured_content is not None
        [installation] = result.structured_content["result"]
        assert installation["name"] == username


@pytest.mark.parametrize("agent_tentacle_id", ["claude", "codex", "deepseek"])
async def test_native_client_resolves_the_named_agent_and_profile(
    agent_tentacle_id: str,
) -> None:
    await a_user("owner")
    host = Octomate()
    for agent_id in ("claude", "codex", "deepseek"):
        host.connect(FakeAgent(id=agent_id))
    session = await native_session(
        host.tentacles,
        agent_tentacle_id,
        "owner",
        files=host.files,
        invocations=host.invocations,
        projects=host.projects,
        threads=host.threads,
        users=host.users,
    )
    assert session.current_agent_id == agent_tentacle_id
    assert session.user_profile is not None
    assert session.user_profile.channel_tentacle_id == agent_tentacle_id


async def test_native_session_discovers_routes_once_on_first_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = await a_native_deployment()
    routes = Mock(wraps=GatewayManager.available_routes)
    monkeypatch.setattr(GatewayManager, "available_routes", routes)
    session = await native_session(
        host.tentacles,
        "claude",
        "luhui",
        files=host.files,
        invocations=host.invocations,
        projects=host.projects,
        threads=host.threads,
        users=host.users,
    )
    routes.assert_not_called()
    offered = await session.inspect("routes", channel="im")
    other = host.agents["other"]
    assert offered == other.routes(other.catalog)
    assert await session.inspect("routes", channel="im") == offered
    routes.assert_called_once_with(host.channels, host.agents, session.preferences)


async def test_native_client_requires_a_configured_owner() -> None:
    await a_user("owner")
    host = Octomate()
    with pytest.raises(ToolError, match="names no configured agent"):
        await native_session(
            host.tentacles,
            "claude",
            "owner",
            files=host.files,
            invocations=host.invocations,
            projects=host.projects,
            threads=host.threads,
            users=host.users,
        )


async def test_native_session_requires_the_same_runtime_thread_and_bearer() -> None:
    host = await a_driven_deployment()
    await a_user("visitor")
    host.connect(FakeAgent(id="codex"))
    host.connect(FakeAgent(id="other"))
    address = ChannelAddress("codex", "thread", "native-1", "lu")
    native = partial(
        native_session,
        host.tentacles,
        files=host.files,
        invocations=host.invocations,
        projects=host.projects,
        threads=host.threads,
        users=host.users,
    )
    session = await native("codex", "lu")
    session.conversation_address = address
    session.conversation_id = uuid7()
    caller = await native("codex", "lu")
    visitor = await native("codex", "visitor")
    other = await native("other", "lu")
    async with host.gateway.driving(session):
        assert caller.native_turn("native-1") is session
        with pytest.raises(GatewayRefusal, match="Only the thread owner"):
            visitor.native_turn("native-1")
        assert other.native_turn("native-1") is other
        assert caller.native_turn("other") is caller
        duplicate = await native("codex", "lu")
        duplicate.conversation_id = uuid7()
        duplicate.conversation_address = address
        async with host.gateway.driving(duplicate):
            with pytest.raises(GatewayRefusal, match="More than one turn"):
                caller.native_turn("native-1")
    assert caller.native_turn("native-1") is caller


@pytest.mark.parametrize("client_id", ["missing", "claude-native", "im"])
async def test_a_client_header_naming_no_configured_agent_is_refused(
    client_id: str,
) -> None:
    async with served(await a_native_deployment()) as (octomate, app):
        async with over(
            octomate, app, {**USER_BEARER, CLIENT_HEADER: client_id}
        ) as client:
            with pytest.raises(ToolError, match="names no configured agent"):
                await client.call_tool("gateway_inspect", {"reveal": "routes"})


async def test_native_session_sees_tentacles_connected_after_server_creation() -> None:
    host = await a_driven_deployment()
    server = host.fastmcp
    host.connect(FakeAgent(id="claude"))
    host.connect(
        FakeChannelTentacle(config=ChannelConfig(type="fake", agents=["claude"]))
    )
    async with (
        served(host) as (_, app),
        over(host, app, {**DRIVEN_BEARER, **NATIVE}) as client,
    ):
        result = await client.call_tool("gateway_inspect", {"reveal": "destinations"})
    assert host.fastmcp is server
    assert TypeAdapter(list[ChannelAddress]).validate_json(result.data) == [
        ChannelAddress("im", "dm", "", "alice")
    ]


async def test_a_native_call_runs_against_an_ephemeral_session() -> None:
    async with served(await a_native_deployment()) as (octomate, app):
        async with over(octomate, app, {**USER_BEARER, **NATIVE}) as client:
            result = await client.call_tool(
                "gateway_inspect", {"reveal": "destinations"}
            )

    # The bearer named luhui, so their linked account's crossing is on offer, and
    # nothing was ever registered: the session lived exactly one call.
    assert TypeAdapter(list[ChannelAddress]).validate_json(result.data) == [
        ChannelAddress("im", "dm", "", "alice")
    ]
    assert octomate.gateway.sessions == {}


@pytest.mark.parametrize("driven_gateway", [True, False])
async def test_identified_native_scheme_runs_before_observation_ends(
    driven_gateway: bool,
) -> None:
    host = await a_driven_deployment()
    agent = host.connect(
        FakeAgent(id="codex", config=AgentConfig(type="fake", gateway=driven_gateway))
    )
    receiver = host.connect(FakeAgent(id="other"))
    channel = host.connect(
        FakeChannelTentacle(
            octomate=host, config=ChannelConfig(type="fake", agents=[receiver.id])
        )
    )
    profile = await host.users.native_profile(agent.id, "lu")
    assert profile is not None
    address = ChannelAddress(agent.id, "thread", "native-1", "lu")
    key = ThreadKey.model_validate(address)
    thread = await host.threads.ensure(key, native=True, owner_id=profile.user_id)
    conversation = await host.conversations.ensure(
        thread.id, agent_tentacle_id=agent.id, native=True
    )
    destination = ThreadKey(
        channel_tentacle_id=channel.id, chat_type="dm", chat_id="alice"
    )

    async def source() -> AsyncGenerator[RunEndedEvent]:
        active = host.active_reflexes[key]
        session = host.gateway.get(conversation.id)
        assert session is not None
        assert session.native
        async with host.nerves.events.subscribe(ThreadTopic(destination)) as live:
            await client.call_tool(
                "gateway_scheme",
                {
                    "hint": "Working on it",
                    "brief": "Please take this up.",
                    "destination": {"kind": "dm", "channel": channel.id},
                },
                meta={"threadId": address.chat_id},
            )
            await asyncio.wait_for(settled(live), timeout=5)
        assert host.active_reflexes[key] is active
        assert active.agent_id == agent.id
        assert session.decision is None
        assert host.gateway.get(conversation.id) is session
        assert len(receiver.turns) == 1
        yield RunEndedEvent(external=True, outcome="completed")

    async with (
        served(host) as (_, app),
        over(host, app, {**DRIVEN_BEARER, CLIENT_HEADER: agent.id}) as client,
        host.nerves.events.subscribe(ThreadTopic(key)) as events,
    ):
        await agent.siphon.reflex(
            NativeAwakeSignal(agent.id, conversation.id, address, profile),
            origin=address,
            interruption=Interruption(),
            source=source(),
        )
        published = [impulse.event for impulse in held(events)]
    assert sum(isinstance(event, ReflexAwakeEvent) for event in published) == 1
    assert [event.action for event in published if isinstance(event, GatewayEvent)] == [
        "scheme"
    ]
    assert sum(isinstance(event, ReflexAsleepEvent) for event in published) == 1
    assert channel.opened_dms == ["alice"]
    assert not agent.turns
    assert not host.gateway.sessions
    assert not host.active_reflexes
    landed = await host.threads.get(destination)
    assert landed is not None
    [handoff] = landed.handoffs
    assert handoff.source_conversation_id == conversation.id


async def test_a_native_scheme_kicks_exactly_one_handoff() -> None:
    octomate = await a_native_deployment()
    async with served(octomate) as (octomate, app):
        async with over(octomate, app, {**USER_BEARER, **NATIVE}) as client:
            result = await client.call_tool(
                "gateway_scheme",
                {
                    "hint": "Working on it",
                    "brief": "Please take this up.",
                    "destination": {"kind": "dm", "channel": "im"},
                },
            )
        await asyncio.gather(
            *(finished(octomate, key) for key in list(octomate.active_reflexes))
        )

    assert result.data.startswith("Taking this to")
    assert isinstance(octomate, FakeOctomate)
    [signal] = octomate.kicks
    assert isinstance(signal, NativeGatewaySignal)
    assert signal.agent_id == "claude"
    # The handoff carries who the bearer named, so the run it starts knows whose
    # behalf it was asked on.
    assert signal.user_profile is not None
    assert signal.user_profile.name == "luhui"
    assert isinstance(signal.decision, SchemeDecision)
    assert signal.decision.destination == ChannelAddress("im", "dm", "", "alice")
    assert signal.decision.brief == "Please take this up."


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
async def test_native_summon_resolves_separately_for_discovery_and_execution(
    monkeypatch: pytest.MonkeyPatch,
    mode: Literal["legacy", "2026-07-28"],
) -> None:
    octomate = await a_native_deployment()
    resolve = AsyncMock(wraps=octomate.users.native_profile)
    monkeypatch.setattr(octomate.users, "native_profile", resolve)
    gateway = Mock(wraps=GatewayManager.available_routes)
    monkeypatch.setattr(GatewayManager, "available_routes", gateway)
    async with served(octomate) as (octomate, app):
        resolve.assert_not_awaited()
        async with over(octomate, app, {**USER_BEARER, **NATIVE}, mode=mode) as client:
            assert "gateway_summon" in {tool.name for tool in await client.list_tools()}
            resolve.assert_awaited_once_with("claude", "luhui")
            gateway.assert_not_called()
            resolve.reset_mock()
            result = await client.call_tool(
                "gateway_summon",
                {
                    "agent_id": "other",
                    "model": "test",
                    "hint": "Investigating separately",
                    "reason": "independent work",
                    "brief": "Find the cause of the failing test.",
                    "destination": {
                        "channel_tentacle_id": "im",
                        "chat_type": "dm",
                        "chat_id": "",
                        "user_id": "alice",
                    },
                },
            )
    gateway.assert_called_once()
    assert resolve.await_args_list
    assert all(
        invocation == call("claude", "luhui") for invocation in resolve.await_args_list
    )
    assert result.structured_content is not None
    opened = TypeAdapter(ChannelAddress).validate_python(
        result.structured_content["result"]
    )
    assert isinstance(octomate, FakeOctomate)
    [signal] = octomate.kicks
    assert isinstance(signal, SummonSignal)
    assert signal.destination == opened
    assert signal.user_profile is not None
    assert signal.user_profile.channel_tentacle_id == "im"
    assert signal.user_profile.channel_user_id == "alice"
    thread = await octomate.threads.get(ThreadKey.model_validate(opened))
    assert thread is None
    assert signal.source_conversation_id is None
