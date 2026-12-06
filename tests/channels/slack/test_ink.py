"""SlackInk transport behavior over a fake web client."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import cast
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_chat_stream import AsyncChatStream
from slack_sdk.web.async_client import AsyncWebClient

from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.segments import FileData, FileSegment
from octomate.tentacles.slack.ink import SLACK_MARKDOWN_TEXT_LIMIT, SlackInk
from octomate.tentacles.slack.schema import SlackOutboundMessage
from tests.channels.slack.fakes import FakeSlackClient


@pytest.mark.parametrize("status", ["Thinking…", ""])
async def test_assistant_status_uses_json_including_an_empty_clear(
    status: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ink = SlackInk(SecretStr("test"))
    call = AsyncMock()
    monkeypatch.setattr(ink.client, "api_call", call)

    await ink.set_assistant_status("D1", "1710000000.000100", status)

    call.assert_awaited_once_with(
        "assistant.threads.setStatus",
        json={"channel_id": "D1", "thread_ts": "1710000000.000100", "status": status},
    )


async def test_group_name_reads_the_channel_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ink = SlackInk(SecretStr("test"))
    lookup = AsyncMock(return_value={"channel": {"name": "general"}})
    monkeypatch.setattr(ink.client, "conversations_info", lookup)

    assert await ink.get_group_name("C1") == "general"
    lookup.assert_awaited_once_with(channel="C1")


async def test_slack_ink_uses_external_destination_as_thread_only_on_threads() -> None:
    client = FakeSlackClient()
    ink = object.__new__(SlackInk)
    ink.client = cast(AsyncWebClient, client)
    message = SlackOutboundMessage(text="hello")

    group_id = await ink.send_message("C1", "group", [message], channel_thread_id="C1")
    thread_id = await ink.send_message(
        "C1", "thread", [message], channel_thread_id="1710000000.000100"
    )

    assert group_id == "message-1"
    assert thread_id == "message-2"
    assert client.messages == [
        {"channel": "C1", "text": "hello"},
        {
            "channel": "C1",
            "text": "hello",
            "thread_ts": "1710000000.000100",
        },
    ]


async def test_slack_ink_uploads_long_markdown_instead_of_truncating() -> None:
    client = FakeSlackClient()
    ink = object.__new__(SlackInk)
    ink.client = cast(AsyncWebClient, client)

    content = "x" * (SLACK_MARKDOWN_TEXT_LIMIT + 1)
    result = await ink.stream_markdown("C1", "1710000000.000100", content)

    assert result == "https://slack/files/1"
    assert client.streams == []
    assert client.uploads[0]["channel"] == "C1"
    assert client.uploads[0]["thread_ts"] == "1710000000.000100"
    assert client.uploads[0]["content"] == content


async def test_slack_ink_flushes_each_stream_append() -> None:
    class FakeSlackStream:
        def __init__(self) -> None:
            self.appends: list[dict[str, str | tuple[()]]] = []

        async def append(
            self,
            *,
            markdown_text: str,
            chunks: tuple[()] = (),
        ) -> None:
            self.appends.append({"markdown_text": markdown_text, "chunks": chunks})

    ink = object.__new__(SlackInk)
    stream = FakeSlackStream()

    await ink.append_stream(cast(AsyncChatStream, stream), "hello")

    assert stream.appends == [{"markdown_text": "hello", "chunks": ()}]


class ListingSlackClient:
    """`users.conversations` for the bot and for one user, a page at a time."""

    def __init__(self, bot: list[list[str]], user: list[list[str]]) -> None:
        self.pages = {None: bot, "alice": user}

    async def users_conversations(
        self, *, user: str | None = None, **kwargs: str | int | bool
    ) -> AsyncGenerator[dict[str, list[dict[str, str]]]]:
        async def pages() -> AsyncGenerator[dict[str, list[dict[str, str]]]]:
            for page in self.pages[user]:
                yield {"channels": [{"id": one, "name": one.lower()} for one in page]}

        return pages()


async def test_slack_lists_and_accepts_only_channels_the_bot_and_user_share() -> None:
    ink = object.__new__(SlackInk)
    ink.client = cast(
        AsyncWebClient,
        ListingSlackClient(bot=[["C1", "C2"], ["C3"]], user=[["C3"], ["C1", "C4"]]),
    )
    dm = ChannelAddress("slack", "dm", "", "alice")

    listed = await ink.list_addresses(dm)

    assert listed == [
        ChannelAddress("slack", "group", "C1", "alice", shared=True),
        ChannelAddress("slack", "group", "C3", "alice", shared=True),
    ]
    assert [one.metadata for one in listed] == [{"name": "c1"}, {"name": "c3"}]
    # The address is the client's to send, so who can read it is not its to say,
    # and a private conversation lands in a channel's thread just as publicly.
    claimed = ChannelAddress("slack", "group", "C3", "alice")
    assert (await ink.prepare_address(claimed, private=True)).shared
    for elsewhere in ("C2", "C4"):
        with pytest.raises(ValueError, match="not both in"):
            await ink.prepare_address(
                ChannelAddress("slack", "group", elsewhere, "alice")
            )
    with pytest.raises(ValueError, match="nothing to open"):
        await ink.list_addresses(dm, "C1")


async def test_slack_says_which_scope_a_refused_listing_needs() -> None:
    class RefusingSlackClient:
        async def users_conversations(self, **kwargs: str | int | bool) -> None:
            raise SlackApiError(
                "refused", {"error": "missing_scope", "needed": "channels:read"}
            )

    ink = object.__new__(SlackInk)
    ink.client = cast(AsyncWebClient, RefusingSlackClient())

    with pytest.raises(ValueError, match="missing_scope, needs channels:read"):
        await ink.list_addresses(ChannelAddress("slack", "dm", "", "alice"))


async def test_slack_ink_keeps_every_message_of_a_thread_send_in_the_thread() -> None:
    client = FakeSlackClient()
    ink = object.__new__(SlackInk)
    ink.client = cast(AsyncWebClient, client)
    messages = [SlackOutboundMessage(text="one"), SlackOutboundMessage(text="two")]

    await ink.send_message(
        "D1", "thread", messages, channel_thread_id="1710000000.000100"
    )

    assert [message.get("thread_ts") for message in client.messages] == [
        "1710000000.000100",
        "1710000000.000100",
    ]


async def test_slack_suggests_the_dm_a_dm_thread_sits_in() -> None:
    """A thread holds no thread, but its DM can hold a fresh one; a channel's thread
    offers nothing, as a conversation there is read by others."""
    ink = SlackInk(SecretStr("test"))
    dm = ChannelAddress("slack", "dm", "", "U1")
    in_dm = ChannelAddress("slack", "thread", "D1", "U1", "1710000000.000100")
    in_channel = ChannelAddress("slack", "thread", "C1", "U1", "1710000000.000100")

    assert await ink.suggest_addresses(dm, in_dm) == [dm]
    assert await ink.suggest_addresses(dm, in_channel) == []


@pytest.mark.parametrize("failed", [False, True])
async def test_download_file_retains_platform_metadata(
    monkeypatch: pytest.MonkeyPatch, failed: bool
) -> None:
    ink = SlackInk(SecretStr("test"))
    download = AsyncMock(return_value=None if failed else (b"pdf", "opaque"))
    monkeypatch.setattr(ink, "download_media", download)
    segment = FileSegment(
        data=FileData(
            file="https://files/private",
            name="report.pdf",
            media_type="application/pdf",
        )
    )
    assert isinstance(segment.data, FileData)
    if failed:
        with pytest.raises(ValueError, match="could not download"):
            await ink.download_file(segment.data, "message")
        return
    upload = await ink.download_file(segment.data, "message")
    try:
        assert await upload.read() == b"pdf"
        assert upload.filename == "report.pdf"
        assert upload.content_type == "application/pdf"
        download.assert_awaited_once_with("https://files/private")
    finally:
        await upload.close()
