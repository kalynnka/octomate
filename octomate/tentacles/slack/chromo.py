"""Slack translation: message events to `MessageEvent`, markdown to Slack messages."""

from __future__ import annotations

import logging
import re
import time
from urllib.parse import urlsplit

from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.events import MessageEvent
from octomate.schemas.segments import (
    AtData,
    AtSegment,
    FileSegment,
    MessageSegment,
    ReplySegment,
    TextSegment,
)
from octomate.tentacles.channel import Chromo
from octomate.tentacles.slack.schema import (
    SlackFileResource,
    SlackMessageEvent,
    SlackOutboundMessage,
    SlackThreadContext,
    slack_message_adapter,
)
from octomate.types.conversations import ChatType

logger = logging.getLogger(__name__)

AT_RE = re.compile(r"<@(U[A-Z0-9]+)>")


class SlackChromo(Chromo[SlackMessageEvent, SlackOutboundMessage]):
    """Slack translation: `<@U…>` mentions mapped both ways, thread replies keyed
    on `thread_ts`. Group-main messages stay in the main ledger until routing
    creates a task destination."""

    async def sip(self, raw: SlackMessageEvent) -> MessageEvent | None:
        try:
            raw = slack_message_adapter.validate_python(raw)
            channel_type = raw.get("channel_type", "")
            message_id = raw.get("ts", "")
            thread_ts = raw.get("thread_ts", "")
            thread_id = thread_ts if thread_ts and thread_ts != message_id else None
            text: str = raw.get("text", "")

            shared = channel_type not in {"im", "app_home"}
            chat_type: ChatType = "group" if shared else "dm"
            if thread_id:
                chat_type = "thread"

            segments: list[MessageSegment] = []
            if text:
                cursor = 0
                for match in AT_RE.finditer(text):
                    if match.start() > cursor:
                        segments.append(
                            TextSegment(data={"text": text[cursor : match.start()]})
                        )
                    segments.append(AtSegment(data=AtData(user_id=match.group(1))))
                    cursor = match.end()
                if cursor < len(text):
                    segments.append(TextSegment(data={"text": text[cursor:]}))

            for file_info in raw.get("files", []):
                url = file_info.get("url_private", "")
                thumbnail_url = (
                    file_info.get("thumb_360")
                    or file_info.get("thumb_video")
                    or file_info.get("thumb_pdf")
                    or file_info.get("thumb_480")
                    or file_info.get("thumb_720")
                    or file_info.get("thumb_800")
                    or file_info.get("thumb_960")
                    or file_info.get("thumb_1024")
                    or file_info.get("thumb_160")
                    or file_info.get("thumb_80")
                    or file_info.get("thumb_64")
                )
                segments.append(
                    FileSegment(
                        data=SlackFileResource(
                            file=url,
                            name=file_info.get("name")
                            or urlsplit(url).path.rsplit("/", 1)[-1]
                            or "file",
                            size=file_info.get("size", 0),
                            media_type=file_info.get("mimetype")
                            or "application/octet-stream",
                            thumbnail_url=thumbnail_url,
                        )
                    )
                )

            reply_id = ""
            if thread_ts and thread_ts != message_id:
                reply_id = thread_ts
                segments.insert(0, ReplySegment(data={"id": thread_ts}))

            return MessageEvent(
                message_id=message_id,
                channel_thread_id=thread_id,
                reply_id=reply_id,
                timestamp=float(message_id) if message_id else time.time(),
                user_id=raw.get("user", ""),
                chat_id=raw.get("channel", ""),
                chat_type=chat_type,
                shared=shared,
                segments=segments,
                raw=slack_message_adapter.dump_json(raw).decode(),
            )
        except Exception:
            logger.warning("SlackChromo: failed to decode event", exc_info=True)
            return None

    def outbound_markdown(self, text: str) -> list[SlackOutboundMessage]:
        return [SlackOutboundMessage(text=text, markdown_text=text)] if text else []

    async def outbound_segments(
        self, segments: list[MessageSegment]
    ) -> list[SlackOutboundMessage]:
        # `<@U…>` is the only token Slack renders as a real mention (inverse of
        # `AT_RE`); everything else flattens to its markdown text form.
        return self.outbound_markdown(
            "\n\n".join(
                f"<@{seg.data.user_id}>" if isinstance(seg, AtSegment) else str(seg)
                for seg in segments
            )
        )

    def thread_context(self, address: ChannelAddress) -> SlackThreadContext:
        return SlackThreadContext(
            thread_ts=address.channel_thread_id or "",
            recipient_user_id=address.user_id or None,
        )
