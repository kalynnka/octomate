from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import AsyncIterator
from types import SimpleNamespace, TracebackType
from typing import cast
from unittest.mock import AsyncMock

import httpx2
import pytest
from httpcore2 import AsyncMockStream
from httpcore2._backends.anyio import AnyIOBackend
from pydantic import SecretStr
from websockets.asyncio.client import ClientConnection

from octomate.managers.deferred import DeferredActionManager
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.segments import FileData, FileSegment, TextSegment
from octomate.tentacles.channel import AttachmentReader
from octomate.tentacles.feelers.artifacts import PlainTextArtifactFeeler
from octomate.tentacles.feelers.base import Feelers
from octomate.tentacles.feelers.deferred import (
    PlainTextApprovalFeeler,
    PlainTextAskQuestionFeeler,
)
from octomate.tentacles.feelers.oauth import PlainTextOAuthFeeler
from octomate.tentacles.feelers.output import (
    DefaultMarkdownFeeler,
    DefaultSegmentsFeeler,
    DefaultTimelineFeeler,
)
from octomate.tentacles.feelers.status import PlainTextStatusFeeler
from octomate.tentacles.siphon import Siphon
from octomate.types.json import JsonObject
from tentacles.napcat import NapcatChromo, NapcatInk, NapcatTentacle
from tentacles.napcat.schema import (
    NapcatFileResource,
    NapcatImageResource,
    NapcatOutboundMessage,
)
from tests.channels.napcat.fakes import FakeNapcatHTTP
from tests.support.channels import FakeChannelTentacle, FakeOctomate, drive
from tests.support.scenarios import plain_answer, play


@pytest.mark.parametrize("direct", [True, False])
@pytest.mark.parametrize("oversized", [True, False])
async def test_native_image_download_is_bounded(
    monkeypatch: pytest.MonkeyPatch, direct: bool, oversized: bool
) -> None:
    host = "gchat.qpic.cn" if direct else "multimedia.nt.qq.com.cn"
    url = f"https://{host}/photo.png?token=private"
    image = NapcatImageResource(file="image-key", url=url if direct else None, size=1)

    async def chunks() -> AsyncIterator[bytes]:
        yield b"ima"
        yield b"ge"
        if oversized:
            yield b"!"
            pytest.fail("read past the image size limit")

    response = httpx2.Response(
        200,
        content=chunks(),
        headers={"content-type": "image/jpeg", "content-length": "1"},
    )

    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.method == "POST":
            assert not direct
            assert request.url.path == "/get_image"
            assert json.loads(request.content) == {"file": "image-key"}
            assert request.headers["Authorization"] == "Bearer token"
            return httpx2.Response(
                200, json={"status": "ok", "retcode": 0, "data": {"url": url}}
            )
        assert str(request.url) == url
        assert "Authorization" not in request.headers
        assert "Cookie" not in request.headers
        return response

    monkeypatch.setattr(
        httpx2.AsyncHTTPTransport,
        "handle_async_request",
        httpx2.MockTransport(respond).handle_async_request,
    )
    async with NapcatInk("http://napcat.test", SecretStr("token")) as ink:
        ink.httpx.cookies.set("session", "private")
        ink.downloads.cookies.set("other", "private")
        reader = AttachmentReader(ink=ink, message_id="1", max_file_size=5)
        async with reader.open(image) as upload:
            if oversized:
                assert upload is None
            else:
                assert upload is not None
                assert await upload.read() == b"image"
                assert upload.content_type == "image/jpeg"
                assert upload.filename == "photo.png"
        assert response.is_closed


@pytest.mark.parametrize(
    ("resource", "url"),
    [
        (NapcatImageResource(file="key", url="https://example.org/photo"), ""),
        (NapcatImageResource(file="key"), "https://gchat.qpic.cn.example.org/photo"),
        (NapcatImageResource(file="key"), "http://gchat.qpic.cn/photo"),
        (NapcatImageResource(file="key"), "https://user@gchat.qpic.cn/photo"),
        (NapcatFileResource(file="key", user_id="1"), "/private"),
        (NapcatFileResource(file="key", user_id="1"), "file:///tmp/file"),
        (NapcatFileResource(file="key", user_id="1"), "https://user@files.test/file"),
    ],
)
async def test_napcat_rejects_untrusted_media_before_download(
    monkeypatch: pytest.MonkeyPatch,
    resource: FileData,
    url: str,
) -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "POST"
        return httpx2.Response(
            200, json={"status": "ok", "retcode": 0, "data": {"url": url}}
        )

    monkeypatch.setattr(
        httpx2.AsyncHTTPTransport,
        "handle_async_request",
        httpx2.MockTransport(respond).handle_async_request,
    )
    async with NapcatInk("http://napcat.test") as ink:
        with pytest.raises(httpx2.InvalidURL):
            await ink.download_file(resource, "1")


@pytest.mark.parametrize("chat_type", ["group", "dm"])
async def test_napcat_quotes_replies_and_normalizes_numeric_ids(chat_type: str) -> None:
    requests: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(
            200, json={"status": "ok", "retcode": 0, "data": {"message_id": 123}}
        )

    ink = NapcatInk("http://napcat.test", SecretStr("token"))
    await ink.httpx.aclose()
    async with httpx2.AsyncClient(
        base_url=ink.http_url,
        headers={"Authorization": "Bearer token"},
        transport=httpx2.MockTransport(respond),
    ) as client:
        ink.httpx = client
        message = NapcatOutboundMessage(
            segments=[{"type": "text", "data": {"text": "hello"}}]
        )
        result = await ink.send_message(
            "2002", chat_type, [message], channel_thread_id="2002", reply_to="1001"
        )

    assert result == "123"
    [request] = requests
    assert request.headers["Authorization"] == "Bearer token"
    assert request.url.path == (
        "/send_private_msg" if chat_type == "dm" else "/send_group_msg"
    )
    assert json.loads(request.content) == {
        "user_id" if chat_type == "dm" else "group_id": "2002",
        "message": [
            {"type": "reply", "data": {"id": "1001"}},
            {"type": "text", "data": {"text": "hello"}},
        ],
    }
    assert message.segments == [{"type": "text", "data": {"text": "hello"}}]


@pytest.mark.parametrize(
    ("response", "error", "match"),
    [
        (
            {"status": "failed", "retcode": 1200, "message": "not logged in"},
            RuntimeError,
            "not logged in",
        ),
        ({"status": "ok", "retcode": 0, "data": None}, ValueError, "no data"),
        ({"status": "ok", "retcode": 0, "data": {}}, ValueError, "no message_id"),
    ],
)
async def test_napcat_send_rejects_unsuccessful_onebot_responses(
    response: JsonObject, error: type[Exception], match: str
) -> None:
    ink = NapcatInk("http://napcat.test")
    await ink.httpx.aclose()
    async with httpx2.AsyncClient(
        base_url=ink.http_url,
        transport=httpx2.MockTransport(
            lambda request: httpx2.Response(200, json=response)
        ),
    ) as client:
        ink.httpx = client
        with pytest.raises(error, match=match):
            await ink.send_message(
                "2002",
                "group",
                [
                    NapcatOutboundMessage(
                        segments=[{"type": "text", "data": {"text": "hi"}}]
                    )
                ],
                channel_thread_id="2002",
            )


async def test_napcat_rejects_subthread_destinations() -> None:
    async with NapcatInk("http://napcat.test") as ink:
        assert (
            await ink.suggest_addresses(ChannelAddress("napcat", "dm", "", "1001"))
            == []
        )
        with pytest.raises(ValueError, match="only group chats and DMs"):
            await ink.send_message("2002", "thread", [], channel_thread_id="1001")


async def test_napcat_inspect_uses_login_identity() -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/get_login_info"
        return httpx2.Response(
            200,
            json={
                "status": "ok",
                "retcode": 0,
                "data": {"user_id": 42, "nickname": "Octomate"},
            },
        )

    ink = NapcatInk("http://napcat.test")
    await ink.httpx.aclose()
    async with httpx2.AsyncClient(
        base_url=ink.http_url, transport=httpx2.MockTransport(respond)
    ) as client:
        ink.httpx = client
        profile = await ink.inspect()

    assert profile.channel_user_id == "42"
    assert profile.name == "Octomate"


async def test_napcat_ink_sends_group_private_and_reply_messages() -> None:
    http = FakeNapcatHTTP()
    ink = object.__new__(NapcatInk)
    ink.httpx = cast(httpx2.AsyncClient, http)
    message = NapcatOutboundMessage(
        segments=[{"type": "text", "data": {"text": "hello"}}]
    )

    group_id = await ink.send_message(
        "2002",
        "group",
        [message],
        reply_to="1001",
        channel_thread_id="2002",
    )
    private_id = await ink.send_message(
        "3003", "dm", [message], channel_thread_id="3003"
    )

    assert group_id == "msg-1"
    assert private_id == "msg-1"
    assert http.posts == [
        (
            "/send_group_msg",
            {
                "group_id": "2002",
                "message": [
                    {"type": "reply", "data": {"id": "1001"}},
                    *message.segments,
                ],
            },
        ),
        (
            "/send_private_msg",
            {"user_id": "3003", "message": message.segments},
        ),
    ]


async def test_napcat_segments_feeler_cannot_read_host_files(tmp_path) -> None:
    http = FakeNapcatHTTP()
    ink = object.__new__(NapcatInk)
    ink.httpx = cast(httpx2.AsyncClient, http)
    feeler = DefaultSegmentsFeeler(ink=ink, chromo=NapcatChromo())
    image = tmp_path / "pic.png"
    image.write_bytes(b"image-bytes")
    address = ChannelAddress(
        channel_tentacle_id="napcat",
        chat_type="group",
        chat_id="2002",
        user_id="3003",
    )

    with pytest.raises(ValueError, match="authorized upload"):
        await feeler.present(address, [FileSegment(data=FileData(file=str(image)))])
    assert http.posts == []


async def test_napcat_segments_feeler_empty_sends_nothing() -> None:
    http = FakeNapcatHTTP()
    ink = object.__new__(NapcatInk)
    ink.httpx = cast(httpx2.AsyncClient, http)
    feeler = DefaultSegmentsFeeler(ink=ink, chromo=NapcatChromo())
    address = ChannelAddress(
        channel_tentacle_id="napcat",
        chat_type="dm",
        chat_id="3003",
        user_id="3003",
    )

    message_id = await feeler.present(address, [TextSegment(data={"text": ""})])

    assert message_id is None
    assert http.posts == []


async def test_napcat_tentacle_sense_invokes_ingest() -> None:
    channel = object.__new__(NapcatTentacle)
    calls: list[str | bytes] = []

    async def ingest(raw: str | bytes) -> None:
        calls.append(raw)

    class FakeWS:
        def __aiter__(self) -> AsyncIterator[str]:
            return self._events()

        async def _events(self) -> AsyncIterator[str]:
            yield "event-1"
            yield "event-2"

    channel.ingest = ingest

    await channel.sense(cast(ClientConnection, FakeWS()))

    assert calls == ["event-1", "event-2"]


async def test_napcat_tentacle_connects_with_auth_header(monkeypatch) -> None:
    calls: list[tuple[str, dict[str, str] | None]] = []
    channel = object.__new__(NapcatTentacle)
    channel.id = "napcat"
    channel.ws_url = "ws://napcat"
    channel.access_token = SecretStr("token")
    channel.backoff_base = 0.01
    channel.backoff_max = 0.01
    channel.backoff_factor = 2.0
    channel.ws_client = None
    channel.stop_event = None

    class FakeConnect:
        def __init__(self, url: str, additional_headers: dict[str, str] | None) -> None:
            calls.append((url, additional_headers))

        async def __aenter__(self) -> ClientConnection:
            return cast(ClientConnection, SimpleNamespace())

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc: BaseException | None,
            traceback: TracebackType | None,
        ) -> None:
            return None

    async def sense(ws: ClientConnection) -> None:
        assert channel.stop_event is not None
        channel.stop_event.set()

    channel.sense = sense
    monkeypatch.setattr(
        "tentacles.napcat.base.connect",
        FakeConnect,
    )

    await channel.serve()

    assert calls == [
        ("ws://napcat", {"Authorization": "Bearer token"}),
    ]


async def test_napcat_context_manager_runs_serve_until_exit(monkeypatch) -> None:
    channel = object.__new__(NapcatTentacle)
    channel.id = "napcat"
    ink = NapcatInk("http://napcat.test")
    channel.ink = ink
    channel.ws_client = None
    channel.stop_event = None
    channel.serve_task = None
    host = FakeOctomate()
    channel.octomate = host
    channel.managers = host.managers
    channel.feelers = FakeChannelTentacle().feelers
    channel.siphon = Siphon(channel)

    started = asyncio.Event()
    blocked = asyncio.Event()

    async def fake_probe() -> None:
        return None

    async def fake_serve() -> None:
        started.set()
        await blocked.wait()

    monkeypatch.setattr(channel, "probe", fake_probe)
    monkeypatch.setattr(channel, "serve", fake_serve)

    async with channel:
        await asyncio.wait_for(started.wait(), timeout=1)
        assert channel.serve_task is not None
        assert not channel.serve_task.done()

    # __aexit__ cancels and joins the never-completing serve loop.
    assert channel.serve_task is None
    assert ink.httpx.is_closed
    assert ink.downloads.is_closed


async def test_napcat_consume_renders_plain_answer_via_default_timeline() -> None:
    http = FakeNapcatHTTP()
    ink = object.__new__(NapcatInk)
    ink.httpx = cast(httpx2.AsyncClient, http)
    chromo = NapcatChromo()
    channel = object.__new__(NapcatTentacle)
    channel.id = "napcat"
    channel.ink = ink
    channel.chromo = chromo
    markdown_feeler = DefaultMarkdownFeeler(ink=ink, chromo=chromo)
    approvals = PlainTextApprovalFeeler(markdown_feeler)
    ask_questions = PlainTextAskQuestionFeeler(markdown_feeler)
    oauth = PlainTextOAuthFeeler(ink, markdown_feeler)
    host = FakeOctomate()
    channel.octomate = host
    channel.managers = host.managers
    channel.feelers = Feelers(
        status=PlainTextStatusFeeler(DefaultSegmentsFeeler(ink=ink, chromo=chromo)),
        markdown=markdown_feeler,
        artifacts=PlainTextArtifactFeeler(
            artifacts=host.artifacts,
            threads=host.threads,
            users=host.users,
            segments=DefaultSegmentsFeeler(ink=ink, chromo=chromo),
        ),
        timeline=DefaultTimelineFeeler(
            ink=ink,
            chromo=chromo,
            ask_questions=ask_questions,
            approvals=approvals,
            oauth=oauth,
            deferred_actions=DeferredActionManager(),
            files=host.files,
            workspaces=host.workspaces,
        ),
        segments=DefaultSegmentsFeeler(ink=ink, chromo=chromo),
        approvals=approvals,
        ask_questions=ask_questions,
        oauth=oauth,
    )
    address = ChannelAddress(
        channel_tentacle_id="napcat",
        chat_type="dm",
        chat_id="3003",
        user_id="3003",
    )

    message_id = await drive(
        channel, address, play(plain_answer("hello from octomate"))
    )

    assert message_id == "msg-1"
    assert http.posts == [
        (
            "/send_private_msg",
            {
                "user_id": "3003",
                "message": [{"type": "text", "data": {"text": "hello from octomate"}}],
            },
        )
    ]


@pytest.mark.parametrize("group_id", [None, "2002"])
async def test_only_napcat_api_can_connect_to_private_addresses(
    monkeypatch: pytest.MonkeyPatch, group_id: str | None
) -> None:
    monkeypatch.setenv("NO_PROXY", "*")
    body = b'{"status":"ok","data":{"url":"http://files.test:8080/report"}}'
    lookup = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body
    download = b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\npdf"
    connect = AsyncMock(
        side_effect=[AsyncMockStream([lookup] * 3), AsyncMockStream([download] * 2)]
    )
    monkeypatch.setattr(AnyIOBackend, "connect_tcp", connect)
    public = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 8080))
    private = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 8080))
    resolve = AsyncMock(side_effect=[[public, private], [public]])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    file = NapcatFileResource(file="key", user_id="1", group_id=group_id)
    async with NapcatInk("http://127.0.0.1:3000") as ink:
        reader = AttachmentReader(ink=ink, message_id="1", max_file_size=3)
        with pytest.raises(httpx2.ConnectError, match="public addresses"):
            async with reader.open(file):
                pytest.fail("unexpected download")
        assert connect.await_count == 1
        for _ in range(2):
            async with reader.open(file) as upload:
                assert upload is not None
                assert await upload.read() == b"pdf"
    api, media = connect.await_args_list
    assert api.args[:2] == ("127.0.0.1", 3000)
    assert media.kwargs["host"] == "8.8.8.8"
    assert media.kwargs["port"] == 8080


@pytest.mark.parametrize("group_id", [None, "2002"])
async def test_generic_file_download_resolves_remote_url(
    monkeypatch: pytest.MonkeyPatch, group_id: str | None
) -> None:
    requests: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        if request.method == "POST":
            return httpx2.Response(
                200,
                json={
                    "status": "ok",
                    "retcode": 0,
                    "data": {"url": "https://files.test/opaque"},
                },
            )
        return httpx2.Response(200, content=b"pdf")

    monkeypatch.setattr(
        httpx2.AsyncHTTPTransport,
        "handle_async_request",
        httpx2.MockTransport(respond).handle_async_request,
    )
    async with NapcatInk("http://napcat.test", SecretStr("token")) as ink:
        reader = AttachmentReader(ink=ink, message_id="1001", max_file_size=3)
        file = NapcatFileResource(
            file="file-key", name="report.pdf", user_id="3003", group_id=group_id
        )
        async with reader.open(file) as upload:
            assert upload is not None
            assert await upload.read() == b"pdf"
            assert upload.filename == "report.pdf"
            assert upload.content_type == "application/pdf"
    lookup, download = requests
    assert lookup.url.path == (
        "/get_group_file_url" if group_id else "/get_private_file_url"
    )
    assert json.loads(lookup.content) == {
        "file_id": "file-key",
        "group_id" if group_id else "user_id": group_id or "3003",
    }
    assert lookup.headers["Authorization"] == "Bearer token"
    assert str(download.url) == "https://files.test/opaque"
    assert "Authorization" not in download.headers


@pytest.mark.parametrize("failure", ["api", "expired", "redirect"])
async def test_generic_file_download_propagates_failures(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    api_failure = failure == "api"

    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.method == "POST":
            return httpx2.Response(
                200,
                json={
                    "status": "failed" if api_failure else "ok",
                    "retcode": 1 if api_failure else 0,
                    "data": None
                    if api_failure
                    else {"url": "https://files.test/expired"},
                },
            )
        assert str(request.url) == "https://files.test/expired"
        if failure == "redirect":
            return httpx2.Response(302, headers={"Location": "https://example.org/"})
        return httpx2.Response(403)

    monkeypatch.setattr(
        httpx2.AsyncHTTPTransport,
        "handle_async_request",
        httpx2.MockTransport(respond).handle_async_request,
    )
    async with NapcatInk("http://napcat.test") as ink:
        ink.downloads.follow_redirects = True
        reader = AttachmentReader(ink=ink, message_id="1001", max_file_size=3)
        file = NapcatFileResource(file="file-key", name="report.pdf", user_id="3003")
        with pytest.raises(RuntimeError if api_failure else httpx2.HTTPStatusError):
            async with reader.open(file):
                pytest.fail("unexpected upload")
