from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import httpx2
import opendal
import pytest
from pydantic import ByteSize, SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import DiscordChannelConfig
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.events import MessageEvent
from octomate.schemas.segments import FileData, FileSegment, StoredFileData, TextSegment
from octomate.schemas.thread import ThreadMessage
from octomate.tentacles.channel import AttachmentReader
from tentacles.discord import DiscordInk, DiscordTentacle
from tentacles.discord.schema import DiscordOutboundMessage
from tests.channels.discord.fakes import (
    a_client_user,
    a_dm_channel,
    a_forum_channel,
    a_guild,
    a_message,
    a_text_channel,
    a_thread,
    a_user,
)
from tests.support.users import a_user as a_registered_user


@pytest.fixture
def client() -> discord.Client:
    return discord.Client(intents=discord.Intents.none())


@pytest.mark.parametrize("cached", [True, False])
async def test_group_name_uses_cached_or_fetched_channel(
    client: discord.Client,
    monkeypatch: pytest.MonkeyPatch,
    cached: bool,
) -> None:
    channel = a_text_channel()
    fetch = AsyncMock(return_value=channel)
    monkeypatch.setattr(
        client, "get_channel", Mock(return_value=channel if cached else None)
    )
    monkeypatch.setattr(client, "fetch_channel", fetch)

    assert await DiscordInk(client).get_group_name(str(channel.id)) == "general"
    if cached:
        fetch.assert_not_awaited()
    else:
        fetch.assert_awaited_once_with(channel.id)


@dataclass(frozen=True)
class SendCall:
    destination_id: int
    content: str | None
    allowed_mentions: discord.AllowedMentions
    reference: discord.PartialMessage | None
    mention_author: bool
    view: discord.ui.View | discord.ui.LayoutView | None


def mentioned_user_ids(mentions: discord.AllowedMentions) -> list[int]:
    users = mentions.users
    assert not isinstance(users, bool)
    return [user.id for user in users]


@pytest.mark.parametrize(
    ("channel", "chat_type"),
    [
        (a_dm_channel(300), "dm"),
        (a_text_channel(400), "group"),
    ],
)
async def test_send_uses_chat_id_outside_threads(
    client: discord.Client,
    monkeypatch: pytest.MonkeyPatch,
    channel: discord.DMChannel | discord.TextChannel,
    chat_type: str,
) -> None:
    requested_channels: list[int] = []
    destinations: list[int] = []

    def get_channel(
        channel_id: int,
    ) -> discord.DMChannel | discord.TextChannel | None:
        requested_channels.append(channel_id)
        return channel if channel_id == channel.id else None

    async def send(
        destination: discord.DMChannel | discord.TextChannel,
        content: str | None = None,
        *,
        allowed_mentions: discord.AllowedMentions,
        mention_author: bool = True,
    ) -> discord.Message:
        destinations.append(destination.id)
        assert content == "hello"
        assert allowed_mentions.everyone is False
        assert mention_author is False
        return a_message(destination, message_id=800)

    monkeypatch.setattr(client, "get_channel", get_channel)
    monkeypatch.setattr(type(channel), "send", send)

    message_id = await DiscordInk(client).send_message(
        str(channel.id),
        chat_type,
        [DiscordOutboundMessage(content="hello")],
        channel_thread_id="999",
    )

    assert message_id == "800"
    assert requested_channels == [channel.id]
    assert destinations == [channel.id]


async def test_send_targets_thread_replies_once(
    client: discord.Client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    thread = a_thread(500, parent_id=400)
    thread._state = client._connection
    requested_channels: list[int] = []
    calls: list[SendCall] = []

    def get_channel(channel_id: int) -> discord.Thread | None:
        requested_channels.append(channel_id)
        return thread if channel_id == thread.id else None

    async def send(
        destination: discord.Thread,
        content: str | None = None,
        *,
        allowed_mentions: discord.AllowedMentions,
        reference: discord.PartialMessage | None = None,
        mention_author: bool = True,
        view: discord.ui.View | discord.ui.LayoutView | None = None,
    ) -> discord.Message:
        calls.append(
            SendCall(
                destination_id=destination.id,
                content=content,
                allowed_mentions=allowed_mentions,
                reference=reference,
                mention_author=mention_author,
                view=view,
            )
        )
        return a_message(destination, message_id=800 + len(calls))

    monkeypatch.setattr(client, "get_channel", get_channel)
    monkeypatch.setattr(discord.Thread, "send", send)
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="Continue", url="https://example.com"))
    messages = [
        DiscordOutboundMessage(
            content="first <@42>",
            mentioned_user_ids=("42",),
            view=view,
        ),
        DiscordOutboundMessage(content="second <@900>"),
    ]

    message_id = await DiscordInk(client).send_message(
        "400",
        "thread",
        messages,
        channel_thread_id="500",
        reply_to="700",
        reply_in_thread=True,
    )

    assert message_id == "801"
    assert requested_channels == [500]
    assert [call.destination_id for call in calls] == [500, 500]
    assert calls[0].reference is not None
    assert calls[0].reference.id == 700
    assert calls[0].reference.channel is thread
    assert calls[1].reference is None
    assert calls[0].view is view
    assert calls[1].view is None
    assert mentioned_user_ids(calls[0].allowed_mentions) == [42]
    assert mentioned_user_ids(calls[1].allowed_mentions) == []
    for call in calls:
        assert call.allowed_mentions.everyone is False
        assert call.allowed_mentions.roles is False
        assert call.allowed_mentions.replied_user is False
        assert call.mention_author is False


async def test_send_layout_view_without_message_content(
    client: discord.Client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = a_text_channel(400)
    layout = discord.ui.LayoutView(timeout=None)
    layout.add_item(discord.ui.Container(discord.ui.TextDisplay("Question")))
    sent_content: list[str | None] = []

    async def send(
        destination: discord.TextChannel,
        content: str | None = None,
        *,
        allowed_mentions: discord.AllowedMentions,
        mention_author: bool = True,
        view: discord.ui.LayoutView,
    ) -> discord.Message:
        assert destination is channel
        assert allowed_mentions.everyone is False
        assert mention_author is False
        assert view is layout
        sent_content.append(content)
        return a_message(destination, message_id=800)

    monkeypatch.setattr(client, "get_channel", lambda channel_id: channel)
    monkeypatch.setattr(discord.TextChannel, "send", send)

    message_id = await DiscordInk(client).send_message(
        str(channel.id),
        "group",
        [DiscordOutboundMessage(view=layout)],
        channel_thread_id=str(channel.id),
    )

    assert message_id == "800"
    assert sent_content == [None]


async def test_send_propagates_reply_failure(
    client: discord.Client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = a_text_channel()
    channel._state = client._connection
    calls = 0

    async def fail_send(
        destination: discord.TextChannel,
        content: str | None = None,
        *,
        allowed_mentions: discord.AllowedMentions,
        reference: discord.PartialMessage | None = None,
        mention_author: bool = True,
    ) -> discord.Message:
        nonlocal calls
        calls += 1
        assert destination is channel
        assert content == "reply"
        assert allowed_mentions.replied_user is False
        assert reference is not None
        assert mention_author is False
        raise RuntimeError("unknown reply")

    monkeypatch.setattr(client, "get_channel", lambda channel_id: channel)
    monkeypatch.setattr(discord.TextChannel, "send", fail_send)

    with pytest.raises(RuntimeError, match="unknown reply"):
        await DiscordInk(client).send_message(
            str(channel.id),
            "group",
            [DiscordOutboundMessage(content="reply")],
            channel_thread_id=str(channel.id),
            reply_to="700",
        )

    assert calls == 1


async def test_channel_resolution_uses_cache_then_fetch_and_propagates_missing(
    client: discord.Client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cached = a_dm_channel(300)
    fetched = a_text_channel(400)
    fetches: list[int] = []

    def get_channel(channel_id: int) -> discord.DMChannel | None:
        return cached if channel_id == cached.id else None

    async def fetch_channel(channel_id: int) -> discord.TextChannel:
        fetches.append(channel_id)
        if channel_id == fetched.id:
            return fetched
        raise LookupError(channel_id)

    monkeypatch.setattr(client, "get_channel", get_channel)
    monkeypatch.setattr(client, "fetch_channel", fetch_channel)
    ink = DiscordInk(client)

    assert await ink.resolve_messageable("300") is cached
    assert await ink.resolve_messageable("400") is fetched
    with pytest.raises(LookupError):
        await ink.resolve_messageable("999")
    assert fetches == [400, 999]


async def test_identity_user_lookup_dm_open_and_standalone_upload(
    client: discord.Client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = a_client_user()
    client._connection.user = bot
    cached = a_user(100, name="Cached")
    fetched = a_user(101, name="Fetched")
    fetches: list[int] = []
    opened_for: list[int] = []

    def get_user(user_id: int) -> discord.User | None:
        return cached if user_id == cached.id else None

    async def fetch_user(user_id: int) -> discord.User:
        fetches.append(user_id)
        return fetched

    async def create_dm(user: discord.User) -> discord.DMChannel:
        opened_for.append(user.id)
        return a_dm_channel(301)

    monkeypatch.setattr(client, "get_user", get_user)
    monkeypatch.setattr(client, "fetch_user", fetch_user)
    monkeypatch.setattr(client, "create_dm", create_dm)
    ink = DiscordInk(client)

    assert (await ink.inspect()).channel_user_id == "42"
    assert (await ink.get_user_profile("100")).name == "Cached"
    assert (await ink.get_user_profile("101")).name == "Fetched"
    assert await ink.open_dm("101") == "301"
    assert await ink.open_dm("") is None
    assert await ink.upload_media(b"image") is None
    assert fetches == [101, 101]
    assert opened_for == [101]


@pytest.fixture
def cdn() -> dict[str, httpx2.Response]:
    return {}


@pytest.fixture
async def download_channel(cdn: dict[str, httpx2.Response]) -> DiscordTentacle:
    config = DiscordChannelConfig(
        bot_token=SecretStr("discord-test"), agents=["inkling"]
    )
    host = Octomate()
    channel = DiscordTentacle(
        "discord-main", host, config=config, managers=host.managers
    )
    await channel.ink.http.aclose()
    channel.ink.http = httpx2.AsyncClient(
        transport=httpx2.MockTransport(lambda request: cdn[str(request.url)])
    )
    return channel


async def test_download_image_file_preserves_mime_and_closes_http(
    download_channel: DiscordTentacle, cdn: dict[str, httpx2.Response]
) -> None:
    url = "https://cdn.discordapp.com/signed/image.png?x=1"
    cdn[url] = httpx2.Response(
        200, content=b"image", headers={"content-type": "image/png"}
    )
    file = FileData(file=url, name="diagram.png")
    reader = AttachmentReader(
        ink=download_channel.ink, message_id="700", max_file_size=5
    )
    async with download_channel.ink, reader.open(file) as image:
        assert image is not None
        assert await image.read() == b"image"
        assert image.filename == "diagram.png"
        assert image.content_type == "image/png"
    assert download_channel.ink.http.is_closed


@pytest.mark.parametrize(
    "url",
    [
        "/attachments/file",
        "http://cdn.discordapp.com/file",
        "https://cdn.discordapp.com.example.org/file",
        "https://cdn.discordapp.com:8443/file",
        "https://user@cdn.discordapp.com/file",
    ],
)
async def test_discord_rejects_untrusted_downloads_before_sending(
    download_channel: DiscordTentacle, url: str
) -> None:
    reader = AttachmentReader(
        ink=download_channel.ink, message_id="700", max_file_size=5
    )
    async with download_channel.ink:
        with pytest.raises(httpx2.InvalidURL):
            async with reader.open(FileData(file=url)):
                pytest.fail("unexpected download")


@pytest.mark.parametrize(
    ("status", "headers"),
    [
        (403, {}),
        (302, {"Location": "/other"}),
        (307, {"Location": "https://example.org/file"}),
    ],
)
async def test_failed_download_closes_response_without_reading_body(
    download_channel: DiscordTentacle,
    cdn: dict[str, httpx2.Response],
    status: int,
    headers: dict[str, str],
) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        yield b"forbidden"

    url = "https://cdn.discordapp.com/expired"
    cdn[url] = httpx2.Response(status, headers=headers, content=chunks())
    download_channel.ink.http.follow_redirects = True
    reader = AttachmentReader(
        ink=download_channel.ink, message_id="700", max_file_size=5
    )
    async with download_channel.ink:
        with pytest.raises(httpx2.HTTPStatusError):
            async with reader.open(FileData(file=url)):
                pytest.fail("unexpected upload")
    assert cdn[url].is_closed
    assert not cdn[url].is_stream_consumed


@dataclass
class RecordingTyping:
    entered: bool = False
    exited: bool = False

    async def __aenter__(self) -> None:
        self.entered = True

    async def __aexit__(self, *exc: object) -> None:
        self.exited = True


async def test_edit_and_typing_use_the_resolved_destination(
    client: discord.Client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = a_text_channel()
    channel._state = client._connection
    edits: list[tuple[int, str | None, discord.AllowedMentions]] = []
    views: list[discord.ui.View | discord.ui.LayoutView] = []
    typing = RecordingTyping()
    deleted: list[int] = []

    async def delete(message: discord.PartialMessage) -> None:
        deleted.append(message.id)

    async def edit(
        message: discord.PartialMessage,
        *,
        content: str | None,
        view: discord.ui.View | discord.ui.LayoutView,
        allowed_mentions: discord.AllowedMentions,
    ) -> discord.Message:
        edits.append((message.id, content, allowed_mentions))
        views.append(view)
        return a_message(channel, message_id=message.id)

    monkeypatch.setattr(client, "get_channel", lambda channel_id: channel)
    monkeypatch.setattr(discord.PartialMessage, "edit", edit)
    monkeypatch.setattr(discord.PartialMessage, "delete", delete)
    monkeypatch.setattr(discord.TextChannel, "typing", lambda destination: typing)
    ink = DiscordInk(client)

    message_id = await ink.edit_message(
        str(channel.id),
        "700",
        "edited <@42>",
        mentioned_user_ids=("42",),
    )
    async with ink.typing(str(channel.id)):
        await asyncio.sleep(0)
        assert typing.entered

    assert message_id == "700"
    assert len(edits) == 1
    assert mentioned_user_ids(edits[0][2]) == [42]
    assert views[0] is discord.utils.MISSING
    assert typing.exited
    await ink.delete_message(str(channel.id), "700")
    assert deleted == [700]

    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.TextDisplay("Answers submitted"))
    await ink.edit_message(str(channel.id), "701", None, view=view)
    assert edits[-1][:2] == (701, None)
    assert mentioned_user_ids(edits[-1][2]) == []
    assert views[-1] is view


async def test_typing_request_does_not_block_agent_start_and_is_cancelled_on_exit(
    client: discord.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()
    channel = a_text_channel()

    class SlowTyping:
        async def __aenter__(self) -> None:
            started.set()
            try:
                await asyncio.Future[None]()
            finally:
                cancelled.set()

        async def __aexit__(self, *_exc: BaseException | None) -> None:
            return None

    monkeypatch.setattr(client, "get_channel", lambda channel_id: channel)
    monkeypatch.setattr(discord.TextChannel, "typing", lambda destination: SlowTyping())
    ink = DiscordInk(client)
    try:
        async with asyncio.timeout(1), ink.typing(str(channel.id)):
            await started.wait()
            assert not cancelled.is_set()
        assert cancelled.is_set()
    finally:
        await ink.__aexit__()


async def test_open_thread_posts_safe_hint_and_bounds_the_name(
    client: discord.Client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = a_text_channel()
    sent_hints: list[tuple[str | None, discord.AllowedMentions, bool]] = []
    thread_names: list[str] = []

    async def send(
        destination: discord.TextChannel,
        content: str | None = None,
        *,
        allowed_mentions: discord.AllowedMentions,
        mention_author: bool = True,
    ) -> discord.Message:
        assert destination is channel
        sent_hints.append((content, allowed_mentions, mention_author))
        return a_message(channel, message_id=700)

    async def create_thread(
        message: discord.Message,
        *,
        name: str,
    ) -> discord.Thread:
        assert message.id == 700
        thread_names.append(name)
        return a_thread(500, parent_id=channel.id, guild=channel.guild)

    monkeypatch.setattr(client, "get_channel", lambda channel_id: channel)
    monkeypatch.setattr(discord.TextChannel, "send", send)
    monkeypatch.setattr(discord.Message, "create_thread", create_thread)
    hint = f"# **Plan** {'word ' * 30}<@42>"

    thread_id = await DiscordInk(client).open_thread(str(channel.id), hint)

    assert thread_id == "500"
    assert sent_hints[0][0] == hint
    assert mentioned_user_ids(sent_hints[0][1]) == []
    assert sent_hints[0][1].everyone is False
    assert sent_hints[0][2] is False
    assert len(thread_names[0]) == 100
    assert not thread_names[0].startswith("#")
    assert "**" not in thread_names[0]


async def test_open_thread_attaches_to_the_human_message_without_sending_a_hint(
    client: discord.Client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = a_text_channel()
    channel._state = client._connection
    send = AsyncMock()
    created: list[int] = []

    async def create_thread(
        message: discord.PartialMessage, *, name: str
    ) -> discord.Thread:
        created.append(message.id)
        assert name == "User's request"
        return a_thread(500, parent_id=channel.id, guild=channel.guild)

    monkeypatch.setattr(client, "get_channel", lambda channel_id: channel)
    monkeypatch.setattr(discord.TextChannel, "send", send)
    monkeypatch.setattr(discord.PartialMessage, "create_thread", create_thread)
    root = ThreadMessage(
        thread_id=uuid7(),
        sender_id=uuid7(),
        direction="inbound",
        actor_kind="human",
        platform_message_id="700",
    )
    thread_id = await DiscordInk(client).open_thread(
        str(channel.id), "User's request", root_message=root
    )
    assert thread_id == "500"
    assert created == [700]
    send.assert_not_awaited()


async def test_open_thread_rejects_a_dm(
    client: discord.Client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = a_dm_channel()
    monkeypatch.setattr(client, "get_channel", lambda channel_id: channel)

    with pytest.raises(TypeError, match="cannot hold a thread"):
        await DiscordInk(client).open_thread(str(channel.id), "hint")


@pytest.mark.parametrize("bot_opens_private", [True, False])
async def test_a_private_thread_holds_only_the_requester_and_the_bot(
    client: discord.Client, monkeypatch: pytest.MonkeyPatch, bot_opens_private: bool
) -> None:
    channel = a_text_channel()
    thread = a_thread(501, parent_id=channel.id, guild=channel.guild, private=True)
    created: list[tuple[str, discord.ChannelType, bool]] = []
    added: list[int] = []
    sent: list[str | None] = []

    async def create_thread(
        destination: discord.TextChannel,
        *,
        name: str,
        type: discord.ChannelType,
        invitable: bool,
    ) -> discord.Thread:
        created.append((name, type, invitable))
        return thread

    async def add_user(self: discord.Thread, user: discord.abc.Snowflake) -> None:
        added.append(user.id)

    async def send(
        self: discord.Thread,
        content: str | None = None,
        *,
        allowed_mentions: discord.AllowedMentions,
    ) -> discord.Message:
        sent.append(content)
        return a_message(thread)

    monkeypatch.setattr(client, "get_channel", lambda channel_id: channel)
    monkeypatch.setattr(discord.Guild, "me", property(lambda self: Mock()))
    monkeypatch.setattr(
        discord.Guild, "fetch_member", AsyncMock(return_value=Mock(spec=discord.Member))
    )
    monkeypatch.setattr(
        discord.TextChannel,
        "permissions_for",
        lambda self, who: discord.Permissions(
            view_channel=True,
            send_messages=True,
            create_private_threads=bot_opens_private,
            send_messages_in_threads=True,
        ),
    )
    monkeypatch.setattr(discord.TextChannel, "create_thread", create_thread)
    monkeypatch.setattr(discord.Thread, "add_user", add_user)
    monkeypatch.setattr(discord.Thread, "send", send)
    ink = DiscordInk(client)

    if not bot_opens_private:
        with pytest.raises(ValueError, match="cannot start a private thread"):
            await ink.open_thread("400", "Continue here", user_id="100", private=True)
        assert created == []
        return
    thread_id = await ink.open_thread(
        "400", "Continue here", user_id="100", private=True
    )

    assert thread_id == "501"
    assert created == [("Continue here", discord.ChannelType.private_thread, False)]
    assert added == [100]
    assert sent == ["Continue here"]


async def test_a_forum_takes_a_post_that_opens_with_the_hint(
    client: discord.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    forum = a_forum_channel()
    posts: list[tuple[str, str | None]] = []

    async def create_thread(
        destination: discord.ForumChannel,
        *,
        name: str,
        content: str | None = None,
        allowed_mentions: discord.AllowedMentions,
    ) -> SimpleNamespace:
        posts.append((name, content))
        return SimpleNamespace(thread=a_thread(502, parent_id=forum.id))

    monkeypatch.setattr(client, "get_channel", lambda channel_id: forum)
    monkeypatch.setattr(discord.ForumChannel, "create_thread", create_thread)

    thread_id = await DiscordInk(client).open_thread(str(forum.id), "Continue here")

    assert thread_id == "502"
    assert posts == [("Continue here", "Continue here")]


REQUESTER = ChannelAddress("discord", "dm", "", "100")


@dataclass
class Servers:
    """The memberships a listing looked up, and what either side is held to in a
    channel; one left out may do everything a thread needs."""

    fetched: list[int] = field(default_factory=list)
    requester: dict[int, discord.Permissions] = field(default_factory=dict)
    bot: dict[int, discord.Permissions] = field(default_factory=dict)


def a_server(guild_id: int, name: str, channels: dict[int, str]) -> discord.Guild:
    guild = a_guild(guild_id)
    guild.name = name
    guild._channels = {}
    for position, (channel_id, channel_name) in enumerate(channels.items()):
        channel = a_text_channel(channel_id, guild=guild)
        channel.name = channel_name
        channel.position = position
        guild._channels[channel_id] = channel
    return guild


@pytest.fixture
def servers(client: discord.Client, monkeypatch: pytest.MonkeyPatch) -> Servers:
    """Three servers the bot is in; the requester belongs to the first two."""
    guilds = {
        200: a_server(200, "Development", {400: "planning", 401: "general"}),
        201: a_server(201, "Community", {402: "general", 403: "random", 405: "staff"}),
        202: a_server(202, "Elsewhere", {404: "general"}),
    }
    record = Servers()
    member = Mock(spec=discord.Member)

    async def fetch_member(guild: discord.Guild, user_id: int) -> Mock:
        record.fetched.append(guild.id)
        if guild.id == 202:
            raise discord.NotFound(
                Mock(status=404, reason="Not Found"), "Unknown Member"
            )
        return member

    def permissions(
        channel: discord.TextChannel, who: discord.Member
    ) -> discord.Permissions:
        held = record.requester if who is member else record.bot
        return held.get(
            channel.id,
            discord.Permissions(
                view_channel=True,
                send_messages=True,
                create_public_threads=True,
                send_messages_in_threads=True,
            ),
        )

    monkeypatch.setattr(
        discord.Client, "guilds", property(lambda self: list(guilds.values()))
    )
    monkeypatch.setattr(client, "get_guild", guilds.get)
    monkeypatch.setattr(discord.Guild, "me", property(lambda self: Mock()))
    monkeypatch.setattr(discord.Guild, "get_member", lambda self, user_id: None)
    monkeypatch.setattr(discord.Guild, "fetch_member", fetch_member)
    monkeypatch.setattr(discord.TextChannel, "permissions_for", permissions)
    return record


async def test_the_top_level_lists_the_servers_the_requester_shares(
    client: discord.Client, servers: Servers
) -> None:
    ink = DiscordInk(client)

    listed = await ink.list_addresses(REQUESTER)

    assert [one.metadata for one in listed] == [
        {"name": "Development", "inside": "200"},
        {"name": "Community", "inside": "201"},
    ]
    assert sorted(servers.fetched) == [200, 201, 202]
    # A server is a place to open, never one a thread can land in.
    with pytest.raises(ValueError, match="text or forum channel"):
        await ink.prepare_address(listed[0])


async def test_a_server_lists_what_the_requester_sees_and_bars_what_cannot_be_used(
    client: discord.Client, servers: Servers
) -> None:
    servers.requester[403] = discord.Permissions.none()
    servers.bot[405] = discord.Permissions.none()

    listed = await DiscordInk(client).list_addresses(REQUESTER, "201")

    assert listed == [
        ChannelAddress("discord", "group", "402", "100", shared=True),
        ChannelAddress("discord", "group", "405", "100", shared=True),
    ]
    assert [one.metadata for one in listed] == [
        {"name": "general", "server": "Community"},
        {
            "name": "staff",
            "server": "Community",
            "barred": "The bot cannot see this channel.",
        },
    ]
    # Opening one server looks membership up there and nowhere else.
    assert servers.fetched == [201]


@pytest.mark.parametrize(
    ("side", "allowed", "barred"),
    [
        ("requester", discord.Permissions(view_channel=True), "You cannot post"),
        ("bot", discord.Permissions(send_messages=True), "The bot cannot see"),
        (
            "bot",
            discord.Permissions(view_channel=True, send_messages=True),
            "The bot cannot start a thread",
        ),
    ],
)
async def test_a_barred_channel_says_which_side_cannot_use_it(
    client: discord.Client,
    servers: Servers,
    side: str,
    allowed: discord.Permissions,
    barred: str,
) -> None:
    getattr(servers, side)[402] = allowed

    listed = await DiscordInk(client).list_addresses(REQUESTER, "201")

    assert barred in listed[0].metadata.get("barred", "")


async def test_a_private_listing_offers_private_threads_and_public_forum_posts(
    client: discord.Client, servers: Servers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A private conversation lands in a private thread wherever the bot can open
    one; a forum's post is public whatever was asked, and says so."""
    guild = client.get_guild(201)
    assert guild is not None
    forum = a_forum_channel(406, guild=guild)
    forum.name = "ideas"
    forum.position = 3
    guild._channels[406] = forum
    monkeypatch.setattr(
        discord.ForumChannel, "permissions_for", discord.TextChannel.permissions_for
    )
    monkeypatch.setattr(
        client, "get_channel", lambda channel_id: guild._channels.get(channel_id)
    )
    servers.bot[402] = discord.Permissions(
        view_channel=True,
        send_messages=True,
        create_private_threads=True,
        send_messages_in_threads=True,
    )
    ink = DiscordInk(client)

    listed = await ink.list_addresses(REQUESTER, "201", private=True)

    assert [
        (one.chat_id, one.shared, one.metadata.get("barred")) for one in listed
    ] == [
        ("402", False, None),
        ("403", False, "The bot cannot start a private thread here."),
        ("405", False, "The bot cannot start a private thread here."),
        ("406", True, None),
    ]
    assert not (await ink.prepare_address(listed[0], private=True)).shared
    assert (await ink.prepare_address(listed[3], private=True)).shared
    with pytest.raises(ValueError, match="cannot start a private thread"):
        await ink.prepare_address(listed[1], private=True)


@pytest.mark.parametrize("inside", ["202", "999", "general"])
async def test_a_server_the_requester_does_not_share_is_refused(
    client: discord.Client, servers: Servers, inside: str
) -> None:
    with pytest.raises(ValueError, match="do not share"):
        await DiscordInk(client).list_addresses(REQUESTER, inside)


async def test_discord_stops_reading_only_the_oversized_attachment(
    download_channel: DiscordTentacle,
    cdn: dict[str, httpx2.Response],
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    channel = download_channel
    user = await a_registered_user("alice", profiles={channel.id: "100"})
    channel.managers.files.config.max_file_size = ByteSize(3)
    channel.managers.files.storage = opendal.AsyncOperator("fs", root=str(tmp_path))

    async def chunks(oversized: bool) -> AsyncIterator[bytes]:
        yield b"ab"
        yield b"cd" if oversized else b"c"
        if oversized:
            pytest.fail("read past the chunk that exceeded the limit")

    event = MessageEvent(
        user_id="100",
        segments=[TextSegment(data={"text": "read this"})],
    )
    for name in ("big", "small"):
        url = f"https://cdn.discordapp.com/{name}"
        cdn[url] = httpx2.Response(
            200,
            content=chunks(name == "big"),
            headers={"content-length": "1", "content-type": "application/pdf"},
        )
        event.segments.append(
            FileSegment(data=FileData(file=url, name=f"{name}.pdf", size=1))
        )

    async with channel.ink:
        await channel.submerge(event, addressed=True, required_owner=None)
    assert all(response.is_closed for response in cdn.values())
    text, kept = event.segments
    assert isinstance(text, TextSegment)
    assert text.data["text"] == "read this"
    assert "annotations" in text.data
    assert text.data["annotations"].references[0].path == "big.pdf"
    assert isinstance(kept, FileSegment)
    assert isinstance(kept.data, StoredFileData)
    stored = await channel.managers.files.get(kept.data.file_id, owner_id=user.id)
    assert stored.name == "small.pdf"
    assert stored.media_type == "application/octet-stream"
    assert await channel.managers.files.read(stored.id, owner_id=user.id) == b"abc"
