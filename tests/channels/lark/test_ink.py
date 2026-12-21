"""Lark ink send routing and tentacle reply-target tests."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import nullcontext
from functools import partial
from threading import get_ident
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import httpx2
import lark_oapi as lark
import pytest
from lark_oapi.api.im.v1 import (
    DeleteMessageRequest,
    DeleteMessageResponse,
    GetChatMembersRequest,
    GetChatResponse,
    ListChat,
    ListChatRequest,
    ListMember,
)
from lark_oapi.api.im.v1.model.p2_im_message_receive_v1 import P2ImMessageReceiveV1
from lark_oapi.core.http import Transport
from lark_oapi.core.json import JSON
from lark_oapi.core.model import BaseRequest, Config
from lark_oapi.core.token import TokenManager
from pydantic import SecretStr

from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.segments import FileData
from octomate.tentacles.attachments import AttachmentReader
from octomate.tentacles.lark import LarkTentacle
from octomate.tentacles.lark.ink import SDK_AEXECUTE, LarkInk, pooled_aexecute, pools
from octomate.tentacles.lark.schema import LarkImageResource, LarkOutboundMessage
from tests.channels.lark.fakes import FakeLarkInk, lark_channel


@pytest.mark.parametrize(
    ("resource", "resource_type"),
    [
        (LarkImageResource(file="image-key", size=1), "image"),
        (LarkImageResource(file="inline-key", name="inline-key", size=1), "image"),
        (FileData(file="file-key", name="scan.png", size=1), "file"),
        (FileData(file="document-key", name="report.pdf", size=1), "file"),
    ],
)
@pytest.mark.parametrize("result", ["valid", "oversized", "expired", "redirect"])
async def test_download_streams_native_message_resource(
    monkeypatch: pytest.MonkeyPatch, resource: FileData, resource_type: str, result: str
) -> None:
    event_loop_thread = get_ident()

    def tenant_token(config: Config) -> str:
        assert get_ident() != event_loop_thread
        assert config.app_id == "app"
        return "test-token"

    async def chunks() -> AsyncIterator[bytes]:
        assert result not in {"expired", "redirect"}
        yield b"im"
        yield b"age"
        if result == "oversized":
            yield b"!"
            pytest.fail("read past the attachment limit")

    headers = {"content-length": "1"}
    if resource_type == "image":
        headers["content-disposition"] = "attachment; filename*=UTF-8''my%20image.png"
    else:
        headers["content-type"] = "image/png"
    if result == "redirect":
        headers["location"] = "https://example.org/file"
    status = {"expired": 403, "redirect": 302}.get(result, 200)
    response = httpx2.Response(status, headers=headers, content=chunks())

    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        assert request.url.origin == httpx2.Origin(ink.config.domain)
        assert request.headers["Authorization"] == "Bearer test-token"
        path = f"/open-apis/im/v1/messages/message%2Fid/resources/{resource.file}"
        assert request.url.raw_path == f"{path}?type={resource_type}".encode()
        return response

    monkeypatch.setattr(TokenManager, "get_self_tenant_token", tenant_token)
    monkeypatch.setattr(
        httpx2,
        "AsyncClient",
        partial(
            httpx2.AsyncClient,
            transport=httpx2.MockTransport(respond),
            follow_redirects=True,
        ),
    )
    ink = LarkInk("app", SecretStr("secret"))
    reader = AttachmentReader(ink=ink, message_id="message/id", max_file_size=5)
    with pytest.raises(httpx2.HTTPStatusError) if status != 200 else nullcontext():
        async with ink, reader.open(resource) as upload:
            if result == "oversized":
                assert upload is None
            else:
                assert upload is not None
                assert await upload.read() == b"image"
                assert upload.content_type == "image/png"
                assert upload.filename == (resource.name or "my image.png")
    assert response.is_closed


async def test_download_requires_an_open_lark_pool() -> None:
    ink = LarkInk("app", SecretStr("secret"))
    with pytest.raises(RuntimeError, match="Lark HTTP client is not open"):
        await ink.download_file(FileData(file="file-key"), "message-id")


async def test_group_name_reads_the_chat_name(monkeypatch: pytest.MonkeyPatch) -> None:
    ink = LarkInk("app", SecretStr("secret"))
    assert ink.client.im is not None
    lookup = AsyncMock(
        return_value=GetChatResponse({"code": 0, "data": {"name": "Team"}})
    )
    monkeypatch.setattr(ink.client.im.v1.chat, "aget", lookup)

    assert await ink.get_group_name("oc_group") == "Team"
    lookup.assert_awaited_once()
    assert lookup.await_args is not None
    assert lookup.await_args.args[0].chat_id == "oc_group"


async def test_lark_ink_selects_group_and_private_targets() -> None:
    ink = FakeLarkInk()
    message = LarkOutboundMessage(msg_type="interactive", content="{}")

    group_id = await ink.send_message(
        "oc_group", "group", [message], channel_thread_id="oc_group"
    )
    private_id = await ink.send_message(
        "ou_user", "dm", [message], channel_thread_id="ou_user"
    )

    assert group_id == "created-1"
    assert private_id == "created-2"
    assert ink.created == [
        ("oc_group", "chat_id", "interactive", "{}"),
        ("ou_user", "open_id", "interactive", "{}"),
    ]


async def test_lark_ink_keeps_the_open_id_target_of_a_p2p_topic() -> None:
    """A topic in a p2p chat calls itself a thread, but the address it carries is
    still the person's open_id — sending it as a chat_id is a target Lark rejects."""
    ink = FakeLarkInk()
    message = LarkOutboundMessage(msg_type="interactive", content="{}")

    await ink.send_message("ou_user", "thread", [message], channel_thread_id="ou_user")

    assert ink.created == [("ou_user", "open_id", "interactive", "{}")]


async def test_lark_ink_replies_to_first_message_unless_threaded() -> None:
    ink = FakeLarkInk()
    messages = [
        LarkOutboundMessage(msg_type="interactive", content="one"),
        LarkOutboundMessage(msg_type="interactive", content="two"),
    ]

    first_id = await ink.send_message(
        "oc_group",
        "group",
        messages,
        channel_thread_id="oc_group",
        reply_to="om_parent",
    )

    assert first_id == "reply-1"
    assert ink.replies == [("om_parent", "interactive", "one", False)]
    assert ink.created == [("oc_group", "chat_id", "interactive", "two")]


async def test_lark_ink_replies_to_each_message_when_threaded() -> None:
    ink = FakeLarkInk()
    messages = [
        LarkOutboundMessage(msg_type="interactive", content="one"),
        LarkOutboundMessage(msg_type="interactive", content="two"),
    ]

    first_id = await ink.send_message(
        "oc_group",
        "group",
        messages,
        channel_thread_id="oc_group",
        reply_to="om_parent",
        reply_in_thread=True,
    )

    assert first_id == "reply-1"
    assert ink.created == []
    assert ink.replies == [
        ("om_parent", "interactive", "one", True),
        ("om_parent", "interactive", "two", True),
    ]


async def test_lark_tentacle_replies_to_key_thread_id_when_it_is_open_message_id() -> (
    None
):
    ink = FakeLarkInk()
    channel = lark_channel(ink)
    address = ChannelAddress(
        channel_tentacle_id="lark",
        chat_type="thread",
        chat_id="oc_group",
        user_id="ou_user",
        channel_thread_id="om_child_message",
    )

    await channel.feelers.markdown.present(address, "thread reply")

    assert ink.created == []
    assert len(ink.replies) == 1
    message_id, msg_type, content, reply_in_thread = ink.replies[0]
    assert message_id == "om_child_message"
    assert msg_type == "interactive"
    assert "thread reply" in content
    assert reply_in_thread is True


async def test_lark_tentacle_private_thread_uses_reply_in_thread() -> None:
    ink = FakeLarkInk()
    channel = lark_channel(ink)
    address = ChannelAddress(
        channel_tentacle_id="lark",
        chat_type="thread",
        chat_id="ou_user",
        user_id="ou_user",
        channel_thread_id="om_private_anchor",
    )

    await channel.feelers.markdown.present(address, "private thread reply")

    assert ink.created == []
    assert len(ink.replies) == 1
    message_id, msg_type, content, reply_in_thread = ink.replies[0]
    assert message_id == "om_private_anchor"
    assert msg_type == "interactive"
    assert "private thread reply" in content
    assert reply_in_thread is True


async def test_lark_tentacle_ignores_thread_id_as_reply_target() -> None:
    ink = FakeLarkInk()
    channel = lark_channel(ink)
    address = ChannelAddress(
        channel_tentacle_id="lark",
        chat_type="thread",
        chat_id="oc_group",
        user_id="ou_user",
        channel_thread_id="omt_19766a1bf00edb8e",
    )

    await channel.feelers.markdown.present(address, "new message")

    assert ink.replies == []
    assert ink.created[0][:2] == ("oc_group", "chat_id")


async def test_lark_markdown_present_falls_back_to_raw_text_when_card_fails() -> None:
    ink = FakeLarkInk()
    ink.fail_interactive_send = True
    channel = lark_channel(ink)
    address = ChannelAddress(
        channel_tentacle_id="lark",
        chat_type="dm",
        chat_id="ou_user",
        user_id="ou_user",
    )

    message_id = await channel.feelers.markdown.present(address, "| A | B |")

    assert message_id == "created-1"
    assert len(ink.created) == 1
    receive_id, receive_id_type, msg_type, content = ink.created[0]
    assert (receive_id, receive_id_type, msg_type) == ("ou_user", "open_id", "text")
    text = json.loads(content)["text"]
    assert "couldn't render this as a Lark card" in text
    assert "| A | B |" in text


async def test_lark_tentacle_message_callback_invokes_ingest() -> None:
    channel = object.__new__(LarkTentacle)
    raw = P2ImMessageReceiveV1()
    calls: list[P2ImMessageReceiveV1] = []
    done = asyncio.Event()

    async def ingest(raw: P2ImMessageReceiveV1) -> None:
        calls.append(raw)
        done.set()

    channel.ingest = ingest

    channel.sense(raw)
    await asyncio.wait_for(done.wait(), timeout=1)

    assert calls == [raw]


async def test_each_lark_ink_owns_a_pool_and_routing_survives_a_peer_exit() -> None:
    """Two Lark channels: each entered ink pools its own client, requests route
    by the calling `lark.Client`'s Config, and one channel's exit closes only
    its own pool — the survivor keeps its client and the transport patch."""
    first = LarkInk("app-one", SecretStr("secret-one"))
    second = LarkInk("app-two", SecretStr("secret-two"))

    async with first:
        first_pool = first.http
        assert first_pool is not None
        async with second:
            assert second.http is not None
            assert second.http is not first_pool
            assert pools[first.config] is first_pool
            assert pools[second.config] is second.http
        assert second.http is None
        assert second.config not in pools
        assert pools[first.config] is first_pool
        assert not first_pool.is_closed
        assert Transport.aexecute is not SDK_AEXECUTE

    assert not pools
    assert first_pool.is_closed
    assert Transport.aexecute is SDK_AEXECUTE


@pytest.mark.parametrize("multipart", [False, True])
async def test_pooled_transport_preserves_sdk_body_encoding(multipart: bool) -> None:
    config = Config()
    request = BaseRequest()
    request.http_method = lark.HttpMethod.POST
    request.uri = "/open-apis/test"
    request.body = {"text": "你好", "count": 3}
    if multipart:
        request.files = {"image": ("image.png", b"image-bytes", "image/png")}

    def respond(outgoing: httpx2.Request) -> httpx2.Response:
        if multipart:
            assert outgoing.headers["content-type"].startswith("multipart/form-data;")
            assert b'name="text"' in outgoing.content
            assert "你好".encode() in outgoing.content
            assert b"image-bytes" in outgoing.content
            assert b'name="count"' in outgoing.content
        else:
            assert outgoing.headers["content-type"] == "application/json"
            body = JSON.marshal(request.body)
            assert body is not None
            assert outgoing.content == body.encode()
        return httpx2.Response(200, content=b'{"code":0}')

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
        pools[config] = client
        try:
            response = await pooled_aexecute(config, request)
        finally:
            del pools[config]
    assert response.status_code == 200
    assert response.content == b'{"code":0}'


class ListingLarkClient:
    """The bot's groups and each group's members, a page at a time."""

    def __init__(
        self, groups: list[list[str]], members: dict[str, list[list[str]]]
    ) -> None:
        self.groups = groups
        self.members = members
        self.im = SimpleNamespace(
            v1=SimpleNamespace(
                chat=SimpleNamespace(alist=self.list_chats),
                chat_members=SimpleNamespace(aget=self.list_members),
            )
        )

    def page(
        self, pages: list[list[ListChat]] | list[list[ListMember]], token: str | None
    ) -> SimpleNamespace:
        index = int(token or 0)
        return SimpleNamespace(
            success=lambda: True,
            data=SimpleNamespace(
                items=pages[index],
                has_more=index + 1 < len(pages),
                page_token=str(index + 1),
            ),
        )

    async def list_chats(self, request: ListChatRequest) -> SimpleNamespace:
        return self.page(
            [
                [ListChat({"chat_id": one, "name": one.upper()}) for one in page]
                for page in self.groups
            ],
            request.page_token,
        )

    async def list_members(self, request: GetChatMembersRequest) -> SimpleNamespace:
        members = self.members.get(request.paths["chat_id"])
        if members is None:
            return SimpleNamespace(
                success=lambda: False, data=None, code=232011, msg="not in the chat"
            )
        return self.page(
            [[ListMember({"member_id": one}) for one in page] for page in members],
            request.page_token,
        )


async def test_lark_lists_and_accepts_only_groups_the_requester_is_in() -> None:
    ink = LarkInk("test", SecretStr("test"))
    ink.client = cast(
        lark.Client,
        ListingLarkClient(
            groups=[["oc_a", "oc_b"], ["oc_c"]],
            members={
                "oc_a": [["ou_bob"], ["ou_alice"]],
                "oc_b": [["ou_bob"]],
                "oc_c": [["ou_alice"]],
            },
        ),
    )
    one_to_one = ChannelAddress("lark", "dm", "", "ou_alice")

    listed = await ink.list_addresses(one_to_one)

    assert listed == [
        ChannelAddress("lark", "group", "oc_a", "ou_alice", shared=True),
        ChannelAddress("lark", "group", "oc_c", "ou_alice", shared=True),
    ]
    assert [one.metadata for one in listed] == [{"name": "OC_A"}, {"name": "OC_C"}]
    # The address is the client's to send, so who can read it is not its to say.
    claimed = ChannelAddress("lark", "group", "oc_c", "ou_alice")
    assert (await ink.prepare_address(claimed, private=True)).shared
    with pytest.raises(ValueError, match="not in that Lark group"):
        await ink.prepare_address(ChannelAddress("lark", "group", "oc_b", "ou_alice"))
    # A group the bot is not in cannot be read at all.
    with pytest.raises(ValueError, match="232011"):
        await ink.prepare_address(ChannelAddress("lark", "group", "oc_z", "ou_alice"))
    with pytest.raises(ValueError, match="nothing to open"):
        await ink.list_addresses(one_to_one, "oc_a")


@pytest.mark.parametrize("code", [0, 230002])
async def test_recall_status_message_checks_sdk_result(
    code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    ink = LarkInk("app", SecretStr("secret"))
    im = ink.client.im
    assert im is not None
    assert im.v1 is not None
    delete = AsyncMock(
        return_value=DeleteMessageResponse({"code": code, "msg": "result"})
    )
    monkeypatch.setattr(im.v1.message, "adelete", delete)
    if code:
        with pytest.raises(RuntimeError, match="Lark recall failed"):
            await ink.delete_message("om_status")
    else:
        await ink.delete_message("om_status")
    delete.assert_awaited_once()
    assert delete.await_args is not None
    request = delete.await_args.args[0]
    assert isinstance(request, DeleteMessageRequest)
    assert request.message_id == "om_status"
