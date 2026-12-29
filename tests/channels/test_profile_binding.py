from __future__ import annotations

from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, create_autospec
from urllib.parse import parse_qs, urlsplit

import discord
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from pydantic import AnyHttpUrl, SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate.config import AuthConfig, OAuthConfig, OctomateConfig
from octomate.config.channels import FastapiChannelConfig
from octomate.database import async_session
from octomate.events import LinkProfileAuthorizationEvent
from octomate.managers.gateway import OctomateSession
from octomate.mcp.oauth import LINK_PROFILE_TOOL
from octomate.nerve import Nerves
from octomate.schemas.auth import LinkProfileSession
from octomate.schemas.segments import AtData, AtSegment, TextSegment
from octomate.signals import DrivenAwakeSignal
from octomate.tentacles.fastapi.base import FastapiTentacle
from tentacles.discord.feelers.oauth import DiscordOAuthFeeler
from tests.channels.discord.test_feelers import RecordingDiscordUIInk
from tests.support.channels import FakeChannelTentacle, FakeOctomate
from tests.support.managers import fixed_session
from tests.support.mcp import tentacles_mcp
from tests.support.users import a_user


def link_profile_app() -> FakeOctomate:
    return FakeOctomate(
        config=OctomateConfig(
            auth=AuthConfig(
                access_token_salt=SecretStr("access-token-test-salt"),
                refresh_token_salt=SecretStr("refresh-token-test-salt"),
                api_key_salt=SecretStr("api-key-test-salt"),
            ),
            oauth=OAuthConfig(callback_base_uri=AnyHttpUrl("https://octomate.example")),
        )
    )


@pytest.fixture
async def link_profile_context(
    in_memory_engine: AsyncEngine,
) -> tuple[FakeChannelTentacle, MagicMock, FastMCP]:
    app = link_profile_app()
    channel = FakeChannelTentacle(octomate=app)
    await channel.ingest(
        {
            "message_id": "link-1",
            "user_id": "U1",
            "chat_id": "C1",
            "chat_type": "group",
            "segments": [
                AtSegment(data=AtData(user_id=channel.self_profile.channel_user_id)),
                TextSegment(data={"text": "Link my channel profile"}),
            ],
        }
    )
    [signal] = app.kicks
    assert isinstance(signal, DrivenAwakeSignal)
    # Bootstrap behavior is tested independently; Gateway rejects this ownerless profile.
    scope = create_autospec(
        OctomateSession,
        instance=True,
        nerves=Nerves(),
        channel_routes={},
        current_agent_id="inkling",
        channels={channel.id: channel},
        user_profile=signal.messages[-1].sender,
        conversation_address=signal.address,
        files=app.files,
        projects=app.projects,
        threads=app.threads,
        users=app.users,
    )
    server = tentacles_mcp(fixed_session(scope), manager=app.mcp, users=app.users)
    return channel, scope, server


@pytest.mark.parametrize("shared", [False, True])
async def test_tool_delivers_only_to_the_resolved_users_private_surface(
    link_profile_context: tuple[FakeChannelTentacle, MagicMock, FastMCP],
    shared: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel, scope, server = link_profile_context
    assert scope.conversation_address is not None
    scope.conversation_address = replace(
        scope.conversation_address,
        shared=shared,
        chat_type="group" if shared else "dm",
        chat_id="C1" if shared else "D1",
    )
    present = AsyncMock(wraps=channel.feelers.oauth.present)
    monkeypatch.setattr(channel.feelers.oauth, "present", present)
    async with Client(server) as client:
        tools = await client.list_tools()
        assert LINK_PROFILE_TOOL == "oauth_link_profile"
        assert not any(tool.name.startswith("profile_") for tool in tools)
        tool = next(tool for tool in tools if tool.name == LINK_PROFILE_TOOL)
        assert tool.input_schema.get("properties", {}) == {}
        result = await client.call_tool(LINK_PROFILE_TOOL, {})

    [sent] = channel.sent
    assert sent[0] == ("U1" if shared else "D1")
    assert sent[1] == "dm"
    assert channel.opened_dms == (["U1"] if shared else [])
    url = sent[2][0]["text"].split("](", 1)[1].split(")", 1)[0]
    present.assert_awaited_once()
    private_address, authorization = present.call_args.args
    assert private_address.shared is False
    assert isinstance(authorization, LinkProfileAuthorizationEvent)
    assert authorization.event_kind == "link_profile_authorization"
    assert authorization.host == channel.octomate.title
    assert str(authorization.authorization.authorization_uri) == url
    [ticket] = parse_qs(urlsplit(url).fragment)["link-profile"]
    assert ticket not in str(result)
    assert "link-profile=" not in str(result)
    assert "sent privately" in str(result)
    assert scope.user_profile is not None
    assert authorization.authorization.profile.id == scope.user_profile.id
    info = await channel.octomate.users.inspect_link_profile(SecretStr(ticket))
    assert info.profile.id == scope.user_profile.id
    assert info.profile.channel_user_id == "U1"
    assert info.profile.user_id is None


@pytest.mark.parametrize("shared", [False, True])
async def test_discord_delivers_host_authorization_as_a_private_link_button(
    link_profile_context: tuple[FakeChannelTentacle, MagicMock, FastMCP],
    shared: bool,
) -> None:
    channel, scope, server = link_profile_context
    assert scope.conversation_address is not None
    scope.conversation_address = replace(
        scope.conversation_address,
        shared=shared,
        chat_type="group" if shared else "dm",
        chat_id="C1" if shared else "D1",
    )
    ink = RecordingDiscordUIInk()
    channel.feelers.oauth = DiscordOAuthFeeler(ink)

    async with Client(server) as client:
        result = await client.call_tool(LINK_PROFILE_TOOL, {})

    [sent] = ink.sent
    assert (sent.chat_id, sent.chat_type) == ("900" if shared else "D1", "dm")
    assert ink.opened_dms == (["U1"] if shared else [])
    assert sent.message.content.startswith("**Octomate authorization**\n")
    assert "Requested through: im" in sent.message.content
    assert "Profile ID: U1" in sent.message.content
    assert "Link this profile to your Octomate account" in sent.message.content
    assert sent.message.view is not None
    [button] = sent.message.view.children
    assert isinstance(button, discord.ui.Button)
    assert button.style is discord.ButtonStyle.link
    assert button.label == "Continue in Octomate"
    assert button.custom_id is None
    assert button.url is not None
    assert button.url.startswith("https://octomate.example/#link-profile=")
    [ticket] = parse_qs(urlsplit(button.url).fragment)["link-profile"]
    assert ticket not in str(result)
    assert "link-profile=" not in str(result)
    assert "sent privately" in str(result)
    assert channel.sent == []
    assert scope.user_profile is not None
    info = await channel.octomate.users.inspect_link_profile(SecretStr(ticket))
    assert info.profile.id == scope.user_profile.id
    assert info.profile.user_id is None


@pytest.mark.parametrize("mismatch", ["user", "channel"])
async def test_tool_refuses_a_mismatched_turn_identity(
    link_profile_context: tuple[FakeChannelTentacle, MagicMock, FastMCP],
    mismatch: str,
) -> None:
    channel, scope, server = link_profile_context
    assert scope.conversation_address is not None
    if mismatch == "user":
        scope.conversation_address = replace(scope.conversation_address, user_id="U2")
    else:
        scope.channels["other"] = channel
        scope.conversation_address = replace(
            scope.conversation_address, channel_tentacle_id="other"
        )
    async with Client(server) as client:
        with pytest.raises(ToolError, match=r"requires a turn|does not match"):
            await client.call_tool(LINK_PROFILE_TOOL, {})
    assert channel.sent == []
    assert channel.opened_dms == []
    async with async_session() as session:
        assert await session.list(LinkProfileSession) == []


@pytest.mark.parametrize("channel_id", ["trunkline", "console-ui"])
async def test_tool_refuses_trunkline_without_creating_or_delivering_a_ticket(
    link_profile_context: tuple[FakeChannelTentacle, MagicMock, FastMCP],
    channel_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel, scope, server = link_profile_context
    assert scope.conversation_address is not None
    assert scope.user_profile is not None
    trunkline = FastapiTentacle(
        channel_id,
        channel.octomate,
        config=FastapiChannelConfig(agents=["inkling"]),
        managers=channel.octomate.managers,
    )
    scope.channels = {channel_id: trunkline}
    scope.conversation_address = replace(
        scope.conversation_address, channel_tentacle_id=channel_id
    )
    scope.user_profile = scope.user_profile.model_copy(
        update={"channel_tentacle_id": channel_id}
    )
    start = AsyncMock()
    deliver_to = AsyncMock()
    present = AsyncMock()
    monkeypatch.setattr(channel.octomate.users, "start_link_profile", start)
    monkeypatch.setattr(trunkline.feelers.oauth, "deliver_to", deliver_to)
    monkeypatch.setattr(trunkline.feelers.oauth, "present", present)

    async with Client(server) as client:
        with pytest.raises(
            ToolError, match="Trunkline already uses your signed-in Octomate identity"
        ):
            await client.call_tool(LINK_PROFILE_TOOL, {})

    start.assert_not_awaited()
    deliver_to.assert_not_awaited()
    present.assert_not_awaited()
    async with async_session() as session:
        assert await session.list(LinkProfileSession) == []


async def test_no_private_surface_refuses_without_creating_a_ticket(
    link_profile_context: tuple[FakeChannelTentacle, MagicMock, FastMCP],
) -> None:
    channel, scope, server = link_profile_context
    assert scope.conversation_address is not None
    scope.conversation_address = replace(
        scope.conversation_address, shared=True, chat_type="group", chat_id="C1"
    )
    channel.recording_ink.dm_opens = False
    async with Client(server) as client:
        with pytest.raises(ToolError, match="no private surface"):
            await client.call_tool(LINK_PROFILE_TOOL, {})
    assert channel.opened_dms == ["U1"]
    assert channel.sent == []
    async with async_session() as session:
        assert await session.list(LinkProfileSession) == []


async def test_failed_private_delivery_is_a_tool_error(
    link_profile_context: tuple[FakeChannelTentacle, MagicMock, FastMCP],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel, _scope, server = link_profile_context
    send = AsyncMock(return_value=None)
    monkeypatch.setattr(channel.recording_ink, "send_message", send)
    async with Client(server) as client:
        with pytest.raises(ToolError, match="could not deliver") as refused:
            await client.call_tool(LINK_PROFILE_TOOL, {})
    send.assert_awaited_once()
    assert channel.sent == []
    assert "link-profile=" not in str(refused.value)


async def test_bind_command_is_ordinary_agent_input(
    in_memory_engine: AsyncEngine,
) -> None:
    app = link_profile_app()
    channel = FakeChannelTentacle(octomate=app)
    await a_user("linked", profiles={channel.id: "U1"})

    await channel.ingest(
        {
            "message_id": "link-1",
            "user_id": "U1",
            "chat_id": "D1",
            "chat_type": "dm",
            "segments": [TextSegment(data={"text": "/bind"})],
        }
    )

    [signal] = app.kicks
    assert isinstance(signal, DrivenAwakeSignal)
    assert signal.messages[-1].segments == [TextSegment(data={"text": "/bind"})]
    assert channel.sent == []
    async with async_session() as session:
        assert await session.list(LinkProfileSession) == []
