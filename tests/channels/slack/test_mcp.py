"""Slack's own tools proxied on Octomate's one server, as the person who drove
the turn.

Spoken to over the wire where the identity comes from the request — the served
list, the refusals, and the connection round trip through the deployment's own
OAuth routes — and in memory where the upstream has to be stood in for: the one
call that reaches Slack carries that person's token, and a token Slack has since
revoked retires the connection.
"""

from __future__ import annotations

from base64 import urlsafe_b64encode
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import TracebackType
from typing import Self, cast
from urllib.parse import parse_qs

import anyio
import httpx2
import pytest
from fastapi import FastAPI
from fastmcp import Client, FastMCP
from fastmcp.client.transports import ClientTransport, FastMCPTransport
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from mcp.shared._httpx_utils import McpHttpClientFactory
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.base import Octomate
from octomate.config import OctomateConfig, SlackChannelConfig, SlackStreamConfig
from octomate.config.channels import SlackOAuthClientConfig
from octomate.managers.gateway import OctomateSession
from octomate.mcp.gateway import CONVERSATION_HEADER
from octomate.mcp.oauth import CONFIRM_TOOL, CONNECT_TOOL, LINK_PROFILE_TOOL
from octomate.mcp.server import (
    DISABLE_MCP,
    ENABLE_MCP,
    INSTALL_MCP,
    LIST_MCP_TENTACLES,
    LIST_MCP_TOOLS,
    LIST_MCPS,
    REFRESH_MCP_CATALOG,
    SEARCH_MCP_TOOLS,
    UNINSTALL_MCP,
    octomate_instructions,
    octomate_mcp,
)
from octomate.schemas.conversation import ChannelAddress
from tentacles.slack import SlackTentacle
from tentacles.slack.ink import SlackInk
from tests.channels.slack.fakes import FakeSlackInk, compose_slack_feelers
from tests.channels.slack.test_oauth import slack_transport
from tests.support.channels import FakeChannelTentacle
from tests.support.managers import FakeThreadManager, fixed_session
from tests.support.mcp import discover, install_tentacle
from tests.support.nerve import drained
from tests.support.users import a_api_key, a_user, auth_config
from tests.tools.test_mcp_serving import OCTOMATE_TOOLS, over, served

ENCRYPTION_KEY = SecretStr(urlsafe_b64encode(bytes(range(32))).decode())
BEARER = {"Authorization": "Bearer steve-token"}
SLACK = {"provider": "personal/slack"}
# What every caller is listed on a deployment with a Slack workspace: Octomate's
# own families and linking helpers; Slack's tools only once they have linked.
LISTED_TO_ALL = [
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
    SEARCH_MCP_TOOLS,
    "skill_install",
    "skill_remove",
    "artifact_create",
    "artifact_get",
    "artifact_list",
    "artifact_search",
    "artifact_update",
    "artifact_delete",
]


@pytest.fixture(autouse=True)
async def db(in_memory_engine: AsyncEngine) -> None:
    return


class ServedSlackTentacle(SlackTentacle):
    """The Slack tentacle as the served app starts it, minus the socket: the app's
    lifespan enters every channel, and a test workspace has no Slack to reach. Its
    siphon starts as any channel's does, so it draws what the nerve carries."""

    async def __aenter__(self) -> Self:
        await self.siphon.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.siphon.__aexit__(exc_type, exc, traceback)


async def a_deployment() -> Octomate:
    """A deployment whose driven turns are kicked by the registered `steve`, who
    is `U1` on the `slack` workspace."""
    user = await a_user("steve", profiles={"slack": "U1"})
    await a_api_key(user, "steve-token")
    return Octomate(
        config=OctomateConfig(auth=auth_config()), oauth_encryption_key=ENCRYPTION_KEY
    )


def a_workspace(
    octomate: Octomate, ink: FakeSlackInk, id: str = "slack"
) -> SlackTentacle:
    """A Slack workspace offering its tools, connected the way bootstrap connects
    one: its connector registered on the deployment's OAuth manager, its flow
    speaking to a stand-in for Slack that grants `xoxp-user` to `steve.li`."""
    config = SlackChannelConfig(
        app_id="A-test",
        bot_token=SecretStr("xoxb-test"),
        app_token=SecretStr("xapp-test"),
        stream=SlackStreamConfig(flush_interval=0),
        agents=["codex"],
        mcp=True,
        oauth=SlackOAuthClientConfig(client_id="1.2", client_secret=SecretStr("shh")),
    )
    transport = slack_transport(
        {"ok": True, "access_token": "xoxp-user", "token_type": "user"}
    )
    octomate.oauth.httpx_client_factory = lambda headers=None, timeout=None, auth=None: (
        httpx2.AsyncClient(
            transport=transport, headers=headers, timeout=timeout, auth=auth
        )
    )
    channel = ServedSlackTentacle(
        id=id, octomate=octomate, config=config, managers=octomate.managers
    )
    channel.ink = cast(SlackInk, ink)
    compose_slack_feelers(channel)
    octomate.connect(channel)
    return channel


async def a_slack_turn(
    octomate: Octomate, channel: SlackTentacle, address: ChannelAddress | None
) -> OctomateSession:
    """A turn at the gateway kicked by `steve`, on `address` — a Slack thread,
    another channel, or nowhere at all."""
    profile = await octomate.users.profile(channel.id, "U1")
    assert profile is not None
    session = OctomateSession(
        channel_routes={channel.id: []},
        current_agent_id="codex",
        channels={channel.id: channel, "im": FakeChannelTentacle(octomate=octomate)},
        conversation_id=uuid7(),
        conversation_address=address,
        nerves=octomate.nerves,
        files=octomate.files,
        projects=octomate.projects,
        threads=octomate.threads,
        users=octomate.users,
        user_profile=profile,
    )
    assert session.user_profile is not None
    await install_tentacle(channel, session.user_profile)
    octomate.gateway.register(session)
    return session


def a_slack_thread() -> ChannelAddress:
    return ChannelAddress(
        channel_tentacle_id="slack",
        chat_type="thread",
        chat_id="C1",
        user_id="U1",
        channel_thread_id="1710000000.000100",
        shared=True,
    )


def naming(session: OctomateSession) -> dict[str, str]:
    return {**BEARER, CONVERSATION_HEADER: str(session.conversation_id)}


def button_url(ink: FakeSlackInk) -> str:
    """The one link the workspace was sent: the button on the card in `ink`."""
    [(_, _, [message], _, _)] = ink.sent
    assert message.blocks is not None
    elements = message.blocks[-1]["elements"]
    assert isinstance(elements, list)
    [button] = elements
    assert isinstance(button, dict)
    url = button["url"]
    assert isinstance(url, str)
    return url


def browser(app: FastAPI) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://localhost:8000"
    )


async def connected[T: ClientTransport](
    app: Octomate, ink: FakeSlackInk, client: Client[T]
) -> None:
    """Link `steve`'s account as they would: ask for the link, open it, and come
    back from Slack with a code."""
    result = await client.call_tool(CONNECT_TOOL, SLACK)
    assert result.data == (
        "The authorization link is on its way to this user's direct messages."
    )
    with anyio.fail_after(5):
        await drained(*app.channels.values())
    async with browser(app) as http:
        opened = await http.get(button_url(ink))
        assert opened.status_code == 307
        query = parse_qs(httpx2.URL(opened.headers["location"]).query.decode())
        returned = await http.get(
            "/oauth/slack/callback",
            params={"state": query["state"][0], "code": "auth-code"},
        )
    assert returned.status_code == 200
    assert "Connected as steve.li in Ancher" in returned.text


def a_slack_upstream() -> tuple[FastMCP, list[str]]:
    """Slack's server as far as one tool goes, recording the bearer each call
    arrived with."""
    seen: list[str] = []
    upstream = FastMCP("slack-upstream")

    @upstream.tool(name="slack_read_user_profile")
    async def read_user_profile(user_id: str | None = None) -> str:
        seen.append(get_http_headers(include_all=True).get("authorization", ""))
        return "steve.li"

    return upstream, seen


def into(transport: httpx2.AsyncBaseTransport) -> McpHttpClientFactory:
    """An httpx2 client factory routing the proxy's calls into `transport` instead
    of Slack, with everything the proxy set on the client — the auth above all."""

    def factory(
        headers: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | None = None,
        follow_redirects: bool = True,
    ) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            transport=transport,
            base_url="https://mcp.slack.com",
            headers=headers,
            timeout=timeout,
            auth=auth,
            follow_redirects=follow_redirects,
        )

    return factory


@asynccontextmanager
async def in_memory(
    channel: SlackTentacle,
    session: OctomateSession,
    transport: httpx2.AsyncBaseTransport,
) -> AsyncGenerator[Client[FastMCPTransport]]:
    """The server mounted for one fixed turn on `channel`, Slack's upstream being
    `transport`."""
    channel.octomate.mcp.httpx_client_factory = into(transport)
    server = octomate_mcp(
        fixed_session(session),
        FakeThreadManager(),
        nerves=session.nerves,
        artifacts=channel.octomate.artifacts,
        conversations=channel.octomate.conversations,
        files=channel.octomate.files,
        manager=channel.octomate.mcp,
        projects=channel.octomate.projects,
        skills=channel.octomate.skills,
        users=channel.octomate.users,
        volumes=channel.octomate.volumes,
    )
    async with Client(server) as client:
        yield client


async def test_every_slack_workspace_is_a_provider_and_slack_is_proxied_once() -> None:
    octomate = await a_deployment()
    a_workspace(octomate, FakeSlackInk())
    a_workspace(octomate, FakeSlackInk(), id="slack-b")

    instructions = octomate_instructions()

    assert [entry.id for entry in octomate.mcp.available()] == ["slack", "slack-b"]
    assert "oauth_connect" in instructions
    assert "`slack` (Slack)" not in instructions


async def test_a_caller_with_no_turn_is_listed_no_slack_tool() -> None:
    octomate = await a_deployment()
    a_workspace(octomate, FakeSlackInk())
    async with served(octomate) as (octomate, app):
        async with over(octomate, app, BEARER) as client:
            tools = await client.list_tools()

    assert sorted(tool.name for tool in tools) == sorted(LISTED_TO_ALL)


async def test_slacks_tools_act_as_the_person_from_any_channel() -> None:
    # The person is the same everywhere, so a turn on another channel reaches
    # their Slack too — once they have linked it, with the token Octomate holds.
    octomate = await a_deployment()
    ink = FakeSlackInk()
    channel = a_workspace(octomate, ink)
    upstream, seen = a_slack_upstream()
    upstream_app = upstream.http_app()
    elsewhere = ChannelAddress(
        channel_tentacle_id="im",
        chat_type="group",
        chat_id="room",
        user_id="U1",
        shared=True,
    )
    async with served(octomate) as (octomate, app):
        away = await a_slack_turn(octomate, channel, elsewhere)
        async with over(octomate, app, naming(away)) as client:
            with pytest.raises(ToolError, match="Unknown tool"):
                await client.call_tool(
                    "personal_slack_slack_read_user_profile",
                    {},
                )

        session = await a_slack_turn(octomate, channel, a_slack_thread())
        async with over(octomate, app, naming(session)) as client:
            await connected(octomate, ink, client)

        async with (
            upstream_app.router.lifespan_context(upstream_app),
            in_memory(channel, away, httpx2.ASGITransport(app=upstream_app)) as client,
        ):
            tools = await client.list_tools()
            catalog = await discover(client, "personal/slack")
            result = await client.call_tool(
                "personal_slack_slack_read_user_profile",
                {},
            )

    assert {tool.name for tool in tools} == {
        *LISTED_TO_ALL,
        "personal_slack_slack_read_user_profile",
    }
    assert [tool.name for tool in catalog.tools] == ["slack_read_user_profile"]
    assert result.structured_content == {"result": "steve.li"}
    assert result.data == "steve.li"
    assert seen == ["Bearer xoxp-user"]


async def test_a_link_needs_a_channel_to_land_on() -> None:
    octomate = await a_deployment()
    channel = a_workspace(octomate, FakeSlackInk())
    async with served(octomate) as (octomate, app):
        nowhere = await a_slack_turn(octomate, channel, None)
        async with over(octomate, app, naming(nowhere)) as client:
            with pytest.raises(ToolError, match="no turn on a channel"):
                await client.call_tool(CONNECT_TOOL, SLACK)


async def test_an_unconnected_caller_is_listed_nothing_and_told_to_connect() -> None:
    octomate = await a_deployment()
    channel = a_workspace(octomate, FakeSlackInk())
    async with served(octomate) as (octomate, app):
        session = await a_slack_turn(octomate, channel, a_slack_thread())
        async with over(octomate, app, naming(session)) as client:
            tools = await client.list_tools()
            with pytest.raises(ToolError, match="Unknown tool"):
                await client.call_tool(
                    "personal_slack_slack_read_user_profile",
                    {},
                )
            status = await client.call_tool(CONFIRM_TOOL, SLACK)

    assert sorted(tool.name for tool in tools) == sorted(LISTED_TO_ALL)
    assert status.data == (
        "personal/slack needs authorization. Call `oauth_connect` with `personal/slack`."
    )


async def test_the_link_goes_to_their_direct_messages_and_nowhere_else() -> None:
    octomate = await a_deployment()
    ink = FakeSlackInk()
    channel = a_workspace(octomate, ink)
    async with served(octomate) as (octomate, app):
        session = await a_slack_turn(octomate, channel, a_slack_thread())
        async with over(octomate, app, naming(session)) as client:
            result = await client.call_tool(CONNECT_TOOL, SLACK)
        with anyio.fail_after(5):
            await drained(channel)

    # Asked from a shared thread, so the card went to `U1`'s own DM, and the
    # model was given nothing it could repeat into the thread.
    [(chat_id, chat_type, _, _, _)] = ink.sent
    assert (chat_id, chat_type) == ("D-U1", "dm")
    link = button_url(ink)
    assert link.startswith("http://localhost:8000/oauth/slack/start/")
    assert isinstance(result.data, str)
    assert link not in result.data


async def test_a_connected_caller_is_listed_slacks_tools_and_acts_as_themselves() -> (
    None
):
    octomate = await a_deployment()
    ink = FakeSlackInk()
    channel = a_workspace(octomate, ink)
    upstream, seen = a_slack_upstream()
    upstream_app = upstream.http_app()
    octomate.mcp.httpx_client_factory = into(httpx2.ASGITransport(app=upstream_app))
    async with (
        upstream_app.router.lifespan_context(upstream_app),
        served(octomate) as (octomate, app),
    ):
        session = await a_slack_turn(octomate, channel, a_slack_thread())
        async with over(octomate, app, naming(session)) as client:
            await connected(octomate, ink, client)
            status = await client.call_tool(CONFIRM_TOOL, SLACK)
        assert status.data == (
            "Authorization for personal/slack is active. Check the current tool catalog. "
            "If it is stale, call `mcp_refresh_catalog` with `namespace='personal/slack'`."
        )

        async with (
            in_memory(
                channel, session, httpx2.ASGITransport(app=upstream_app)
            ) as client,
        ):
            tools = await client.list_tools()
            catalog = await discover(client, "personal/slack")
            result = await client.call_tool(
                "personal_slack_slack_read_user_profile",
                {},
            )

    # Authorized discovery exposes Slack's tools; calls use the owner's token.
    assert {tool.name for tool in tools} == {
        *LISTED_TO_ALL,
        "personal_slack_slack_read_user_profile",
    }
    assert [tool.name for tool in catalog.tools] == ["slack_read_user_profile"]
    assert result.structured_content == {"result": "steve.li"}
    assert result.data == "steve.li"
    assert seen == ["Bearer xoxp-user"]


async def test_a_token_slack_has_revoked_retires_the_connection() -> None:
    octomate = await a_deployment()
    ink = FakeSlackInk()
    channel = a_workspace(octomate, ink)
    async with served(octomate) as (octomate, app):
        session = await a_slack_turn(octomate, channel, a_slack_thread())
        async with over(octomate, app, naming(session)) as client:
            await connected(octomate, ink, client)

        refusing = httpx2.MockTransport(lambda request: httpx2.Response(401))
        async with in_memory(channel, session, refusing) as client:
            with pytest.raises(ToolError):
                await client.call_tool(
                    "personal_slack_slack_read_user_profile",
                    {},
                )

        async with over(octomate, app, naming(session)) as client:
            status = await client.call_tool(CONFIRM_TOOL, SLACK)

    assert status.data == (
        "personal/slack needs authorization. Call `oauth_connect` with `personal/slack`."
    )
