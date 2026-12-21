"""Lark Open API client: messages, images and CardKit streaming cards."""

from __future__ import annotations

import asyncio
import io
import logging
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, suppress
from dataclasses import replace
from typing import Self

import httpx2
import lark_oapi as lark
from lark_oapi.api.cardkit.v1 import (
    ContentCardElementRequest,
    ContentCardElementRequestBody,
    CreateCardRequest,
    CreateCardRequestBody,
    SettingsCardRequest,
    SettingsCardRequestBody,
)
from lark_oapi.api.contact.v3 import GetUserRequest
from lark_oapi.api.im.v1 import (
    CreateFileRequest,
    CreateImageRequest,
    CreateImageRequestBody,
    CreateMessageRequest,
    CreateMessageRequestBody,
    DeleteMessageRequest,
    GetChatMembersRequest,
    GetChatRequest,
    GetMessageResourceRequest,
    ListChatRequest,
    PatchMessageRequest,
    PatchMessageRequestBody,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)
from lark_oapi.core.http import Transport

# The url/header builders are module-private, but they are the request encoding
# itself — reusing them is what keeps pooled_aexecute byte-identical to the
# SDK's own transport.
from lark_oapi.core.http.transport import _build_header, _build_url
from lark_oapi.core.json import JSON
from lark_oapi.core.model import BaseRequest, Config, RawResponse, RequestOption
from lark_oapi.core.token import verify
from pydantic import SecretStr, TypeAdapter
from uuid_utils.compat import uuid7

from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.files import OutboundAttachment
from octomate.schemas.segments import FileData
from octomate.telemetry import lark_logfire
from octomate.tentacles.channel import (
    ChannelInk,
)
from octomate.tentacles.feelers.output import IMMessageID
from octomate.tentacles.lark.schema import (
    LarkBotInfoResponse,
    LarkCardReference,
    LarkCardSettings,
    LarkFileContent,
    LarkImageContent,
    LarkImageResource,
    LarkOutboundMessage,
    LarkStreamCard,
    LarkTextContent,
    LarkUserProfile,
)
from octomate.types.json import JsonObject

logger = logging.getLogger(__name__)


SDK_AEXECUTE = Transport.aexecute
multipart_data_adapter = TypeAdapter(JsonObject)

# Each entered ink's own pooled client, keyed by the `Config` its `lark.Client`
# dispatches with — the one argument `Transport.aexecute` receives that
# identifies the calling app (every generated service of a built client shares
# that exact instance).
pools: dict[Config, httpx2.AsyncClient] = {}


async def pooled_aexecute(
    conf: Config,
    req: BaseRequest,
    option: RequestOption | None = None,
) -> RawResponse:
    """`Transport.aexecute` reimplemented over long-lived clients — the SDK
    leaves no polite way to pool. Its own version opens
    `async with httpx.AsyncClient()` per request: a connection-pooling library
    used as a disposable, paying a fresh TCP+TLS handshake on every card
    update. `Config` will configure anything except the client, and the
    generated `a*` methods call this staticmethod directly, so neither
    injection nor subclassing gets in. Hence the impolite way: entering a
    `LarkInk` rebinds the staticmethod to this. The patch is process-wide but
    each request routes to the calling ink's own pool via `pools`; a config no
    entered ink owns — some other `lark.Client` in the process — keeps the
    SDK's stock behavior."""
    client = pools.get(conf)
    if client is None:
        return await SDK_AEXECUTE(conf, req, option)
    if option is None:
        option = RequestOption()
    if req.http_method is None or req.uri is None:
        raise ValueError(
            f"lark request is missing http_method or uri "
            f"(method={req.http_method}, uri={req.uri})"
        )
    url = _build_url(conf.domain, req.uri, req.paths)
    # Side effect: folds the option/token headers into req.headers, exactly as
    # the SDK transport does before sending.
    _build_header(req, option, conf)
    body_json = JSON.marshal(req.body) if req.body is not None else None
    content, files, data = None, None, None
    if req.files:
        files = req.files
        if body_json is not None:
            data = multipart_data_adapter.validate_json(body_json)
    elif body_json is not None:
        content = body_json.encode()
        req.headers.setdefault("Content-Type", "application/json")
    response = await client.request(
        str(req.http_method.name),
        url,
        headers=req.headers,
        params=tuple(req.queries),
        content=content,
        data=data,
        files=files,
        timeout=conf.timeout,
    )
    resp = RawResponse()
    resp.status_code = response.status_code
    resp.headers = dict(response.headers)
    resp.content = response.content
    return resp


class LarkWebSocketClient(lark.ws.Client):
    """Retain the SDK receiver so shutdown joins it before closing the socket.

    The SDK starts a detached receiver on each connection; that same task also
    reconnects. Cancelling it first prevents a normal close from becoming an
    unhandled receive error or starting another connection during shutdown.
    """

    receive_task: asyncio.Task[None] | None = None
    closing: bool = False

    async def _receive_message_loop(self) -> None:
        if self.closing:
            return
        self.receive_task = asyncio.current_task()
        await super()._receive_message_loop()

    async def close(self) -> None:
        self.closing = True
        self._auto_reconnect = False
        try:
            if self.receive_task is not None:
                self.receive_task.cancel()
                with suppress(asyncio.CancelledError):
                    await self.receive_task
        finally:
            self.receive_task = None
            await self._disconnect()


class LarkInk(ChannelInk[LarkOutboundMessage]):
    """Lark Open API transport, routing the SDK's requests through this ink's own
    pooled HTTPX2 client while it is entered."""

    app_id: str
    app_secret: SecretStr
    client: lark.Client
    # `client`'s own Config — the key this ink's requests route by in `pools`.
    config: Config
    http: httpx2.AsyncClient | None

    def __init__(self, app_id: str, app_secret: SecretStr) -> None:
        self.app_id = app_id
        self.app_secret = app_secret
        self.client = (
            lark.Client.builder()
            .app_id(app_id)
            .app_secret(app_secret.get_secret_value())
            .build()
        )
        config = self.client.config
        if config is None:
            raise ValueError("LarkInk: lark.Client was built without a Config")
        self.config = config
        self.http = None

    async def __aenter__(self) -> Self:
        """Open this ink's own pooled client and route the SDK calls its
        `lark.Client` makes onto it (see `pooled_aexecute`)."""
        self.http = httpx2.AsyncClient()
        pools[self.config] = self.http
        Transport.aexecute = staticmethod(pooled_aexecute)  # type: ignore[ty:invalid-assignment]
        return self

    async def __aexit__(self, *exc: object) -> None:
        del pools[self.config]
        if not pools:
            Transport.aexecute = staticmethod(SDK_AEXECUTE)
        if self.http is not None:
            await self.http.aclose()
            self.http = None

    async def inspect(self) -> LarkUserProfile:
        request = (
            BaseRequest.builder()
            .http_method(lark.HttpMethod.GET)
            .uri("/open-apis/bot/v3/info")
            .token_types({lark.AccessTokenType.TENANT})
            .build()
        )
        # Even the SDK's arequest performs synchronous token acquisition.
        response = await asyncio.to_thread(self.client.request, request)
        if not response.success():
            raise RuntimeError(
                f"LarkInk: inspect failed: {response.code} {response.msg}"
            )
        if response.raw is None or response.raw.content is None:
            raise RuntimeError("LarkInk: inspect failed, no bot info returned")
        bot = LarkBotInfoResponse.model_validate_json(response.raw.content).bot
        return LarkUserProfile(
            channel_user_id=bot.open_id,
            name=bot.app_name,
            avatar_url=bot.avatar_url,
        )

    async def get_user_profile(self, user_id: str) -> LarkUserProfile:
        try:
            request = (
                GetUserRequest.builder()
                .user_id_type("open_id")
                .user_id(user_id)
                .build()
            )
            resp = await self.client.contact.v3.user.aget(request)  # type: ignore[ty:missing-union-attribute]
            if resp.success() and resp.data and resp.data.user:
                # The SDK user's own `user_id` is Lark's third id namespace
                # (granted by its own scope) — never ours: the registry keys
                # Lark by open_id, and on the schema `user_id` is the owner FK.
                attrs = {
                    key: value
                    for key, value in vars(resp.data.user).items()
                    if value is not None and key != "user_id"
                }
                profile = LarkUserProfile.model_validate(attrs)
                if profile.name:
                    return profile
            else:
                logger.warning(
                    "LarkInk: get_user_profile failed: %s %s",
                    resp.code,
                    resp.msg,
                )
        except Exception:
            logger.warning(
                "LarkInk: get_user_profile failed for %s", user_id, exc_info=True
            )
        return LarkUserProfile(channel_user_id=user_id, name=user_id)

    async def upload_media(self, data: bytes) -> str | None:
        request = (
            CreateImageRequest.builder()
            .request_body(
                CreateImageRequestBody.builder()
                .image_type("message")
                .image(io.BytesIO(data))
                .build()
            )
            .build()
        )
        try:
            resp = await self.client.im.v1.image.acreate(request)  # type: ignore[ty:missing-union-attribute]
            if resp.success() and resp.data and resp.data.image_key:
                return resp.data.image_key
            logger.warning("LarkInk: image upload failed: %s %s", resp.code, resp.msg)
        except Exception:
            logger.warning("LarkInk: image upload failed", exc_info=True)
        return None

    async def download_file(
        self, file: FileData, message_id: str
    ) -> AbstractAsyncContextManager[httpx2.Response]:
        if self.http is None:
            raise RuntimeError("Lark HTTP client is not open")
        request = (
            GetMessageResourceRequest.builder()
            .message_id(message_id)
            .file_key(file.file)
            .type("image" if isinstance(file, LarkImageResource) else "file")
            .build()
        )
        if request.uri is None:
            raise ValueError("Lark message resource request is missing its URI")
        # The SDK's aget buffers the entire file. Keep its authentication and
        # request encoding while streaming the body through the ink's pool.
        option = RequestOption()
        await asyncio.to_thread(verify, self.config, request, option)
        return self.http.stream(
            "GET",
            _build_url(self.config.domain, request.uri, request.paths),
            headers=_build_header(request, option, self.config),
            params=tuple(request.queries),
            follow_redirects=False,
            timeout=self.config.timeout,
        )

    async def get_group_name(self, chat_id: str) -> str | None:
        im = self.client.im
        if im is None:
            raise RuntimeError("Lark IM API is unavailable")
        response = await im.v1.chat.aget(
            GetChatRequest.builder().chat_id(chat_id).build()
        )
        if not response.success() or response.data is None:
            raise ValueError(
                f"Lark refused to read the group: {response.code} {response.msg}"
            )
        return response.data.name

    async def suggest_addresses(
        self, address: ChannelAddress, source_address: ChannelAddress | None = None
    ) -> list[ChannelAddress]:
        if source_address is not None:
            if source_address.channel_thread_id or source_address.chat_type == "thread":
                return []
            return [source_address]
        return [address]

    async def list_addresses(
        self,
        address: ChannelAddress,
        inside: str | None = None,
        *,
        private: bool = False,
    ) -> list[ChannelAddress]:
        """The bot's groups that the requester is in too, whose members read
        whatever lands there; nothing in one to open. Lark lists a group's members
        and never a member's groups, so listing asks each of the bot's groups."""
        if inside is not None:
            raise ValueError("A Lark group holds nothing to open.")
        groups: dict[str, str] = {}
        page_token = None
        while True:
            builder = ListChatRequest.builder().page_size(100)
            if page_token:
                builder = builder.page_token(page_token)
            resp = await self.client.im.v1.chat.alist(builder.build())  # type: ignore[ty:missing-union-attribute]
            if not resp.success() or resp.data is None:
                raise ValueError(
                    f"Lark refused to list the bot's groups: {resp.code} {resp.msg}"
                )
            groups.update(
                (chat.chat_id, chat.name or chat.chat_id)
                for chat in resp.data.items or []
                if chat.chat_id
            )
            if not resp.data.has_more:
                break
            page_token = resp.data.page_token
        present = await asyncio.gather(
            *(self.has_member(chat_id, address.user_id) for chat_id in groups)
        )
        return [
            ChannelAddress(
                channel_tentacle_id=address.channel_tentacle_id,
                chat_type="group",
                chat_id=chat_id,
                user_id=address.user_id,
                shared=True,
                metadata={"name": name},
            )
            for (chat_id, name), here in zip(groups.items(), present, strict=True)
            if here
        ]

    async def has_member(self, chat_id: str, user_id: str) -> bool:
        """Whether `user_id` is in a group the bot is in, read a page of members
        at a time. Lark refuses the listing for a group the bot is not in."""
        page_token = None
        while True:
            builder = (
                GetChatMembersRequest.builder()
                .chat_id(chat_id)
                .member_id_type("open_id")
                .page_size(100)
            )
            if page_token:
                builder = builder.page_token(page_token)
            resp = await self.client.im.v1.chat_members.aget(builder.build())  # type: ignore[ty:missing-union-attribute]
            if not resp.success() or resp.data is None:
                raise ValueError(
                    f"Lark refused to list that group's members: {resp.code} {resp.msg}"
                )
            if any(member.member_id == user_id for member in resp.data.items or []):
                return True
            if not resp.data.has_more:
                return False
            page_token = resp.data.page_token

    async def prepare_address(
        self,
        address: ChannelAddress,
        source_address: ChannelAddress | None = None,
        *,
        private: bool = False,
    ) -> ChannelAddress:
        if address == source_address and address.chat_type in {"dm", "group"}:
            return address
        if address.chat_type == "dm" and not address.chat_id and not address.shared:
            return address
        if address.chat_type != "group" or not address.chat_id:
            raise ValueError(
                "Lark starts a thread in the current chat, in your one-to-one "
                "chat, or in a group you and the bot are both in."
            )
        if not await self.has_member(address.chat_id, address.user_id):
            raise ValueError("You are not in that Lark group.")
        return replace(address, shared=True)

    async def open_dm(self, user_id: str, opener: str | None = None) -> str | None:
        """A user's own open_id is their 1:1 chat id, so nothing has to be opened."""
        return user_id or None

    async def send_file(
        self,
        address: ChannelAddress,
        attachment: OutboundAttachment,
        *,
        reply_to: str | None = None,
    ) -> IMMessageID | None:
        if self.http is None:
            raise RuntimeError("Lark HTTP client is not open")
        if attachment.media_type.startswith("image/"):
            request = CreateImageRequest.builder().build()
            kind = "image"
            fields = {"image_type": "message"}
        else:
            request = CreateFileRequest.builder().build()
            kind = "file"
            fields = {"file_type": "stream", "file_name": attachment.name}
        if request.uri is None:
            raise ValueError("Lark upload request is missing its URI")

        # HTTPX's files= encoder reads synchronously. Match the SDK's multipart
        # layout with the original filename in a form field, never a header.
        boundary = uuid7().hex
        prefix = "".join(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
            for name, value in fields.items()
        )
        opening = (
            f"{prefix}--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{kind}"; filename="upload"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        closing = f"\r\n--{boundary}--\r\n".encode()

        async def multipart() -> AsyncIterator[bytes]:
            yield opening
            async for chunk in attachment.chunks:
                yield chunk
            yield closing

        option = RequestOption()
        await asyncio.to_thread(verify, self.config, request, option)
        headers = _build_header(request, option, self.config)
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        headers["Content-Length"] = str(len(opening) + attachment.size + len(closing))
        response = await self.http.post(
            _build_url(self.config.domain, request.uri, request.paths),
            headers=headers,
            content=multipart(),
            timeout=self.config.timeout,
        )
        response.raise_for_status()
        match kind, response.json():
            case "image", {"code": 0, "data": {"image_key": str(key)}} if key:
                content = LarkImageContent(image_key=key)
            case "file", {"code": 0, "data": {"file_key": str(key)}} if key:
                content = LarkFileContent(file_key=key)
            case _, {"code": code, "msg": msg}:
                logger.warning("LarkInk: %s upload failed: %s %s", kind, code, msg)
                return None
            case _:
                logger.warning("LarkInk: %s upload was not confirmed", kind)
                return None
        message = LarkOutboundMessage(msg_type=kind, content=content.model_dump_json())
        chat_id = address.chat_id or address.user_id
        thread = address.channel_thread_id
        return await self.send_message(
            chat_id,
            address.chat_type,
            [message],
            channel_thread_id=thread or chat_id,
            reply_to=reply_to,
            reply_in_thread=bool(thread and thread.startswith("om_")),
        )

    @lark_logfire.instrument("lark.send_message", extract_args=["chat_id", "chat_type"])
    async def send_message(
        self,
        chat_id: str,
        chat_type: str,
        messages: list[LarkOutboundMessage],
        *,
        channel_thread_id: str,
        reply_to: str | None = None,
        reply_in_thread: bool = False,
    ) -> IMMessageID | None:
        # Read from the id we were handed, not from `chat_type`: a p2p address keys on
        # the person's open_id, and a topic reply inside one still does even though it
        # calls itself a thread. Lark's own prefixes are what the feelers already sort
        # `om_` replies by.
        receive_id_type = "open_id" if chat_id.startswith("ou_") else "chat_id"
        first_msg_id: IMMessageID | None = None
        if (
            not reply_to
            and chat_type == "thread"
            and channel_thread_id.startswith("om_")
        ):
            reply_to = channel_thread_id
        for msg in messages:
            try:
                if reply_to:
                    msg_id = await self.reply_message(
                        reply_to,
                        msg.msg_type,
                        msg.content,
                        reply_in_thread=reply_in_thread,
                    )
                    if not reply_in_thread:
                        reply_to = None
                else:
                    msg_id = await self._create_message(
                        chat_id,
                        receive_id_type,
                        msg.msg_type,
                        msg.content,
                    )
                first_msg_id = first_msg_id or msg_id
            except Exception:
                logger.warning("LarkInk: send_message failed", exc_info=True)
        return first_msg_id

    async def send_text_message(
        self,
        chat_id: str,
        chat_type: str,
        text: str,
        *,
        channel_thread_id: str,
        reply_to: str | None = None,
        reply_in_thread: bool = False,
    ) -> IMMessageID | None:
        return await self.send_message(
            chat_id,
            chat_type,
            [
                LarkOutboundMessage(
                    msg_type="text",
                    content=LarkTextContent(text=text).model_dump_json(),
                )
            ],
            reply_to=reply_to,
            channel_thread_id=channel_thread_id,
            reply_in_thread=reply_in_thread,
        )

    @lark_logfire.instrument("lark.create_stream_card", extract_args=False)
    async def create_stream_card(
        self,
        card_data: str,
        *,
        element_id: str,
    ) -> LarkStreamCard:
        request = (
            CreateCardRequest.builder()
            .request_body(
                CreateCardRequestBody.builder()
                .type("card_json")
                .data(card_data)
                .build()
            )
            .build()
        )
        # Let both the SDK exception and the API error reason surface to the
        # caller — swallowing them to None hid the real cause behind a generic
        # "failed to create card" upstream.
        resp = await self.client.cardkit.v1.card.acreate(request)  # type: ignore[ty:missing-union-attribute]
        if resp.success() and resp.data and resp.data.card_id:
            return LarkStreamCard(card_id=resp.data.card_id, element_id=element_id)
        raise RuntimeError(f"Lark create stream card failed: {resp.code} {resp.msg}")

    async def send_stream_card(
        self,
        chat_id: str,
        chat_type: str,
        card: LarkStreamCard,
        *,
        channel_thread_id: str,
        reply_to: str | None = None,
        reply_in_thread: bool = False,
    ) -> IMMessageID | None:
        msg = LarkOutboundMessage(
            msg_type="interactive",
            content=LarkCardReference(data={"card_id": card.card_id}).model_dump_json(),
        )
        return await self.send_message(
            chat_id,
            chat_type,
            [msg],
            reply_to=reply_to,
            channel_thread_id=channel_thread_id,
            reply_in_thread=reply_in_thread,
        )

    async def update_stream_card(
        self,
        card: LarkStreamCard,
        *,
        content: str,
        sequence: int,
    ) -> bool:
        with lark_logfire.span(
            "lark.update_stream_card", chars=len(content), sequence=sequence
        ):
            request = (
                ContentCardElementRequest.builder()
                .card_id(card.card_id)
                .element_id(card.element_id)
                .request_body(
                    ContentCardElementRequestBody.builder()
                    .uuid(str(uuid7()))
                    .content(content)
                    .sequence(sequence)
                    .build()
                )
                .build()
            )
            try:
                resp = await self.client.cardkit.v1.card_element.acontent(request)  # type: ignore[ty:missing-union-attribute]
                if resp.success():
                    return True
                logger.warning(
                    "LarkInk: update stream card failed: %s %s",
                    resp.code,
                    resp.msg,
                )
            except Exception:
                logger.warning("LarkInk: update stream card failed", exc_info=True)
            return False

    @lark_logfire.instrument("lark.finish_stream_card", extract_args=["sequence"])
    async def finish_stream_card(
        self,
        card: LarkStreamCard,
        *,
        sequence: int,
    ) -> bool:
        """Disable streaming_mode so the card settles (typewriter stops, the
        card becomes interactive). Best-effort: a failure only leaves the card
        locked until Lark's ~10 minute auto-timeout."""
        settings = LarkCardSettings(config={"streaming_mode": False}).model_dump_json()
        request = (
            SettingsCardRequest.builder()
            .card_id(card.card_id)
            .request_body(
                SettingsCardRequestBody.builder()
                .settings(settings)
                .uuid(str(uuid7()))
                .sequence(sequence)
                .build()
            )
            .build()
        )
        try:
            resp = await self.client.cardkit.v1.card.asettings(request)  # type: ignore[ty:missing-union-attribute]
            if resp.success():
                return True
            logger.warning(
                "LarkInk: finish stream card failed: %s %s",
                resp.code,
                resp.msg,
            )
        except Exception:
            logger.warning("LarkInk: finish stream card failed", exc_info=True)
        return False

    async def delete_message(self, message_id: str) -> None:
        request = DeleteMessageRequest.builder().message_id(message_id).build()
        im = self.client.im
        if im is None or im.v1 is None:
            raise RuntimeError("Lark messaging client is unavailable")
        response = await im.v1.message.adelete(request)
        if not response.success():
            raise RuntimeError(f"Lark recall failed: {response.code} {response.msg}")

    async def patch_card(self, message_id: str, content: str) -> bool:
        """Replace the card of an already-sent interactive message in place."""
        with lark_logfire.span("lark.patch_card", chars=len(content)):
            request = (
                PatchMessageRequest.builder()
                .message_id(message_id)
                .request_body(
                    PatchMessageRequestBody.builder().content(content).build()
                )
                .build()
            )
            try:
                resp = await self.client.im.v1.message.apatch(request)  # type: ignore[ty:missing-union-attribute]
                if resp.success():
                    return True
                logger.warning("LarkInk: patch card failed: %s %s", resp.code, resp.msg)
            except Exception:
                logger.warning("LarkInk: patch card failed", exc_info=True)
            return False

    async def _create_message(
        self,
        receive_id: str,
        receive_id_type: str,
        msg_type: str,
        content: str,
    ) -> IMMessageID | None:
        request = (
            CreateMessageRequest.builder()
            .receive_id_type(receive_id_type)
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(receive_id)
                .msg_type(msg_type)
                .content(content)
                .build()
            )
            .build()
        )
        resp = await self.client.im.v1.message.acreate(request)  # type: ignore[ty:missing-union-attribute]
        if not resp.success():
            logger.warning("LarkInk: create message failed: %s %s", resp.code, resp.msg)
            return None
        return resp.data.message_id if resp.data else None

    async def reply_message(
        self,
        message_id: str,
        msg_type: str,
        content: str,
        *,
        reply_in_thread: bool = False,
    ) -> IMMessageID | None:
        request = (
            ReplyMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                ReplyMessageRequestBody.builder()
                .msg_type(msg_type)
                .content(content)
                .reply_in_thread(reply_in_thread)
                .build()
            )
            .build()
        )
        resp = await self.client.im.v1.message.areply(request)  # type: ignore[ty:missing-union-attribute]
        if not resp.success():
            logger.warning("LarkInk: reply message failed: %s %s", resp.code, resp.msg)
            return None
        return resp.data.message_id if resp.data else None
