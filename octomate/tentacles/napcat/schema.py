"""NapCat wire shapes: OneBot frames, segments and senders, and their decoding."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Literal, NotRequired

from pydantic import (
    AliasGenerator,
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    Tag,
    TypeAdapter,
    model_validator,
)
from pydantic.alias_generators import to_camel
from typing_extensions import TypedDict

from octomate.schemas.events import MessageEvent
from octomate.schemas.files import OutboundAttachment
from octomate.schemas.segments import (
    AtData,
    AtSegment,
    FileData,
    FileSegment,
    MessageSegment,
    ReplySegment,
    Segment,
    TextSegment,
)
from octomate.schemas.user import UserProfile
from octomate.types.conversations import ChatType
from octomate.types.json import JsonObject


@dataclass(frozen=True)
class NapcatOutboundMessage:
    """One OneBot message: its segment array."""

    segments: list[JsonObject]
    attachment: OutboundAttachment | None = None  # Appended as the last OneBot segment.


class ActionResponse[DataT](BaseModel):
    """A typed OneBot action response from HTTP or the event socket."""

    model_config = ConfigDict(extra="ignore", coerce_numbers_to_str=True)

    status: str = ""
    retcode: int = 0
    data: DataT | None = None
    echo: str | None = None
    message: str | None = None
    wording: str | None = None


class ImageInfo(BaseModel):
    url: str | None = None


class FileUrl(BaseModel):
    url: str


class GroupInfo(BaseModel):
    group_name: str


class SentMessage(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True)

    message_id: str | None = None


class NapcatUserProfile(UserProfile):
    """A QQ user as `get_stranger_info` reports them, normalized onto `UserProfile`."""

    model_config = ConfigDict(
        alias_generator=AliasGenerator(validation_alias=to_camel),
        validate_by_alias=True,
        validate_by_name=True,
        extra="ignore",
        coerce_numbers_to_str=True,
        frozen=True,
    )

    name: str = Field(default="", validation_alias="nick")
    nickname: str | None = Field(default=None)
    gender: str | None = Field(default=None, validation_alias="sex")

    uid: str = ""
    qid: str = ""
    uin: str = ""
    long_nick: str = ""
    remark: str = ""

    @model_validator(mode="before")
    @classmethod
    def normalize(cls, data: JsonObject) -> JsonObject:
        if isinstance(data, dict):
            # `user_id` is popped, not kept: on the registry schema that name is
            # the owner FK, and the payload's value is the platform id.
            data["channel_user_id"] = (
                data.get("channel_user_id")
                or data.pop("user_id", None)
                or data.get("uin")
                or ""
            )
            if not data.get("nick") and not data.get("name"):
                data["name"] = (
                    data.get("card")
                    or data.get("nickname")
                    or data.get("remark")
                    or data.get("channel_user_id")
                    or ""
                )
            data.setdefault("nickname", data.get("nickname") or data.get("card"))
        return data


class NapcatSender(UserProfile):
    """The `sender` block of a OneBot message event."""

    model_config = ConfigDict(extra="ignore", coerce_numbers_to_str=True)

    nickname: str | None = None
    card: str = ""
    role: str = ""

    @model_validator(mode="before")
    @classmethod
    def normalize(cls, data: JsonObject) -> JsonObject:
        if isinstance(data, dict):
            # OneBot sender payloads carry the platform id as `user_id`; pop it
            # into channel_user_id so the owner-FK field never sees it.
            if "channel_user_id" not in data and (uid := data.pop("user_id", None)):
                data["channel_user_id"] = uid
            if not data.get("name"):
                data["name"] = data.get("card") or data.get("nickname") or ""
        return data


class NapcatAtData(AtData):
    """`AtData` read from OneBot's `qq` key."""

    model_config = ConfigDict(populate_by_name=True)

    user_id: str = Field(validation_alias="qq")


class NapcatAtSegment(Segment):
    """OneBot's `at` segment, whose target is `qq`."""

    type: Literal["at"] = "at"
    data: NapcatAtData

    def __str__(self) -> str:
        return f"@{self.data.name or self.data.user_id}"


class FaceData(TypedDict):
    id: str


class RecordData(TypedDict):
    file: str
    url: NotRequired[str | None]


class VideoData(TypedDict):
    file: str
    url: NotRequired[str | None]


class NapcatImageResource(FileData):
    """A QQ image identifier, resolved through the image API."""

    model_config = ConfigDict(extra="ignore")


class NapcatImageSegment(Segment):
    """The native OneBot image segment before normalization."""

    type: Literal["image"] = "image"
    data: NapcatImageResource


class NapcatFileData(TypedDict):
    file: str
    file_id: str
    file_size: NotRequired[int]


class NapcatFileSegment(Segment):
    type: Literal["file"] = "file"
    data: NapcatFileData


class NapcatFileResource(FileData):
    user_id: str = Field(description="Sender used to resolve a private file URL.")
    group_id: str | None = Field(
        default=None, description="Group used to resolve a group file URL."
    )


class GenericSegment(Segment):
    """Any segment type this channel does not model."""

    type: str
    data: JsonObject = Field(default_factory=dict)


class FaceSegment(Segment):
    """OneBot's `face` segment."""

    type: Literal["face"] = "face"
    data: FaceData


class RecordSegment(Segment):
    """OneBot's `record` (voice) segment."""

    type: Literal["record"] = "record"
    data: RecordData


class VideoSegment(Segment):
    """OneBot's `video` segment."""

    type: Literal["video"] = "video"
    data: VideoData


def segment_discriminator(raw: JsonObject | Segment) -> str:
    if isinstance(raw, dict):
        segment_type = raw.get("type", "")
    else:
        segment_type = getattr(raw, "type", "")
    if isinstance(segment_type, str) and segment_type in {
        "text",
        "at",
        "image",
        "file",
        "reply",
        "face",
        "record",
        "video",
    }:
        return segment_type
    return "__generic__"


NapcatMessageSegment = Annotated[
    Annotated[TextSegment, Tag("text")]
    | Annotated[NapcatAtSegment, Tag("at")]
    | Annotated[NapcatImageSegment, Tag("image")]
    | Annotated[NapcatFileSegment, Tag("file")]
    | Annotated[ReplySegment, Tag("reply")]
    | Annotated[FaceSegment, Tag("face")]
    | Annotated[RecordSegment, Tag("record")]
    | Annotated[VideoSegment, Tag("video")]
    | Annotated[GenericSegment, Tag("__generic__")],
    Discriminator(segment_discriminator),
]


class NapcatMessageEvent(BaseModel):
    """A OneBot `message` event, private or group."""

    model_config = ConfigDict(extra="ignore", coerce_numbers_to_str=True)

    post_type: Literal["message"] = "message"
    message_type: Literal["private", "group"]
    time: int = 0
    self_id: str = ""
    message_id: str
    user_id: str
    group_id: str = ""
    group_name: str | None = Field(
        default=None,
        description="The group name supplied by NapCat, when available.",
    )
    sender: NapcatSender = Field(default_factory=NapcatSender)
    message: list[NapcatMessageSegment] = Field(default_factory=list)
    raw_message: str = ""


class NapcatMetaEvent(BaseModel):
    """A OneBot heartbeat or lifecycle notification.

    The message pipeline only needs this envelope to discard connection-status
    notifications; their event-specific fields are ignored.
    """

    post_type: Literal["meta_event"] = "meta_event"
    meta_event_type: Literal["heartbeat", "lifecycle"]


def _inbound_discriminator(raw: JsonObject) -> str:
    if isinstance(raw, dict) and raw.get("post_type") == "message":
        return "message"
    if isinstance(raw, dict) and raw.get("post_type") == "meta_event":
        return "meta_event"
    return "response"


InboundFrame = Annotated[
    Annotated[NapcatMessageEvent, Tag("message")]
    | Annotated[NapcatMetaEvent, Tag("meta_event")]
    | Annotated[ActionResponse[JsonObject], Tag("response")],
    Discriminator(_inbound_discriminator),
]

inbound_adapter = TypeAdapter(InboundFrame)


def to_message_event(event: NapcatMessageEvent) -> MessageEvent:
    segments: list[MessageSegment] = []
    for seg in event.message:
        match seg:
            case NapcatAtSegment():
                segments.append(
                    AtSegment(data=AtData(user_id=seg.data.user_id, name=seg.data.name))
                )
            case NapcatImageSegment():
                segments.append(FileSegment(data=seg.data))
            case NapcatFileSegment():
                segments.append(
                    FileSegment(
                        data=NapcatFileResource(
                            file=seg.data["file_id"],
                            name=seg.data["file"],
                            size=seg.data.get("file_size", 0),
                            user_id=event.user_id,
                            group_id=event.group_id
                            if event.message_type == "group"
                            else None,
                        )
                    )
                )
            case TextSegment() | AtSegment() | ReplySegment():
                segments.append(seg)
    reply_id = next(
        (
            str(seg.data["id"])
            for seg in segments
            if isinstance(seg, ReplySegment) and seg.data.get("id")
        ),
        "",
    )
    # `message_type` is OneBot's own wire value and stays "private"; ours is "dm".
    chat_type: ChatType = "group" if event.message_type == "group" else "dm"
    chat_id = event.group_id if chat_type == "group" else event.user_id
    return MessageEvent(
        message_id=event.message_id,
        reply_id=reply_id,
        timestamp=float(event.time),
        user_id=event.user_id,
        chat_id=chat_id,
        chat_name=event.group_name if chat_type == "group" else None,
        chat_type=chat_type,
        shared=chat_type == "group",
        self_id=event.self_id,
        sender=event.sender,
        segments=segments,
        raw=event.raw_message,
    )
