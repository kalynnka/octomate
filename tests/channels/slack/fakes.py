"""Slack channel test fakes: recording inks, a fake web client, and the
`SlackTentacle` builder the streaming/consume tests share."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Unpack, cast

from pydantic import SecretStr
from slack_sdk.models.messages.chunk import Chunk
from slack_sdk.web.async_chat_stream import AsyncChatStream

from octomate.config import SlackChannelConfig, SlackStreamConfig
from octomate.managers.deferred import DeferredActionManager
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.files import OutboundAttachment
from octomate.schemas.user import UserProfile
from octomate.tentacles.channel import ChannelInk
from octomate.tentacles.feelers.base import Feelers
from octomate.tentacles.feelers.output import (
    DefaultMarkdownFeeler,
    DefaultSegmentsFeeler,
)
from octomate.tentacles.siphon import Siphon
from octomate.types.json import JsonObject
from tentacles.slack import SlackChromo, SlackTentacle
from tentacles.slack.feelers.approvals import SlackApprovalFeeler
from tentacles.slack.feelers.artifacts import SlackArtifactFeeler
from tentacles.slack.feelers.oauth import SlackOAuthFeeler
from tentacles.slack.feelers.output import SlackTimelineFeeler
from tentacles.slack.feelers.questions import SlackAskQuestionFeeler
from tentacles.slack.feelers.status import SlackStatusFeeler
from tentacles.slack.ink import SlackInk as SlackInkType
from tentacles.slack.schema import (
    SlackBlock,
    SlackOutboundMessage,
    SlackPostMessageKwargs,
)
from tests.support.channels import FakeOctomate


@dataclass
class FakeSlackStream:
    appends: list[str] = field(default_factory=list)
    chunks: list[list[Chunk]] = field(default_factory=list)
    stopped: bool = False


@dataclass
class FakeSlackInk(ChannelInk[SlackOutboundMessage]):
    streams: list[dict[str, str | None]] = field(default_factory=list)
    stream_objects: list[FakeSlackStream] = field(default_factory=list)
    appends: list[str] = field(default_factory=list)
    stream_chunks: list[list[Chunk]] = field(default_factory=list)
    stops: list[str | None] = field(default_factory=list)
    finals: list[dict[str, str | None]] = field(default_factory=list)
    statuses: list[str] = field(default_factory=list)
    sent: list[tuple[str, str, list[SlackOutboundMessage], str | None, str]] = field(
        default_factory=list
    )
    uploads: list[tuple[str, bytes, str, str | None]] = field(default_factory=list)
    opened_dms: list[str] = field(default_factory=list)
    # Whether this workspace hands back a private chat; False is the open failing at
    # the moment of asking, usually a missing `im:write` scope.
    dm_opens: bool = True

    async def open_dm(self, user_id: str, opener: str | None = None) -> str | None:
        self.opened_dms.append(user_id)
        return f"D-{user_id}" if self.dm_opens else None

    async def inspect(self) -> UserProfile:
        return UserProfile(channel_user_id="bot", name="Bot")

    async def get_user_profile(self, user_id: str) -> UserProfile:
        return UserProfile(channel_user_id=user_id, name=user_id)

    async def upload_media(self, data: bytes) -> str | None:
        return None

    async def send_file(
        self,
        address: ChannelAddress,
        attachment: OutboundAttachment,
        *,
        reply_to: str | None = None,
    ) -> str:
        data = b"".join([chunk async for chunk in attachment.chunks])
        self.uploads.append(
            (address.chat_id, data, attachment.name, address.channel_thread_id)
        )
        return f"file-{len(self.uploads)}"

    async def start_stream(
        self,
        channel: str,
        thread_ts: str,
        *,
        recipient_user_id: str | None = None,
        recipient_team_id: str | None = None,
        task_display_mode: str | None = None,
    ) -> FakeSlackStream:
        stream = {
            "channel": channel,
            "thread_ts": thread_ts,
            "recipient_user_id": recipient_user_id,
            "recipient_team_id": recipient_team_id,
        }
        if task_display_mode is not None:
            stream["task_display_mode"] = task_display_mode
        self.streams.append(stream)
        stream_object = FakeSlackStream()
        self.stream_objects.append(stream_object)
        return stream_object

    @asynccontextmanager
    async def open_stream(
        self,
        channel: str,
        thread_ts: str,
        *,
        recipient_user_id: str | None = None,
        recipient_team_id: str | None = None,
        task_display_mode: str | None = None,
    ) -> AsyncGenerator[FakeSlackStream]:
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
            await self.stop_stream(stream)

    async def append_stream(self, stream: FakeSlackStream, markdown_text: str) -> None:
        stream.appends.append(markdown_text)
        self.appends.append(markdown_text)

    async def append_stream_chunks(
        self,
        stream: FakeSlackStream,
        chunks: list[Chunk],
    ) -> None:
        stream.chunks.append(chunks)
        self.stream_chunks.append(chunks)

    async def stop_stream(
        self,
        stream: FakeSlackStream,
        *,
        markdown_text: str | None = None,
    ) -> str:
        stream.stopped = True
        self.stops.append(markdown_text)
        return "stream-ts"

    async def set_assistant_status(
        self,
        channel: str,
        thread_ts: str,
        status: str,
    ) -> None:
        self.statuses.append(status)

    async def stream_markdown(
        self,
        channel: str,
        thread_ts: str,
        markdown_text: str,
        *,
        recipient_user_id: str | None = None,
        recipient_team_id: str | None = None,
    ) -> str:
        self.finals.append(
            {
                "channel": channel,
                "thread_ts": thread_ts,
                "markdown_text": markdown_text,
                "recipient_user_id": recipient_user_id,
                "recipient_team_id": recipient_team_id,
            }
        )
        return "stream-ts"

    async def send_message(
        self,
        chat_id: str,
        chat_type: str,
        messages: list[SlackOutboundMessage],
        *,
        channel_thread_id: str,
        reply_to: str | None = None,
        reply_in_thread: bool = False,
    ) -> str:
        self.sent.append((chat_id, chat_type, messages, reply_to, channel_thread_id))
        return "fallback-ts"


@dataclass
class FakeSlackBlocksInk:
    """The lighter ink the block-kit feelers tests need: sends + card updates,
    with an optional shared `events` log to assert update/kick ordering."""

    sent: list[tuple[str, str, list[SlackOutboundMessage], str | None, str]] = field(
        default_factory=list
    )
    updates: list[tuple[str, str, str, list[SlackBlock]]] = field(default_factory=list)
    events: list[str] | None = None

    async def send_message(
        self,
        chat_id: str,
        chat_type: str,
        messages: list[SlackOutboundMessage],
        *,
        channel_thread_id: str,
        reply_to: str | None = None,
        reply_in_thread: bool = False,
    ) -> str:
        self.sent.append((chat_id, chat_type, messages, reply_to, channel_thread_id))
        return f"slack-{len(self.sent)}"

    async def update_message(
        self,
        channel: str,
        message_ts: str,
        *,
        text: str,
        blocks: list[SlackBlock],
    ) -> None:
        self.updates.append((channel, message_ts, text, blocks))
        if self.events is not None:
            self.events.append("update")


def slack_channel(
    ink: FakeSlackInk, deferred_actions: DeferredActionManager | None = None
) -> SlackTentacle:
    channel = object.__new__(SlackTentacle)
    channel.id = "slack"
    channel.ink = cast(SlackInkType, ink)
    channel.chromo = SlackChromo()
    config = SlackChannelConfig(
        app_id="A-test",
        bot_token=SecretStr("xoxb-test"),
        app_token=SecretStr("xapp-test"),
        stream=SlackStreamConfig(flush_interval=0),
        agents=["inkling"],
    )
    channel.config = config
    # `__init__` is bypassed here, so mirror the one field it lifts off the concrete
    # config — the base class types `config` as `ChannelConfig`, which has no token.
    channel.app_token = config.app_token
    host = FakeOctomate()
    if deferred_actions is not None:
        host.deferred_actions = deferred_actions
    channel.octomate = host
    channel.managers = host.managers
    channel.siphon = Siphon(channel)
    compose_slack_feelers(channel, deferred_actions)
    return channel


def compose_slack_feelers(
    channel: SlackTentacle, deferred_actions: DeferredActionManager | None = None
) -> None:
    ink = channel.ink
    chromo = channel.chromo
    markdown_feeler = DefaultMarkdownFeeler(ink=ink, chromo=chromo)
    approvals = SlackApprovalFeeler(ink)
    ask_questions = SlackAskQuestionFeeler(ink)
    oauth = SlackOAuthFeeler(ink)
    actions = deferred_actions or channel.managers.deferred_actions
    channel.feelers = Feelers(
        markdown=markdown_feeler,
        status=SlackStatusFeeler(ink),
        artifacts=SlackArtifactFeeler(
            artifacts=channel.managers.artifacts,
            threads=channel.managers.threads,
            users=channel.managers.users,
            ink=ink,
        ),
        timeline=SlackTimelineFeeler(
            ink=ink,
            chromo=chromo,
            ask_questions=ask_questions,
            approvals=approvals,
            oauth=oauth,
            deferred_actions=actions,
            files=channel.managers.files,
            workspaces=channel.managers.workspaces,
            stream_config=channel.config.stream,
        ),
        segments=DefaultSegmentsFeeler(ink=ink, chromo=chromo),
        approvals=approvals,
        ask_questions=ask_questions,
        oauth=oauth,
    )


def slack_key() -> ChannelAddress:
    return ChannelAddress(
        channel_tentacle_id="slack",
        chat_type="thread",
        chat_id="C1",
        user_id="U1",
        channel_thread_id="1710000000.000100",
    )


class FakeSlackClient:
    def __init__(self) -> None:
        self.streams: list[JsonObject] = []
        self.uploads: list[JsonObject] = []
        self.messages: list[SlackPostMessageKwargs] = []

    async def chat_postMessage(
        self, **kwargs: Unpack[SlackPostMessageKwargs]
    ) -> JsonObject:
        self.messages.append(kwargs)
        return {"ts": f"message-{len(self.messages)}"}

    async def chat_stream(
        self,
        *,
        buffer_size: int,
        channel: str,
        thread_ts: str,
        recipient_user_id: str | None = None,
        recipient_team_id: str | None = None,
        task_display_mode: str | None = None,
    ) -> AsyncChatStream:
        self.streams.append(
            {
                "buffer_size": buffer_size,
                "channel": channel,
                "thread_ts": thread_ts,
                "recipient_user_id": recipient_user_id,
                "recipient_team_id": recipient_team_id,
                "task_display_mode": task_display_mode,
            }
        )
        return cast(AsyncChatStream, SimpleNamespace())

    async def files_upload_v2(
        self,
        *,
        channel: str,
        content: str,
        filename: str,
        title: str,
        snippet_type: str,
        initial_comment: str,
        thread_ts: str | None = None,
    ) -> JsonObject:
        self.uploads.append(
            {
                "channel": channel,
                "content": content,
                "filename": filename,
                "title": title,
                "snippet_type": snippet_type,
                "initial_comment": initial_comment,
                "thread_ts": thread_ts,
            }
        )
        return {"file": {"permalink": "https://slack/files/1"}}
