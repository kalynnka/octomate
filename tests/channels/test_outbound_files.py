"""Verify what each channel sends after core opens an attachment."""

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from io import BytesIO
from unittest.mock import AsyncMock, Mock

import discord
import httpx2
import pytest
from lark_oapi.core.token.manager import TokenManager
from pydantic import SecretStr

from octomate.managers.gateway import GatewayRefusal
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.files import OutboundAttachment
from octomate.tentacles.discord import DiscordInk
from octomate.tentacles.lark.ink import LarkInk
from octomate.tentacles.napcat import NapcatInk
from octomate.tentacles.slack.ink import SlackInk
from tests.channels.discord.fakes import a_message, a_thread
from tests.channels.napcat.fakes import FakeNapcatHTTP


def attachment(image: bool = False) -> OutboundAttachment:
    async def chunks() -> AsyncIterator[bytes]:
        yield b"\x00"
        yield b"\xffabc"

    return OutboundAttachment(
        name="figure.png" if image else "report.pdf",
        media_type="image/png" if image else "application/pdf",
        size=5,
        chunks=chunks(),
    )


@pytest.mark.parametrize("outcome", ["success", "rejected", "cancelled", "wrong_id"])
async def test_slack_streams_to_the_reserved_url_before_sharing(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    ink = SlackInk(SecretStr("test"))
    url = "https://files.slack.test/upload"
    reserve = AsyncMock(return_value={"upload_url": url, "file_id": "F1"})
    confirmed = "F2" if outcome == "wrong_id" else "F1"
    complete = AsyncMock(return_value={"files": [{"id": confirmed}]})
    monkeypatch.setattr(ink.client, "files_getUploadURLExternal", reserve)
    monkeypatch.setattr(ink.client, "files_completeUploadExternal", complete)

    async def receive(
        self: httpx2.AsyncHTTPTransport, request: httpx2.Request
    ) -> httpx2.Response:
        assert request.method == "POST"
        assert str(request.url) == url
        assert request.headers["content-length"] == "5"
        assert "transfer-encoding" not in request.headers
        assert "authorization" not in request.headers
        assert isinstance(request.stream, httpx2.AsyncByteStream)
        chunks = aiter(request.stream)
        assert await anext(chunks) == b"\x00"
        if outcome == "cancelled":
            raise asyncio.CancelledError
        assert await anext(chunks) == b"\xffabc"
        assert await anext(chunks, None) is None
        complete.assert_not_awaited()
        return httpx2.Response(403 if outcome == "rejected" else 200)

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", receive)
    address = ChannelAddress("slack", "thread", "C1", "U1", "101")
    async with ink:
        if outcome == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await ink.send_file(address, attachment())
            complete.assert_not_awaited()
            return

        result = await ink.send_file(address, attachment())
    assert ink.http.is_closed
    reserve.assert_awaited_once_with(filename="report.pdf", length=5)
    assert result == ("F1" if outcome == "success" else None)
    if outcome == "rejected":
        complete.assert_not_awaited()
    else:
        complete.assert_awaited_once_with(
            files=[{"id": "F1", "title": "report.pdf"}],
            channel_id="C1",
            thread_ts="101",
        )


@pytest.mark.parametrize("image", [True, False])
@pytest.mark.parametrize("accepted", [True, False])
async def test_lark_uploads_then_sends_the_returned_key(
    monkeypatch: pytest.MonkeyPatch, image: bool, accepted: bool
) -> None:
    monkeypatch.setattr(
        TokenManager, "get_self_tenant_token", Mock(return_value="token")
    )
    requests: list[httpx2.Request] = []
    kind = "image" if image else "file"
    key = {f"{kind}_key": "uploaded"}

    source = attachment(image)
    if not image:
        source = replace(source, name="结果 1.pdf")

    async def respond(
        self: httpx2.AsyncHTTPTransport, request: httpx2.Request
    ) -> httpx2.Response:
        requests.append(request)
        if len(requests) == 1:
            assert request.headers["authorization"] == "Bearer token"
            assert "transfer-encoding" not in request.headers
            assert isinstance(request.stream, httpx2.AsyncByteStream)
            parts = [part async for part in request.stream]
            assert parts[1:-1] == [b"\x00", b"\xffabc"]
            expected = httpx2.Request(
                "POST",
                request.url,
                headers={"content-type": request.headers["content-type"]},
                data={"image_type": "message"}
                if image
                else {"file_type": "stream", "file_name": source.name},
                files={kind: BytesIO(b"\x00\xffabc")},
            ).read()
            assert b"".join(parts) == expected
            assert int(request.headers["content-length"]) == len(expected)
            return httpx2.Response(
                200, json={"code": 0 if accepted else 1, "data": key}
            )
        return httpx2.Response(200, json={"code": 0, "data": {"message_id": "om_sent"}})

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", respond)
    address = (
        ChannelAddress("lark", "dm", "ou_user", "ou_user")
        if image
        else ChannelAddress("lark", "thread", "oc_group", "ou_user", "om_root")
    )
    async with LarkInk("app", SecretStr("secret")) as ink:
        result = await ink.send_file(address, source)
    upload = requests[0]
    assert upload.url.path == f"/open-apis/im/v1/{kind}s"
    if not accepted:
        assert result is None
        assert len(requests) == 1
        return
    assert result == "om_sent"
    _, sent = requests
    payload = json.loads(sent.content)
    assert payload["msg_type"] == kind
    assert json.loads(payload["content"]) == key
    if image:
        assert payload["receive_id"] == "ou_user"
        assert sent.url.params["receive_id_type"] == "open_id"
    else:
        assert sent.url.path.endswith("/messages/om_root/reply")
        assert payload["reply_in_thread"] is True


@pytest.mark.parametrize("size", [25 * 1024 * 1024, 25 * 1024 * 1024 + 1])
async def test_discord_refuses_impossible_upload_before_reading(size: int) -> None:
    client = discord.Client(intents=discord.Intents.none())
    address = ChannelAddress("discord", "dm", "400", "1")
    source = replace(attachment(), size=size)
    async with DiscordInk(client) as ink:
        with pytest.raises(GatewayRefusal, match="25 MiB"):
            await ink.send_file(address, source)
    assert await anext(source.chunks) == b"\x00"


@pytest.mark.parametrize("accepted", [True, False])
async def test_discord_thread_upload_closes_the_file(
    monkeypatch: pytest.MonkeyPatch, accepted: bool
) -> None:
    thread = a_thread()
    client = discord.Client(intents=discord.Intents.none())
    thread._state = client._connection
    lookup = Mock(return_value=thread)
    monkeypatch.setattr(client, "get_channel", lookup)
    uploads: list[discord.File] = []

    async def send(
        destination: discord.Thread,
        *,
        files: list[discord.File],
        reference: discord.PartialMessage,
        allowed_mentions: discord.AllowedMentions,
        mention_author: bool,
    ) -> discord.Message:
        assert destination is thread
        assert reference.id == 42
        assert not mention_author
        assert not allowed_mentions.everyone
        [file] = files
        uploads.append(file)
        assert file.filename == "report.pdf"
        assert file.fp.read(2) == b"\x00\xff"
        file.reset(seek=1)
        assert file.fp.read() == b"\x00\xffabc"
        if not accepted:
            raise RuntimeError("upload rejected")
        return a_message(thread, message_id=123)

    monkeypatch.setattr(discord.Thread, "send", send)
    address = ChannelAddress("discord", "thread", "400", "1", str(thread.id))
    async with DiscordInk(client) as ink:
        if accepted:
            assert await ink.send_file(address, attachment(), reply_to="42") == "123"
        else:
            with pytest.raises(RuntimeError, match="upload rejected"):
                await ink.send_file(address, attachment(), reply_to="42")
    lookup.assert_called_once_with(thread.id)
    assert uploads[0].fp.closed


@pytest.mark.parametrize("image", [True, False])
async def test_napcat_sends_binary_content_inline(
    monkeypatch: pytest.MonkeyPatch, image: bool
) -> None:
    ink = NapcatInk("http://napcat.test")
    http = FakeNapcatHTTP()
    monkeypatch.setattr(ink.httpx, "post", http.post)
    address = ChannelAddress("napcat", "dm" if image else "group", "42", "1")
    try:
        assert await ink.send_file(address, attachment(image), reply_to="7") == "msg-1"
    finally:
        await ink.close()
    [(endpoint, payload)] = http.posts
    assert endpoint == ("/send_private_msg" if image else "/send_group_msg")
    assert payload["user_id" if image else "group_id"] == "42"
    assert payload["message"] == [
        {"type": "reply", "data": {"id": "7"}},
        {
            "type": "image" if image else "file",
            "data": {
                "file": "base64://AP9hYmM=",
                **({} if image else {"name": "report.pdf"}),
            },
        },
    ]
