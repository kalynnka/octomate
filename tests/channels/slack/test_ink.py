"""SlackInk transport behavior over a fake web client."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from functools import partial
from io import BytesIO
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, Mock

import httpx2
import opendal
import pytest
from PIL import Image
from pydantic import ByteSize, SecretStr
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_chat_stream import AsyncChatStream
from slack_sdk.web.async_client import AsyncWebClient
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.segments import FileData, FileSegment, StoredFileData
from octomate.tentacles.channel import AttachmentReader
from tentacles.slack.ink import SLACK_MARKDOWN_TEXT_LIMIT, SlackInk
from tentacles.slack.schema import SlackOutboundMessage
from tests.channels.slack.fakes import FakeSlackClient, FakeSlackInk, slack_channel
from tests.support.users import a_user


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


async def test_slack_unnamed_attachment_uses_url_path_without_query() -> None:
    channel = slack_channel(FakeSlackInk())
    event = await channel.chromo.sip(
        {
            "ts": "1710000000.000100",
            "user": "U1",
            "channel": "D1",
            "files": [
                {
                    "url_private": "https://files.slack.com/files-pri/report?token=private"
                }
            ],
        }
    )
    assert event is not None
    [segment] = event.segments
    assert isinstance(segment, FileSegment)
    assert isinstance(segment.data, FileData)
    assert segment.data.name == "report"
    assert segment.data.media_type == "application/octet-stream"


@pytest.mark.parametrize(
    "url",
    [
        "/files-pri/report",
        "http://files.slack.com/report",
        "https://files.slack.com.example.org/report",
        "https://files.slack.com:8443/report",
        "https://user@files.slack.com/report",
    ],
)
async def test_slack_rejects_untrusted_downloads_before_sending(url: str) -> None:
    ink = SlackInk(SecretStr("test"))
    transport = httpx2.MockTransport(lambda request: pytest.fail("unexpected request"))
    async with httpx2.AsyncClient(transport=transport) as ink.http:
        with pytest.raises(httpx2.InvalidURL):
            await ink.download_file(FileData(file=url), "message")


@pytest.mark.parametrize("location", ["/final", "https://example.org/final"])
async def test_slack_rejects_file_redirects_without_reading_the_body(
    location: str,
) -> None:
    ink = SlackInk(SecretStr("test"))
    reader = AttachmentReader(ink=ink, message_id="message", max_file_size=3)
    file = FileData(file="https://files.slack-gov.com/start")

    async def body() -> AsyncGenerator[bytes]:
        yield b"redirect"

    response = httpx2.Response(302, headers={"Location": location}, content=body())
    respond = Mock(return_value=response)
    transport = httpx2.MockTransport(respond)
    async with httpx2.AsyncClient(
        transport=transport, follow_redirects=True
    ) as ink.http:
        with pytest.raises(httpx2.HTTPStatusError):
            async with reader.open(file):
                pytest.fail("unexpected download")
    respond.assert_called_once()
    assert response.is_closed
    assert not response.is_stream_consumed


@pytest.mark.parametrize("result", ["valid", "oversized", "failed"])
async def test_download_file_retains_platform_metadata(
    monkeypatch: pytest.MonkeyPatch, result: str
) -> None:
    reader = AttachmentReader(
        ink=SlackInk(SecretStr("test")), message_id="message", max_file_size=3
    )
    file = FileData(
        file="https://files.slack.com/files-pri/opaque",
        name="report.pdf",
        media_type="application/pdf",
        size=1,
    )

    async def chunks() -> AsyncGenerator[bytes]:
        yield b"pdf"
        if result == "oversized":
            yield b"!"
            pytest.fail("read past the attachment limit")

    response = httpx2.Response(
        403 if result == "failed" else 200,
        content=chunks(),
        headers={"content-type": "application/octet-stream", "content-length": "1"},
    )
    transport = httpx2.MockTransport(lambda request: response)
    monkeypatch.setattr(
        httpx2, "AsyncClient", partial(httpx2.AsyncClient, transport=transport)
    )
    if result == "failed":
        with pytest.raises(httpx2.HTTPStatusError):
            async with reader.ink, reader.open(file):
                pytest.fail("unexpected upload")
    else:
        async with reader.ink, reader.open(file) as upload:
            if result == "oversized":
                assert upload is None
            else:
                assert upload is not None
                assert await upload.read() == b"pdf"
                assert upload.filename == "report.pdf"
                assert upload.content_type == "application/pdf"
    assert response.is_closed


@pytest.mark.parametrize(
    "preview",
    [
        "valid",
        "oversized",
        "expired",
        "unreadable",
        "external",
        "redirect",
        "interrupted",
    ],
)
@pytest.mark.parametrize("generate_thumbnails", [True, False])
async def test_slack_attachment_prefers_private_preview_and_falls_back_to_original(
    preview: str,
    generate_thumbnails: bool,
    tmp_path: Path,
    in_memory_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = slack_channel(FakeSlackInk())
    channel.ink = SlackInk(SecretStr("test"))
    files = channel.files
    files.storage = opendal.AsyncOperator("fs", root=str(tmp_path))
    user = await a_user("alice", profiles={channel.id: "U1"})
    original = BytesIO()
    Image.new("RGB", (160, 80), "red").save(original, "PNG")
    supplied = BytesIO()
    Image.new("RGB", (80, 40), "blue").save(supplied, "JPEG")
    url = "https://files.slack.com/files-pri/photo.png"
    thumb = "https://files.slack.com/files-tmb/photo.jpg"
    if preview == "external":
        thumb = "https://files.slack.com.example.org/photo.jpg"
    files.attachments.max_file_size = ByteSize(max(original.tell(), supplied.tell()))
    files.attachments.generate_thumbnails = generate_thumbnails

    async def chunks() -> AsyncGenerator[bytes]:
        if preview == "interrupted":
            yield b"partial"
            raise httpx2.ReadError("transfer interrupted")
        yield b"invalid" if preview == "unreadable" else supplied.getvalue()
        if preview == "oversized":
            yield b"x" * files.attachments.max_file_size
            pytest.fail("read past the preview limit")

    requests: list[str] = []
    thumbnail = httpx2.Response(403 if preview == "expired" else 200, content=chunks())
    if preview == "redirect":
        thumbnail = httpx2.Response(302, headers={"Location": "https://example.org/"})

    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.headers["Authorization"] == "Bearer test"
        requests.append(str(request.url))
        if str(request.url) == url:
            return httpx2.Response(200, content=original.getvalue())
        return thumbnail

    transport = httpx2.MockTransport(respond)
    client = Mock(wraps=partial(httpx2.AsyncClient, transport=transport))
    monkeypatch.setattr(httpx2, "AsyncClient", client)
    event = await channel.chromo.sip(
        {
            "ts": "1710000000.000100",
            "user": "U1",
            "channel": "D1",
            "files": [
                {
                    "url_private": url,
                    "mimetype": "image/png",
                    "name": "photo.png",
                    "thumb_360": thumb,
                    "thumb_80": "https://files.slack.com/files-tmb/tiny.jpg",
                }
            ],
        }
    )
    assert event is not None
    async with channel.ink:
        await channel.submerge(event, addressed=True, required_owner=None)
        assert not channel.ink.http.is_closed
    client.assert_called_once()
    assert channel.ink.http.is_closed

    segment = event.segments[0]
    assert isinstance(segment, FileSegment)
    assert isinstance(segment.data, StoredFileData)
    stored = await files.get(segment.data.file_id, owner_id=user.id)
    assert await files.read(stored.id, owner_id=user.id) == original.getvalue()
    assert requests == ([url] if preview == "external" else [url, thumb])
    if preview != "external":
        assert thumbnail.is_closed
    if not generate_thumbnails and preview != "valid":
        assert stored.thumbnail_id is None
        return
    assert stored.thumbnail_id is not None
    data = await files.read(stored.thumbnail_id, owner_id=user.id)
    with Image.open(BytesIO(data)) as image:
        assert image.format == "WEBP"
        assert image.size == ((80, 40) if preview == "valid" else (160, 80))
