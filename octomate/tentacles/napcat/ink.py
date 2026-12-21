"""NapCat OneBot HTTP API client."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, aclosing

import httpx2
from pydantic import JsonValue, SecretStr

from octomate.network import PublicHTTPTransport
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.files import OutboundAttachment
from octomate.schemas.segments import FileData
from octomate.tentacles.channel import ChannelInk
from octomate.tentacles.feelers.output import IMMessageID
from octomate.tentacles.napcat.schema import (
    ActionResponse,
    FileUrl,
    GroupInfo,
    ImageInfo,
    NapcatFileResource,
    NapcatImageResource,
    NapcatOutboundMessage,
    NapcatUserProfile,
    SentMessage,
)
from octomate.types.json import JsonObject

logger = logging.getLogger(__name__)

QQ_IMAGE_ORIGINS = {
    httpx2.Origin("https://gchat.qpic.cn"),
    httpx2.Origin("https://multimedia.nt.qq.com.cn"),
}


class NapcatInk(ChannelInk[NapcatOutboundMessage]):
    """OneBot HTTP transport: private and group sends, stranger lookups and image
    fetches."""

    http_url: str
    access_token: SecretStr | None
    httpx: httpx2.AsyncClient
    downloads: httpx2.AsyncClient

    def __init__(self, http_url: str, access_token: SecretStr | None = None) -> None:
        self.http_url = str(http_url).rstrip("/")
        self.access_token = access_token
        headers: dict[str, str] = {}
        if access_token:
            headers["Authorization"] = f"Bearer {access_token.get_secret_value()}"
        self.httpx = httpx2.AsyncClient(base_url=self.http_url, headers=headers)
        self.downloads = httpx2.AsyncClient(
            transport=PublicHTTPTransport(), trust_env=False
        )

    async def __aexit__(self, *exc: object) -> None:
        results = await asyncio.gather(
            self.downloads.aclose(),
            self.httpx.aclose(),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result

    async def call_api[DataT](
        self,
        endpoint: str,
        payload: JsonObject,
        response_model: type[ActionResponse[DataT]],
        *,
        attachment: OutboundAttachment | None = None,
    ) -> DataT:
        if attachment is None:
            resp = await self.httpx.post(endpoint, json=payload)
        else:
            resp = await self.post_attachment(endpoint, payload, attachment)
        resp.raise_for_status()
        result = response_model.model_validate_json(resp.content)
        if result.status != "ok" or result.retcode != 0:
            raise RuntimeError(
                f"NapCat {endpoint} failed ({result.retcode}): "
                f"{result.message or result.wording or result.status}"
            )
        if result.data is None:
            raise ValueError(f"NapCat {endpoint} returned no data")
        return result.data

    async def post_attachment(
        self, endpoint: str, payload: JsonObject, attachment: OutboundAttachment
    ) -> httpx2.Response:
        """Stream the final OneBot segment's base64 value inside the JSON request."""
        segments = payload["message"]
        if not isinstance(segments, list):
            raise ValueError("NapCat attachments require a segment array")
        image = attachment.media_type.startswith("image/")
        data: JsonObject = {} if image else {"name": attachment.name}
        data["file"] = "base64://"
        segments.append({"type": "image" if image else "file", "data": data})
        # file is the last field, so a filename or reply containing base64:// is safe.
        prefix, suffix = (
            json.dumps(payload, ensure_ascii=False).encode().rsplit(b"base64://", 1)
        )
        prefix += b"base64://"

        async def body() -> AsyncIterator[bytes]:
            yield prefix
            carry = b""
            async for chunk in attachment.chunks:
                block = carry + chunk
                end = len(block) - len(block) % 3
                if end:
                    yield base64.b64encode(memoryview(block)[:end])
                carry = block[end:]
            if carry:
                yield base64.b64encode(carry)
            yield suffix

        length = len(prefix) + 4 * ((attachment.size + 2) // 3) + len(suffix)
        return await self.httpx.post(
            endpoint,
            content=body(),
            headers={"Content-Type": "application/json", "Content-Length": str(length)},
        )

    async def inspect(self) -> NapcatUserProfile:
        return await self.call_api(
            "/get_login_info", {}, ActionResponse[NapcatUserProfile]
        )

    async def get_user_profile(self, user_id: str) -> NapcatUserProfile:
        try:
            data = await self.call_api(
                "/get_stranger_info",
                {"user_id": user_id},
                ActionResponse[JsonObject],
            )
            data.setdefault("user_id", user_id)
            return NapcatUserProfile.model_validate(data)
        except Exception:
            logger.warning(
                "NapcatInk: get_user_profile failed for %s", user_id, exc_info=True
            )
            return NapcatUserProfile(channel_user_id=user_id, name=user_id)

    async def upload_media(self, data: bytes) -> str | None:
        return None

    async def get_group_name(self, chat_id: str) -> str:
        group = await self.call_api(
            "/get_group_info", {"group_id": chat_id}, ActionResponse[GroupInfo]
        )
        return group.group_name

    async def get_image_url(self, file: str) -> str | None:
        data = await self.call_api(
            "/get_image", {"file": file}, ActionResponse[ImageInfo]
        )
        return data.url

    async def download_file(
        self, file: FileData, message_id: str
    ) -> AbstractAsyncContextManager[httpx2.Response]:
        match file:
            case NapcatImageResource():
                url = file.url or await self.get_image_url(file.file)
            case NapcatFileResource():
                endpoint = (
                    "/get_group_file_url" if file.group_id else "/get_private_file_url"
                )
                payload: JsonObject = {"file_id": file.file}
                if file.group_id:
                    payload["group_id"] = file.group_id
                else:
                    payload["user_id"] = file.user_id
                result = await self.call_api(endpoint, payload, ActionResponse[FileUrl])
                url = result.url
            case _:
                raise ValueError("NapCat requires a native image or file resource")
        if not url:
            raise ValueError("NapCat could not resolve the attached file")
        target = httpx2.URL(url)
        if target.scheme not in {"http", "https"} or not target.host or target.userinfo:
            raise httpx2.InvalidURL("Invalid NapCat attachment URL")
        if (
            isinstance(file, NapcatImageResource)
            and target.origin not in QQ_IMAGE_ORIGINS
        ):
            raise httpx2.InvalidURL("Untrusted QQ image URL")
        # A fresh request keeps cookies from earlier downloads out of this one.
        request = httpx2.Request("GET", target)
        return aclosing(
            await self.downloads.send(request, stream=True, follow_redirects=False)
        )

    async def open_dm(self, user_id: str, opener: str | None = None) -> str | None:
        """A QQ user's own id is their private chat id, so nothing has to be opened."""
        return user_id or None

    async def send_file(
        self,
        address: ChannelAddress,
        attachment: OutboundAttachment,
        *,
        reply_to: str | None = None,
    ) -> IMMessageID | None:
        chat_id = address.chat_id or address.user_id
        return await self.send_message(
            chat_id,
            address.chat_type,
            [NapcatOutboundMessage(segments=[], attachment=attachment)],
            channel_thread_id=address.channel_thread_id or chat_id,
            reply_to=reply_to,
        )

    async def send_message(
        self,
        chat_id: str,
        chat_type: str,
        messages: list[NapcatOutboundMessage],
        *,
        channel_thread_id: str,
        reply_to: str | None = None,
        reply_in_thread: bool = False,
    ) -> IMMessageID | None:
        if chat_type not in {"dm", "group"}:
            raise ValueError("NapCat supports only group chats and DMs")
        first_msg_id: IMMessageID | None = None
        endpoint = "/send_private_msg" if chat_type == "dm" else "/send_group_msg"
        id_field = "user_id" if chat_type == "dm" else "group_id"
        for message in messages:
            segments: list[JsonValue] = [*message.segments]
            if reply_to:
                segments.insert(0, {"type": "reply", "data": {"id": reply_to}})
            payload: JsonObject = {
                id_field: chat_id,
                "message": segments,
            }
            data = await self.call_api(
                endpoint,
                payload,
                ActionResponse[SentMessage],
                attachment=message.attachment,
            )
            if data.message_id is None:
                raise ValueError(f"NapCat {endpoint} returned no message_id")
            first_msg_id = first_msg_id or data.message_id
        return first_msg_id
