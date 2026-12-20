"""NapCat translation: OneBot frames to `MessageEvent`, segments to OneBot messages."""

from __future__ import annotations

import logging

from octomate.schemas.events import MessageEvent
from octomate.schemas.segments import (
    AtSegment,
    FileSegment,
    MarkdownSegment,
    MessageSegment,
    TextSegment,
)
from octomate.tentacles.channel import Chromo
from octomate.tentacles.napcat.schema import (
    ActionResponse,
    NapcatMessageEvent,
    NapcatOutboundMessage,
    inbound_adapter,
    to_message_event,
)
from octomate.types.json import JsonObject
from octomate.utils import strip_markdown

logger = logging.getLogger(__name__)


class NapcatChromo(Chromo[str | bytes, NapcatOutboundMessage]):
    """NapCat translation: message frames decoded, action echoes dropped, outbound
    markdown stripped to plain text."""

    async def sip(self, raw: str | bytes) -> MessageEvent | None:
        try:
            frame = inbound_adapter.validate_json(raw)
        except Exception:
            logger.warning("NapcatChromo: failed to parse frame", exc_info=True)
            return None

        if isinstance(frame, ActionResponse):
            return None
        if not isinstance(frame, NapcatMessageEvent):
            return None
        return to_message_event(frame)

    def outbound_markdown(self, text: str) -> list[NapcatOutboundMessage]:
        stripped = strip_markdown(text)
        if not stripped:
            return []
        return [
            NapcatOutboundMessage(
                segments=[{"type": "text", "data": {"text": stripped}}]
            )
        ]

    async def outbound_segments(
        self, segments: list[MessageSegment]
    ) -> list[NapcatOutboundMessage]:
        """Convert non-file segments to a single OneBot message."""
        onebot: list[JsonObject] = []
        for seg in segments:
            match seg:
                case TextSegment() | MarkdownSegment():
                    text = strip_markdown(seg.data["text"])
                    if text:
                        onebot.append({"type": "text", "data": {"text": text}})
                case AtSegment():
                    onebot.append({"type": "at", "data": {"qq": seg.data.user_id}})
                case FileSegment():
                    raise ValueError("File segments require an authorized upload")
                case _:
                    text = str(seg)
                    if text:
                        onebot.append({"type": "text", "data": {"text": text}})
        if not onebot:
            return []
        return [NapcatOutboundMessage(segments=onebot)]
