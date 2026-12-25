"""Message segments: the typed pieces — text, mentions, images, markdown, replies,
reviews, files, cards — a message is made of on every platform."""

from __future__ import annotations

import mimetypes
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal, NotRequired, Self

from pydantic import (
    UUID7,
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    field_validator,
    model_validator,
    with_config,
)
from pydantic.json_schema import SkipJsonSchema
from pydantic_ai import BinaryContent
from pydantic_ai.messages import UserContent
from typing_extensions import TypedDict

from octomate.schemas.annotations import (
    InternalMessageAnnotations,
    MessageAnnotations,
    MessageQuote,
)
from octomate.schemas.comments import CommentData
from octomate.types.files import detect_media_type
from octomate.types.json import JsonObject, JsonValue


class TextData(TypedDict):
    """The text of a text segment."""

    text: str
    annotations: NotRequired[InternalMessageAnnotations]


class AtData(BaseModel):
    """The mentioned user's platform id, and a display name when known."""

    user_id: str
    name: str | None = None


class MarkdownData(TypedDict):
    """The markdown of a markdown segment."""

    text: str
    annotations: NotRequired[InternalMessageAnnotations]


class ReplyData(TypedDict):
    """The replied-to message's id, with its content and author when known."""

    id: str
    content: NotRequired[str]
    # Resolved platform author, when known; lets a reply address that user without
    # manufacturing a visible mention in the conversation.
    user_id: NotRequired[str]


class FileData(BaseModel):
    """A platform resource on ingress or local file for outbound uploads."""

    model_config = ConfigDict(extra="forbid")

    file: str
    name: str | None = None
    size: int = 0
    url: str | None = None
    summary: str | None = None
    media_type: str | None = Field(
        default=None, description="MIME type supplied by the platform, when known."
    )

    @field_validator("file", mode="before")
    @classmethod
    def coerce_path(cls, value: str | Path) -> str:
        return str(value.resolve()) if isinstance(value, Path) else value

    @property
    def path(self) -> Path:
        return Path(self.file)

    @property
    def is_image(self) -> bool:
        media_type = (
            self.media_type
            or mimetypes.guess_type(self.file)[0]
            or mimetypes.guess_type(self.name or "")[0]
        )
        return bool(media_type and media_type.startswith("image/"))


class StoredFileData(BaseModel):
    """An owner-scoped reference to a file in durable storage."""

    model_config = ConfigDict(extra="forbid")

    file_id: UUID7


@with_config(ConfigDict(extra="forbid"))
@dataclass(frozen=True, kw_only=True)
class HabitatFileData:
    """A live file in the originating thread's workspace or attachment volume."""

    thread_id: UUID7  # Source thread, even for delivery to another conversation.
    volume_id: UUID7  # Volume selected by the source workspace.
    relative_path: PurePosixPath  # Relative to the volume root inside the habitat.

    def __post_init__(self) -> None:
        if (
            self.relative_path.is_absolute()
            or ".." in self.relative_path.parts
            or not self.relative_path.parts
            or "\x00" in str(self.relative_path)
        ):
            raise ValueError("Habitat file paths must stay within their volume")


class CardData(BaseModel):
    """A platform-native card payload as JSON."""

    payload: JsonObject


class Segment(BaseModel):
    """Base class for all message segments."""

    def __str__(self) -> str:
        return f"[{getattr(self, 'type', 'unknown')}]"

    @property
    def content(self) -> UserContent:
        return str(self)


class TextSegment(Segment):
    """Plain text content. Set data.text to the message text."""

    type: Literal["text"] = "text"
    data: TextData

    def __str__(self) -> str:
        return self.data["text"]


class AtSegment(Segment):
    """Mention/at a user. Set data.user_id to the user's platform ID (as string). Optionally set data.name."""

    type: Literal["at"] = "at"
    data: AtData

    def __str__(self) -> str:
        return f"@{self.data.name or self.data.user_id}"


class MarkdownSegment(Segment):
    """Markdown-formatted text. Set data.text to the markdown content.
    Platforms that support markdown render it natively; others strip it to plain text.
    Images can be embedded inline with `![alt](image_key)`; no separate file segment is needed."""

    type: Literal["markdown"] = "markdown"
    data: MarkdownData

    def __str__(self) -> str:
        return self.data["text"]


class ReplySegment(Segment):
    """Quote a message only if its own header contains `#msg:<id>`. Put this
    segment first and copy the entire handle, including `#msg:`, into data.id.
    A history row ID or another message's handle cannot identify the target.
    Only the first reply sets the target. Reply segments are omitted from the body."""

    type: Literal["reply"] = "reply"
    data: ReplyData

    @property
    def platform_message_id(self) -> str:
        return self.data["id"].removeprefix("#msg:")

    @model_validator(mode="after")
    def validate_target(self) -> Self:
        if not self.platform_message_id.strip():
            raise ValueError("Reply message ID must not be empty")
        return self

    def __str__(self) -> str:
        content = self.data.get("content")
        if content:
            return f"[reply: {self.data['id']}] {content}"
        return f"[reply: {self.data['id']}]"


class QuoteSegment(Segment):
    """A selected passage in an imported prompt. Each passage stays in the message
    body with its optional comment. The optional ID identifies the annotation
    and never sets a platform reply target."""

    type: Literal["quote"] = "quote"
    data: MessageQuote

    def __str__(self) -> str:
        quote = "> " + self.data.text.replace("\n", "\n> ")
        return f"{quote}\n{self.data.annotation}" if self.data.annotation else quote


class CommentSegment(Segment):
    """A comment on one file or one range, including the selected snapshot."""

    type: Literal["review"] = "review"
    data: CommentData

    def __str__(self) -> str:
        note = self.data
        path, source = note.target
        location = f"{path}:{note.range}" if note.range else path
        parts = [f"[Code review: {location} ({source}, revision {note.revision})]"]
        if note.range:
            parts.append("> " + note.range.excerpt.replace("\n", "\n> "))
        if note.comment:
            parts.append(note.comment)
        return "\n".join(parts)


class FileSegment(Segment):
    """An image or ordinary file referenced by location, stored ID, or habitat path."""

    type: Literal["file"] = "file"
    # Keep habitat references out of gateway tool schemas. Agents supply paths,
    # and the invocation determines the source thread and volume.
    data: FileData | StoredFileData | SkipJsonSchema[HabitatFileData]

    def __str__(self) -> str:
        if isinstance(self.data, StoredFileData):
            return f"[file: {self.data.file_id}]"
        if isinstance(self.data, HabitatFileData):
            return f"[file: {self.data.relative_path.name}]"
        return f"[file: {self.data.summary or self.data.name or 'file'} | {self.data.file}]"

    @property
    def content(self) -> UserContent:
        if (
            isinstance(self.data, FileData)
            and self.data.is_image
            and self.data.path.is_file()
        ):
            data = self.data.path.read_bytes()
            media_type = detect_media_type(data)
            if media_type and media_type.startswith("image/"):
                return BinaryContent(data=data, media_type=media_type)
        return str(self)


# Where a card keeps the words it shows. Slack hangs them off `text`, Lark off
# `content`, and both nest those under a title; the rest of a payload is layout —
# `tag`, `type`, `template` — which nobody reads off a screen. A button's `value` is
# not here on purpose: that is the callback the platform sends back, not what the
# button says.
CARD_TEXT_KEYS = frozenset({"text", "content", "title", "alt_text"})


class CardSegment(Segment):
    """A platform-native card. Set data.payload to the card JSON the platform
    renders."""

    type: Literal["card"] = "card"
    data: CardData

    def __str__(self) -> str:
        """`[card]` alone said only that something was there. What was on it is the
        part worth having: a card is where a decision gets asked for, and one nobody
        can read is a hole in the transcript at exactly that point.

        A card is a different shape on every platform, so this looks for the keys
        that carry words rather than for a structure — walked in the order the
        payload lays them out, which is the order they were shown in.
        """
        shown: list[str] = []
        stack: list[tuple[str, JsonValue]] = [("", self.data.payload)]
        while stack:
            key, node = stack.pop()
            if key in CARD_TEXT_KEYS and isinstance(node, str) and node:
                shown.append(node)
            elif isinstance(node, dict):
                stack.extend(reversed(list(node.items())))
            elif isinstance(node, list):
                stack.extend((key, item) for item in reversed(node))
        return "\n".join(["[card]", *shown])


MessageSegment = Annotated[
    TextSegment
    | AtSegment
    | MarkdownSegment
    | ReplySegment
    | CommentSegment
    | FileSegment
    | CardSegment
    | SkipJsonSchema[QuoteSegment],
    Discriminator("type"),
]


def replace_attachments_with_limit_notice(
    segments: list[MessageSegment],
    *,
    limit: Literal["count", "size", "policy", "reference"] = "count",
) -> None:
    """Skip a batch, unsupported channel references, or remaining oversized uploads."""
    kept: list[MessageSegment] = []
    skipped: list[str] = []
    for segment in segments:
        match segment:
            case FileSegment() if limit == "count":
                continue
            case FileSegment(data=FileData() as resource) if limit != "reference":
                skipped.append(resource.name or f"Attachment {len(skipped) + 1}")
            case FileSegment(data=StoredFileData() | HabitatFileData()) if limit in (
                "policy",
                "reference",
            ):
                skipped.append(f"Attachment {len(skipped) + 1}")
            case _:
                kept.append(segment)
    count = len(segments) - len(kept)
    if not count:
        return
    if limit == "count":
        skipped = [f"{count} attachments"]
    for index, segment in enumerate(kept):
        if isinstance(segment, (TextSegment, MarkdownSegment)):
            text = segment.model_copy(deep=True)
            kept[index] = text
            break
    else:
        text = TextSegment(data={"text": ""})
        kept.append(text)
    annotations = text.data.get("annotations") or MessageAnnotations(
        source="channel", raw=text.data["text"]
    )
    note = (
        "Attachment skipped by channel policy."
        if limit in ("policy", "reference")
        else f"Attachment {limit} limit exceeded."
    )
    for index, name in enumerate(skipped, 1):
        if any(ref.path == name for ref in annotations.references):
            name = f"{name} ({index})"
        annotations.reference(name, "Unimported attachment", note=note)
    text.data["annotations"] = annotations
    segments[:] = kept
