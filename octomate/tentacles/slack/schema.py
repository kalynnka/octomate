from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Literal, NotRequired

from pydantic import (
    UUID7,
    ConfigDict,
    Field,
    Json,
    NonNegativeInt,
    TypeAdapter,
    with_config,
)
from pydantic.types import OnErrorOmit
from typing_extensions import TypedDict

from octomate.schemas.deferred import DeferredApproval, DeferredQuestion
from octomate.schemas.segments import FileData
from octomate.schemas.user import UserProfile
from octomate.types.json import JsonObject

NonEmptyStr = Annotated[str, Field(min_length=1)]
type SlackBlock = JsonObject


@with_config(ConfigDict(extra="allow"))
class SlackFileInfo(TypedDict, total=False):
    mimetype: str
    url_private: str
    name: str
    size: OnErrorOmit[NonNegativeInt]
    thumb_360: str | None
    thumb_video: str | None
    thumb_pdf: str | None
    thumb_480: str | None
    thumb_720: str | None
    thumb_800: str | None
    thumb_960: str | None
    thumb_1024: str | None
    thumb_160: str | None
    thumb_80: str | None
    thumb_64: str | None


class SlackFileResource(FileData):
    thumbnail_url: str | None = Field(
        default=None, description="Private Slack preview URL for this attachment."
    )


@with_config(ConfigDict(extra="allow"))
class SlackMessageEvent(TypedDict, total=False):
    type: Literal["message"]
    subtype: str
    bot_id: str
    user: str
    team: str
    team_id: str
    enterprise_id: str
    channel: str
    channel_type: str
    ts: str
    thread_ts: str
    text: str
    files: list[SlackFileInfo]


slack_message_adapter = TypeAdapter(SlackMessageEvent)


class SlackPostMessageKwargs(TypedDict):
    channel: str
    text: str
    blocks: NotRequired[list[SlackBlock]]
    thread_ts: NotRequired[str]


class SlackUpdateMessageKwargs(TypedDict):
    channel: str
    ts: str
    text: str
    blocks: NotRequired[list[SlackBlock]]


class SlackActionUser(TypedDict):
    id: NonEmptyStr


class SlackActionChannel(TypedDict):
    id: NonEmptyStr


class SlackActionMessage(TypedDict):
    ts: NonEmptyStr
    blocks: NotRequired[list[SlackBlock]]


class SlackApprovalActionValue(TypedDict):
    batch_id: UUID7
    approvals: Annotated[list[DeferredApproval], Field(min_length=1)]
    page: int
    decisions: dict[UUID7, bool]


class SlackQuestionActionValue(TypedDict):
    batch_id: UUID7
    questions: Annotated[list[DeferredQuestion], Field(min_length=1)]


class SlackApprovalBlockAction(TypedDict):
    action_id: NonEmptyStr
    value: Json[SlackApprovalActionValue]


class SlackQuestionBlockAction(TypedDict):
    action_id: NonEmptyStr
    value: Json[SlackQuestionActionValue]


class SlackPlainTextInputState(TypedDict, total=False):
    value: str | None


class SlackChoiceOption(TypedDict):
    value: str


class SlackChoiceState(TypedDict, total=False):
    # A radio list's pick, or a multi-select question's checked boxes.
    selected_option: SlackChoiceOption | None
    selected_options: list[SlackChoiceOption]


class SlackQuestionStateBlock(TypedDict, total=False):
    octomate_question_answer: SlackPlainTextInputState
    octomate_question_choice: SlackChoiceState


class SlackQuestionState(TypedDict):
    values: dict[str, SlackQuestionStateBlock]


class SlackApprovalActionBody(TypedDict):
    actions: Annotated[tuple[SlackApprovalBlockAction, ...], Field(min_length=1)]
    user: SlackActionUser
    channel: SlackActionChannel
    message: SlackActionMessage


class SlackQuestionActionBody(TypedDict):
    actions: Annotated[tuple[SlackQuestionBlockAction, ...], Field(min_length=1)]
    state: SlackQuestionState
    user: SlackActionUser
    channel: SlackActionChannel
    message: SlackActionMessage


@dataclass(frozen=True)
class SlackOutboundMessage:
    text: str
    markdown_text: str | None = None
    blocks: list[SlackBlock] | None = None


@dataclass(frozen=True)
class SlackThreadContext:
    thread_ts: str
    recipient_user_id: str | None = None
    recipient_team_id: str | None = None


class SlackUserProfile(UserProfile):
    channel_user_id: str = ""
    name: str = ""
    nickname: str | None = Field(default=None)
    title: str | None = None
