"""Slack Web API client: messages, file uploads and `chat.startStream` streaming."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import replace
from typing import Self

import aiohttp
import httpx2
from pydantic import SecretStr
from slack_sdk.errors import SlackApiError, SlackClientError
from slack_sdk.models.messages.chunk import Chunk
from slack_sdk.web.async_chat_stream import AsyncChatStream
from slack_sdk.web.async_client import AsyncWebClient

from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.files import OutboundAttachment
from octomate.schemas.segments import FileData
from octomate.telemetry import slack_logfire
from octomate.tentacles.channel import (
    ChannelInk,
)
from octomate.tentacles.feelers.output import IMMessageID, MarkdownChunker
from octomate.tentacles.slack.schema import (
    SlackBlock,
    SlackFileResource,
    SlackOutboundMessage,
    SlackPostMessageKwargs,
    SlackUpdateMessageKwargs,
    SlackUserProfile,
)

logger = logging.getLogger(__name__)


STREAM_BUFFER_SIZE = 1024
LONG_MARKDOWN_FILENAME = "octomate-response.md"
LONG_MARKDOWN_NOTE = (
    "Response was too long for a Slack message, so I uploaded it as a Markdown file."
)

SLACK_MARKDOWN_TEXT_LIMIT = 12_000
SLACK_MARKDOWN_CHUNKER = MarkdownChunker(limit=SLACK_MARKDOWN_TEXT_LIMIT)

# What a thread can be started in besides a DM. Listing them takes the bot's
# `channels:read` and `groups:read`.
THREAD_PARENT_TYPES = "public_channel,private_channel"


class SlackInk(ChannelInk[SlackOutboundMessage]):
    """Pool Slack SDK calls and streamed file transfers for the channel lifetime."""

    http: httpx2.AsyncClient

    def __init__(self, bot_token: SecretStr) -> None:
        self.bot_token = bot_token
        token = bot_token.get_secret_value()
        self.client = AsyncWebClient(token=token)

    async def __aenter__(self) -> Self:
        """Open the pooled aiohttp session every Web API call rides on. Without
        a running session slack_sdk opens a fresh connection — TCP + TLS
        handshake — per call, which priced every streaming flush at a full
        connection setup."""
        self.http = httpx2.AsyncClient()
        self.client.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=self.client.timeout)
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.http.aclose()
        if self.client.session is not None:
            await self.client.session.close()
            self.client.session = None

    async def inspect(self) -> SlackUserProfile:
        resp = await self.client.auth_test()
        bot_user_id = resp.get("user_id", "")
        user_resp = await self.client.users_info(user=bot_user_id)
        user = user_resp.get("user", {})
        profile = user.get("profile", {})
        return SlackUserProfile(
            channel_user_id=bot_user_id,
            name=profile.get("real_name") or user.get("real_name", bot_user_id),
            nickname=profile.get("display_name") or None,
            title=profile.get("title") or None,
        )

    async def get_group_name(self, chat_id: str) -> str:
        response = await self.client.conversations_info(channel=chat_id)
        channel = response["channel"]
        if not isinstance(channel, dict):
            raise ValueError("Slack returned no group")
        name = channel.get("name")
        if not isinstance(name, str):
            raise ValueError("Slack returned a group without a name")
        return name

    async def suggest_addresses(
        self, address: ChannelAddress, source_address: ChannelAddress | None = None
    ) -> list[ChannelAddress]:
        if source_address is not None:
            if source_address.channel_thread_id or source_address.chat_type == "thread":
                # No thread holds another, but the DM a DM thread is in holds a new one.
                return [address] if source_address.chat_id.startswith("D") else []
            return [source_address]
        return [address]

    async def list_addresses(
        self,
        address: ChannelAddress,
        inside: str | None = None,
        *,
        private: bool = False,
    ) -> list[ChannelAddress]:
        """The channels the requester and the bot are both in, whose members read
        whatever lands there. A workspace has the one level, so nothing listed can
        be opened."""
        if inside is not None:
            raise ValueError("A Slack channel holds nothing to open.")
        return [
            ChannelAddress(
                channel_tentacle_id=address.channel_tentacle_id,
                chat_type="group",
                chat_id=channel_id,
                user_id=address.user_id,
                shared=True,
                metadata={"name": name},
            )
            for channel_id, name in (await self.channels_with(address.user_id)).items()
        ]

    async def channels_with(self, user_id: str) -> dict[str, str]:
        """The public and private channels the bot and `user_id` are both in, as
        id to name.

        Slack never says whether the bot is in a channel it lists for someone else,
        so each side is listed and the two are intersected."""
        mine: dict[str, str] = {}
        theirs: set[str] = set()
        try:
            async for page in await self.client.users_conversations(
                types=THREAD_PARENT_TYPES, exclude_archived=True, limit=200
            ):
                mine.update(
                    (channel["id"], channel["name"])
                    for channel in page.get("channels", [])
                )
            async for page in await self.client.users_conversations(
                user=user_id,
                types=THREAD_PARENT_TYPES,
                exclude_archived=True,
                limit=200,
            ):
                theirs.update(channel["id"] for channel in page.get("channels", []))
        except SlackApiError as error:
            detail = error.response.get("error")
            if needed := error.response.get("needed"):
                detail = f"{detail}, needs {needed}"
            raise ValueError(f"Slack refused to list channels: {detail}.") from error
        return {
            channel_id: name
            for channel_id, name in mine.items()
            if channel_id in theirs
        }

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
                "Slack starts a thread in the current chat, in your DM, or in a "
                "channel you and the bot are both in."
            )
        if address.chat_id not in await self.channels_with(address.user_id):
            raise ValueError("You and the bot are not both in that Slack channel.")
        # A thread in a channel is read by its members, private channel or not.
        return replace(address, shared=True)

    async def open_dm(self, user_id: str, opener: str | None = None) -> str | None:
        """The `D…` channel id of the bot's 1:1 with `user_id`.

        `conversations.open` is idempotent — it returns the existing DM when there is
        one — so this never creates a second surface for the same pair.
        """
        try:
            resp = await self.client.conversations_open(users=user_id)
        except Exception:
            # Usually a missing `im:write` scope, which would otherwise degrade every
            # DM move with nothing to diagnose it by.
            logger.warning(
                "SlackInk: conversations.open failed for %s",
                user_id,
                exc_info=True,
            )
            return None
        channel = resp.get("channel") or {}
        channel_id = channel.get("id")
        return channel_id if isinstance(channel_id, str) and channel_id else None

    async def get_user_profile(self, user_id: str) -> SlackUserProfile:
        try:
            resp = await self.client.users_info(user=user_id)
            user = resp.get("user", {})
            profile = user.get("profile", {})
            return SlackUserProfile(
                channel_user_id=user_id,
                name=profile.get("real_name") or user.get("real_name", user_id),
                nickname=profile.get("display_name") or None,
                title=profile.get("title") or None,
            )
        except Exception:
            logger.warning(
                "SlackInk: get_user_profile failed for %s", user_id, exc_info=True
            )
            return SlackUserProfile(channel_user_id=user_id, name=user_id)

    async def upload_media(self, data: bytes) -> str | None:
        try:
            resp = await self.client.files_upload_v2(content=data, filename="image.png")
            file_info = resp.get("file", {})
            url = file_info.get("permalink") or file_info.get("url_private")
            return url if isinstance(url, str) else None
        except Exception:
            logger.warning("SlackInk: upload_media failed", exc_info=True)
            return None

    async def download_file(
        self, file: FileData, message_id: str
    ) -> AbstractAsyncContextManager[httpx2.Response]:
        return self.http.stream(
            "GET",
            file.file,
            headers={"Authorization": f"Bearer {self.bot_token.get_secret_value()}"},
            follow_redirects=True,
        )

    def thumbnail_resource(self, file: FileData) -> FileData | None:
        if not isinstance(file, SlackFileResource) or not file.thumbnail_url:
            return None
        if not file.thumbnail_url.startswith(
            ("https://files.slack.com/", "https://files.slack-gov.com/")
        ):
            return None
        return FileData(file=file.thumbnail_url)

    async def send_file(
        self,
        address: ChannelAddress,
        attachment: OutboundAttachment,
        *,
        reply_to: str | None = None,
    ) -> IMMessageID | None:
        thread = address.channel_thread_id if address.chat_type == "thread" else None
        try:
            upload = await self.client.files_getUploadURLExternal(
                filename=attachment.name, length=attachment.size
            )
            url = upload.get("upload_url")
            file_id = upload.get("file_id")
            if not isinstance(url, str) or not isinstance(file_id, str):
                return None

            # files_upload_v2 buffers the entire file before requesting this URL.
            response = await self.http.post(
                url,
                content=attachment.chunks,
                headers={
                    "Content-Length": str(attachment.size),
                    "Content-Type": "application/octet-stream",
                },
                timeout=self.client.timeout,
            )
            if response.status_code != 200:
                logger.warning(
                    "SlackInk: file upload returned %d", response.status_code
                )
                return None

            completed = await self.client.files_completeUploadExternal(
                files=[{"id": file_id, "title": attachment.name}],
                channel_id=address.chat_id or address.user_id,
                thread_ts=reply_to or thread,
            )
        except (SlackClientError, httpx2.HTTPError):
            logger.warning("SlackInk: send_file failed", exc_info=True)
            return None
        match completed.get("files"):
            case [{"id": confirmed}] if confirmed == file_id:
                return file_id
            case _:
                return None

    async def send_message(
        self,
        chat_id: str,
        chat_type: str,
        messages: list[SlackOutboundMessage],
        *,
        channel_thread_id: str,
        reply_to: str | None = None,
        reply_in_thread: bool = False,
    ) -> IMMessageID | None:
        first_msg_id: IMMessageID | None = None
        thread = channel_thread_id if chat_type == "thread" else None
        thread_ts = reply_to or thread
        for msg in messages:
            try:
                markdown_text = msg.markdown_text or msg.text
                if len(markdown_text) > SLACK_MARKDOWN_TEXT_LIMIT:
                    result = await self.upload_markdown_file(
                        channel=chat_id,
                        markdown_text=markdown_text,
                        thread_ts=thread_ts,
                    )
                    first_msg_id = first_msg_id or result
                else:
                    kwargs: SlackPostMessageKwargs = {
                        "channel": chat_id,
                        "text": msg.text,
                    }
                    if msg.blocks:
                        kwargs["blocks"] = msg.blocks
                    if thread_ts:
                        kwargs["thread_ts"] = thread_ts
                    resp = await self.client.chat_postMessage(**kwargs)
                    message_id = resp.get("ts")
                    first_msg_id = first_msg_id or (
                        message_id if isinstance(message_id, str) else None
                    )
            except Exception:
                logger.warning("SlackInk: send_message failed", exc_info=True)
            if not reply_in_thread:
                # Only the first message is the reply; the rest stay where it was sent.
                thread_ts = thread
        return first_msg_id

    # Marks where a stream opens, not a round-trip: `chat_stream` only builds the
    # `AsyncChatStream`, and `chat.startStream` is paid by the first append.
    # `task_display_mode` is what tells a plan stream from a text one.
    @slack_logfire.instrument(
        "slack.start_stream", extract_args=["channel", "task_display_mode"]
    )
    async def start_stream(
        self,
        channel: str,
        thread_ts: str,
        *,
        recipient_user_id: str | None = None,
        recipient_team_id: str | None = None,
        task_display_mode: str | None = None,
    ) -> AsyncChatStream:
        return await self.client.chat_stream(
            buffer_size=STREAM_BUFFER_SIZE,
            channel=channel,
            thread_ts=thread_ts,
            recipient_user_id=recipient_user_id,
            recipient_team_id=recipient_team_id,
            task_display_mode=task_display_mode,
        )

    async def append_stream(
        self,
        stream: AsyncChatStream,
        markdown_text: str,
    ) -> None:
        with slack_logfire.span("slack.append_stream", chars=len(markdown_text)):
            for chunk in SLACK_MARKDOWN_CHUNKER.chunk(markdown_text):
                # `chunks=()` forces slack-sdk to flush its internal text buffer.
                await stream.append(markdown_text=chunk, chunks=())

    async def append_stream_chunks(
        self,
        stream: AsyncChatStream,
        chunks: list[Chunk],
    ) -> None:
        with slack_logfire.span("slack.append_stream_chunks", chunks=len(chunks)):
            await stream.append(chunks=chunks)

    @asynccontextmanager
    async def open_stream(
        self,
        channel: str,
        thread_ts: str,
        *,
        recipient_user_id: str | None = None,
        recipient_team_id: str | None = None,
        task_display_mode: str | None = None,
    ) -> AsyncGenerator[AsyncChatStream]:
        stream = await self.start_stream(
            channel,
            thread_ts,
            recipient_user_id=recipient_user_id,
            recipient_team_id=recipient_team_id,
            task_display_mode=task_display_mode,
        )
        try:
            yield stream
        finally:
            try:
                await self.stop_stream(stream)
            except Exception:
                logger.warning("SlackInk: failed to stop stream", exc_info=True)

    @slack_logfire.instrument("slack.stop_stream", extract_args=False)
    async def stop_stream(
        self,
        stream: AsyncChatStream,
        *,
        markdown_text: str | None = None,
    ) -> IMMessageID | None:
        if markdown_text and len(markdown_text) > SLACK_MARKDOWN_TEXT_LIMIT:
            await self.append_stream(stream, markdown_text)
            markdown_text = None
        resp = await stream.stop(markdown_text=markdown_text)
        message_id = resp.get("ts")
        return message_id if isinstance(message_id, str) else None

    async def stream_markdown(
        self,
        channel: str,
        thread_ts: str,
        markdown_text: str,
        *,
        recipient_user_id: str | None = None,
        recipient_team_id: str | None = None,
    ) -> IMMessageID | None:
        if len(markdown_text) > SLACK_MARKDOWN_TEXT_LIMIT:
            return await self.upload_markdown_file(
                channel=channel,
                markdown_text=markdown_text,
                thread_ts=thread_ts,
            )
        stream = await self.start_stream(
            channel,
            thread_ts,
            recipient_user_id=recipient_user_id,
            recipient_team_id=recipient_team_id,
        )
        return await self.stop_stream(stream, markdown_text=markdown_text)

    async def upload_image(
        self,
        *,
        channel: str,
        data: bytes,
        filename: str,
        thread_ts: str | None = None,
    ) -> IMMessageID | None:
        """Upload image bytes shared directly into the channel/thread."""
        resp = await self.client.files_upload_v2(
            channel=channel,
            content=data,
            filename=filename,
            thread_ts=thread_ts,
        )
        file_info = resp.get("file", {})
        file_id = (
            file_info.get("permalink")
            or file_info.get("url_private")
            or resp.get("file_id")
        )
        return file_id if isinstance(file_id, str) else None

    async def upload_markdown_file(
        self,
        *,
        channel: str,
        markdown_text: str,
        thread_ts: str | None = None,
        filename: str = LONG_MARKDOWN_FILENAME,
    ) -> IMMessageID | None:
        resp = await self.client.files_upload_v2(
            channel=channel,
            content=markdown_text,
            filename=filename,
            title="Octomate response",
            snippet_type="markdown",
            initial_comment=LONG_MARKDOWN_NOTE,
            thread_ts=thread_ts,
        )
        file_info = resp.get("file", {})
        file_id = (
            file_info.get("permalink")
            or file_info.get("url_private")
            or resp.get("file_id")
        )
        return file_id if isinstance(file_id, str) else None

    async def update_message(
        self,
        channel: str,
        message_id: str,
        text: str = "",
        blocks: list[SlackBlock] | None = None,
    ) -> bool:
        try:
            kwargs: SlackUpdateMessageKwargs = {
                "channel": channel,
                "ts": message_id,
                "text": text,
            }
            if blocks:
                kwargs["blocks"] = blocks
            await self.client.chat_update(**kwargs)
            return True
        except Exception:
            logger.warning("SlackInk: update_message failed", exc_info=True)
            return False

    async def set_assistant_status(
        self,
        channel: str,
        thread_ts: str,
        status: str,
    ) -> None:
        """Update the thread status; an empty string clears its running indicator."""
        try:
            with slack_logfire.span(
                "slack.set_assistant_status",
                channel=channel,
                thread_ts=thread_ts,
                status=status,
            ):
                await self.client.assistant_threads_setStatus(
                    channel_id=channel, thread_ts=thread_ts, status=status
                )
        except Exception:
            # A clear that fails leaves the thread showing the app as still running.
            log = logger.warning if not status else logger.debug
            log("SlackInk: set_assistant_status(%r) failed", status, exc_info=True)
