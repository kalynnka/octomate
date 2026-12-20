"""The canonical fake channel.

`FakeChannelTentacle` is a real `ChannelTentacle` subclass: it runs the actual
ingest pipeline over a `RecordingInk`, so channel and graph tests exercise the
production code path and assert on what was actually sent (`channel.ink.sent`)
plus the timeline/sub-thread call records. `drive` draws a run the way a
streaming channel's siphon does (the stream carried onto the nerve, driven onto
the timeline); `bound` binds a bare `TimelineState` to a channel's feelers for
the direct-drive tests.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import AbstractAsyncContextManager, aclosing, asynccontextmanager
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any, ClassVar, NotRequired

import httpx2
import opendal
from fastapi import UploadFile
from pydantic import UUID7
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    OutputToolCallEvent,
    OutputToolResultEvent,
)
from pydantic_ai.tools import DeferredToolRequests
from typing_extensions import TypedDict
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import ChannelConfig, ChannelStreamConfig
from octomate.events import (
    GatewayEvent,
    RunErrorEvent,
    SubagentActivityStatus,
    SubagentStartedEvent,
    TodoSnapshotEvent,
    WireEvent,
    to_wire,
)
from octomate.managers.deferred import DeferredActionManager
from octomate.nerve import Nerve, Topic
from octomate.schemas.conversation import ChannelAddress, ChatType
from octomate.schemas.deferred import (
    DeferredActionBatch,
    DeferredApproval,
    DeferredQuestion,
)
from octomate.schemas.events import MessageEvent
from octomate.schemas.segments import (
    FileData,
    FileSegment,
    MessageSegment,
    StoredFileData,
)
from octomate.schemas.user import UserProfile
from octomate.signals import Signal
from octomate.tentacles.channel import (
    ChannelInk,
    ChannelOutput,
    ChannelSurfaces,
    ChannelTentacle,
    Chromo,
    ThreadStrategy,
)
from octomate.tentacles.feelers.base import Feelers
from octomate.tentacles.feelers.deferred import (
    ApprovalFeeler,
    QuestionFeeler,
)
from octomate.tentacles.feelers.oauth import AuthorizationEvent, OAuthFeeler
from octomate.tentacles.feelers.output import (
    IMMessageID,
    SubagentTimelineState,
    TimelineFeeler,
    TimelineState,
)
from octomate.tentacles.feelers.status import StatusFeeler
from octomate.tentacles.siphon import ReplyFiles
from octomate.tentacles.stream import ReactStreamEvent

NativeMessage = dict[str, str]


async def stored_segment(
    channel: ChannelTentacle[Any, Any], owner_id: UUID7, path: Path, content: bytes
) -> FileSegment:
    files = channel.octomate.threads.files
    files.storage = opendal.AsyncOperator("fs", root=str(path.parent))
    stored = await files.write(
        UploadFile(BytesIO(content), filename=path.name), owner_id=owner_id
    )
    return FileSegment(data=StoredFileData(file_id=stored.id))


async def drive(
    channel: ChannelTentacle[Any, Any],
    address: ChannelAddress,
    stream: AsyncIterator[ReactStreamEvent[ChannelOutput]],
    *,
    owner_id: UUID7 | None = None,
) -> IMMessageID | None:
    """A run as a streaming channel draws it: carried onto the nerve, and driven
    onto the timeline the siphon opens for the run."""
    async with channel.feelers.timeline.open(address) as state:
        state.files = ReplyFiles(
            threads=channel.octomate.threads, habitats=None, owner_id=owner_id
        )
        state.artifacts = channel.feelers.artifacts
        await state.drive(carried(stream))
    return state.message_id


async def carried(
    stream: AsyncIterator[ReactStreamEvent[ChannelOutput]],
) -> AsyncGenerator[WireEvent]:
    """A run's stream as the graph carries it onto the nerve: each item as its
    wire event."""
    async for item in stream:
        event = to_wire(item)
        if event is not None:
            yield event


def bound(
    state: TimelineState,
    channel: ChannelTentacle[Any, Any],
    address: ChannelAddress,
) -> TimelineState:
    """Inject a channel's deferred-action feelers into a bare `TimelineState`, the
    way the timeline feeler's `open()` would, so `state.drive` can run standalone."""
    state.address = address
    state.ask_questions = channel.feelers.ask_questions
    state.approvals = channel.feelers.approvals
    state.artifacts = channel.feelers.artifacts
    state.deferred_actions = channel.octomate.deferred_actions
    return state


class RawMessage(TypedDict, total=False):
    reply_id: str
    message_id: str
    user_id: str
    chat_id: str
    chat_type: ChatType
    thread_id: NotRequired[str]
    # Whether others can read the surface. Defaults to `chat_type == "group"`, which
    # is every case but the one a real channel has to say out loud: a thread, whose
    # `chat_type` no longer tells a group's from a DM's.
    shared: NotRequired[bool]
    segments: NotRequired[list[MessageSegment]]


@dataclass(eq=False)
class FakeOctomate(Octomate):
    kicks: list[Signal] = field(default_factory=list)

    def __post_init__(self) -> None:
        super().__post_init__()
        self.nerves.signals = RecordingSignals(self.kicks)


class RecordingSignals[SignalT](Nerve[SignalT]):
    def __init__(self, sent: list[SignalT], events: list[str] | None = None) -> None:
        super().__init__()
        self.sent = sent
        self.events = events

    def dispatch(self, topic: Topic, sent: SignalT) -> None:
        self.sent.append(sent)
        if self.events is not None:
            self.events.append("kick")


class CallbackActions(DeferredActionManager):
    """Admitted routing metadata for callback-only unit tests."""

    async def get_batch(
        self,
        batch_id: UUID7,
        *,
        channel_tentacle_id: str | None = None,
        user_id: str | None = None,
    ) -> DeferredActionBatch:
        address = ChannelAddress("im", "dm", "alice", "alice")
        return DeferredActionBatch(
            id=batch_id,
            conversation_id=uuid7(),
            agent_tentacle_id="inkling",
            response_mode="live",
            source_address=address,
            target_address=address,
            requests=DeferredToolRequests(),
        )


@dataclass
class RecordingDeferredActions(DeferredActionManager):
    marked: list[tuple[UUID7, str | None]] = field(default_factory=list)

    async def mark_action_presented(
        self,
        action_id: UUID7,
        platform_message_id: str | None,
    ) -> None:
        self.marked.append((action_id, platform_message_id))


@dataclass
class RecordingInk(ChannelInk[NativeMessage]):
    self_profile: UserProfile = field(
        default_factory=lambda: UserProfile(channel_user_id="bot", name="Bot")
    )
    user_profiles: dict[str, UserProfile] = field(default_factory=dict)
    sent: list[tuple[str, str, list[NativeMessage], str | None, bool, str]] = field(
        default_factory=list
    )
    downloads: dict[str, httpx2.Response] = field(default_factory=dict)
    opened_dms: list[str] = field(default_factory=list)
    # What each open was asked to say first, in step with `opened_dms` — None from a
    # caller that only wants somewhere to deliver a message.
    dm_openers: list[str | None] = field(default_factory=list)
    # Whether this platform will hand back a private chat; False is the open
    # failing at the moment of asking.
    dm_opens: bool = True

    async def suggest_addresses(
        self, address: ChannelAddress, source_address: ChannelAddress | None = None
    ) -> list[ChannelAddress]:
        if source_address is not None:
            if source_address.channel_thread_id or source_address.chat_type == "thread":
                return []
            return [source_address]
        return [address]

    async def prepare_address(
        self,
        address: ChannelAddress,
        source_address: ChannelAddress | None = None,
        *,
        private: bool = False,
    ) -> ChannelAddress:
        if address.chat_type == "thread":
            raise ValueError("A thread cannot contain another thread.")
        return address

    async def inspect(self) -> UserProfile:
        return self.self_profile

    async def get_user_profile(self, user_id: str) -> UserProfile:
        return self.user_profiles.get(
            user_id,
            UserProfile(channel_user_id=user_id, name=f"user-{user_id}"),
        )

    async def open_dm(self, user_id: str, opener: str | None = None) -> str | None:
        # A user's own id is their private chat id, as on Lark and NapCat — and what
        # an inbound private message decodes to, so a DM seeded by one is the same
        # thread the channel's `open_dm` builds.
        self.opened_dms.append(user_id)
        self.dm_openers.append(opener)
        return user_id if self.dm_opens else None

    async def upload_media(self, data: bytes) -> str | None:
        return None

    async def download_file(
        self, file: FileData, message_id: str
    ) -> AbstractAsyncContextManager[httpx2.Response]:
        response = self.downloads[file.file]
        response.request = httpx2.Request("GET", f"https://files.test/{file.file}")
        return aclosing(response)

    async def send_message(
        self,
        chat_id: str,
        chat_type: str,
        messages: list[NativeMessage],
        *,
        channel_thread_id: str,
        reply_to: str | None = None,
        reply_in_thread: bool = False,
    ) -> str | None:
        self.sent.append(
            (
                chat_id,
                chat_type,
                messages,
                reply_to,
                reply_in_thread,
                channel_thread_id,
            )
        )
        return f"sent-{len(self.sent)}"


@dataclass
class FakeChromo(Chromo[RawMessage, NativeMessage]):
    sip_calls: list[RawMessage] = field(default_factory=list)

    async def sip(self, raw: RawMessage) -> MessageEvent | None:
        self.sip_calls.append(raw)
        chat_type = raw.get("chat_type", "dm")
        return MessageEvent(
            message_id=raw.get("message_id", "m1"),
            reply_id=raw.get("reply_id", ""),
            user_id=raw.get("user_id", "u1"),
            chat_id=raw.get("chat_id", "c1"),
            chat_type=chat_type,
            channel_thread_id=raw.get("thread_id"),
            shared=raw.get("shared", chat_type == "group"),
            segments=raw.get("segments", []),
        )

    def outbound_markdown(self, text: str) -> list[NativeMessage]:
        return [{"text": text}] if text else []


@dataclass
class RecordingTimelineFeeler:
    """Wraps a channel's timeline feeler to log every `open()`'d run as a
    `(address, message_id)` pair, so graph tests can assert a reception streamed
    through the timeline (the inline-consume path) and to which conversation."""

    inner: TimelineFeeler
    consumed: list[tuple[ChannelAddress, IMMessageID | None]]

    @asynccontextmanager
    async def open(self, address: ChannelAddress) -> AsyncGenerator[TimelineState]:
        async with self.inner.open(address) as state:
            yield state
        self.consumed.append((address, state.message_id))


@dataclass
class RecordingSubagentTimelineState(SubagentTimelineState):
    address: ChannelAddress
    activity: SubagentStartedEvent
    response: str = ""
    settlements: list[tuple[SubagentActivityStatus, str | None]] = field(
        default_factory=list
    )
    closed: bool = False
    fail_updates: bool = False

    async def append_response(self, delta: str) -> None:
        if self.fail_updates:
            raise RuntimeError("subagent timeline update failed")
        self.response += delta

    async def settle(
        self,
        status: SubagentActivityStatus,
        detail: str | None = None,
    ) -> None:
        if self.fail_updates:
            raise RuntimeError("subagent timeline update failed")
        self.settlements.append((status, detail))


@dataclass
class RecordingFeelers(Feelers):
    """Real feelers that also log what the graph reports outside a run."""

    presented: list[tuple[ChannelAddress, GatewayEvent | RunErrorEvent]] = field(
        default_factory=list
    )

    async def present(
        self, address: ChannelAddress, event: GatewayEvent | RunErrorEvent
    ) -> IMMessageID | None:
        self.presented.append((address, event))
        return await super().present(address, event)


class RecordingStatusFeeler(StatusFeeler):
    def __init__(self) -> None:
        super().__init__()
        self.presented: list[tuple[ChannelAddress, str]] = []

    async def present(self, address: ChannelAddress, text: str) -> None:
        self.presented.append((address, text))


class FakeChannelTentacle(ChannelTentacle[RawMessage, NativeMessage]):
    """Real channel pipeline over recording fakes. `start_sub_thread` succeeds
    and records, so the graph tests can route receptions into "hint-thread".
    The recording timeline feeler logs each run it draws into `consumed`."""

    thread_strategy: ClassVar[ThreadStrategy] = "flat_thread"
    surfaces: ClassVar[ChannelSurfaces] = ChannelSurfaces(
        sub_thread=True, direct_message=True
    )

    recording_ink: RecordingInk
    sent: list[tuple[str, str, list[NativeMessage], str | None, bool, str]]
    consumed: list[tuple[ChannelAddress, IMMessageID | None]]
    sub_threads: list[tuple[ChannelAddress, str]]
    opened_dms: list[str]
    dm_openers: list[str | None]
    # What the graph reported to this channel outside a run.
    presented: list[tuple[ChannelAddress, GatewayEvent | RunErrorEvent]]

    def __init__(
        self,
        id: str = "im",
        octomate: Octomate | None = None,
        *,
        ink: RecordingInk | None = None,
        chromo: FakeChromo | None = None,
        config: ChannelConfig | None = None,
    ) -> None:
        self.recording_ink = ink or RecordingInk()
        host = octomate or FakeOctomate()
        super().__init__(
            id=id,
            octomate=host,
            nerves=host.nerves,
            files=host.files,
            users=host.users,
            ink=self.recording_ink,
            chromo=chromo or FakeChromo(),
            config=config
            or ChannelConfig(
                type="fake",
                stream=ChannelStreamConfig(),
                agents=["inkling"],
            ),
        )
        self.sent = self.recording_ink.sent
        self.consumed = []
        self.sub_threads = []
        self.opened_dms = self.recording_ink.opened_dms
        self.dm_openers = self.recording_ink.dm_openers
        self.self_profile = self.recording_ink.self_profile
        self.feelers = RecordingFeelers(
            status=RecordingStatusFeeler(),
            markdown=self.feelers.markdown,
            artifacts=self.feelers.artifacts,
            timeline=RecordingTimelineFeeler(self.feelers.timeline, self.consumed),
            segments=self.feelers.segments,
            approvals=self.feelers.approvals,
            ask_questions=self.feelers.ask_questions,
            oauth=self.feelers.oauth,
        )
        self.presented = self.feelers.presented

    async def start_sub_thread(
        self,
        address: ChannelAddress,
        hint_text: str,
    ) -> ChannelAddress:
        self.sub_threads.append((address, hint_text))
        return ChannelAddress(
            channel_tentacle_id=address.channel_tentacle_id,
            # A thread, as Slack's and Lark's own do: an address carrying a
            # `channel_thread_id` names a surface that ends, and both chromos read
            # one back as `chat_type="thread"`. Keeping the chat's type here would
            # make the fake the only thing in the tree producing a dm with a thread
            # id, which the thread key has no way to file.
            chat_type="thread",
            chat_id=address.chat_id,
            user_id=address.user_id,
            channel_thread_id=(
                "hint-thread"
                if len(self.sub_threads) == 1
                else f"hint-thread-{len(self.sub_threads)}"
            ),
            shared=address.shared,
        )


class MainOnlyChannelTentacle(FakeChannelTentacle):
    thread_strategy: ClassVar[ThreadStrategy] = "main_only"
    surfaces: ClassVar[ChannelSurfaces] = ChannelSurfaces(direct_message=True)


class NoopTimeline(TimelineState):
    @asynccontextmanager
    async def open(self, address: ChannelAddress) -> AsyncGenerator[NoopTimeline]:
        yield self


@dataclass
class RecordingTimeline(TimelineState):
    """Records every dispatched lifecycle call as a (method, payload) tuple,
    honoring the mid-run-notice contract (`begin_entry`/`noticed`) so rotation
    dispatch is observable too."""

    calls: list[tuple[str, object]] = field(default_factory=list)
    subagent_states: list[RecordingSubagentTimelineState] = field(default_factory=list)
    fail_subagent_open: bool = False
    fail_subagent_updates: bool = False
    message_id: IMMessageID | None = None

    @asynccontextmanager
    async def open(self, address: ChannelAddress) -> AsyncGenerator[RecordingTimeline]:
        self.address = address
        yield self

    @asynccontextmanager
    async def open_subagent(
        self,
        activity: SubagentStartedEvent,
    ) -> AsyncGenerator[RecordingSubagentTimelineState]:
        if self.fail_subagent_open:
            raise RuntimeError("subagent timeline open failed")
        state = RecordingSubagentTimelineState(
            self.address,
            activity,
            fail_updates=self.fail_subagent_updates,
        )
        self.subagent_states.append(state)
        try:
            yield state
        finally:
            state.closed = True

    async def thinking_start(self) -> None:
        await self.begin_entry()
        self.calls.append(("thinking_start", None))

    async def thinking_delta(self, text: str) -> None:
        self.calls.append(("thinking_delta", text))

    async def thinking_end(self) -> None:
        self.calls.append(("thinking_end", None))

    async def answer_start(self) -> None:
        self.calls.append(("answer_start", None))

    async def answer_delta(self, text: str) -> None:
        self.noticed = True
        self.calls.append(("answer_delta", text))

    async def answer_end(self) -> None:
        self.calls.append(("answer_end", None))

    async def answer_segment(self, segment: MessageSegment) -> None:
        self.calls.append(("answer_segment", segment))

    async def tool_start(
        self, event: FunctionToolCallEvent | OutputToolCallEvent
    ) -> None:
        await self.begin_entry()
        self.calls.append(("tool_start", event))

    async def tool_end(
        self, event: FunctionToolResultEvent | OutputToolResultEvent
    ) -> None:
        self.calls.append(("tool_end", event))

    async def todo(self, event: TodoSnapshotEvent) -> None:
        await self.begin_entry()
        self.calls.append(("todo", event))

    async def rotate(self) -> None:
        self.calls.append(("rotate", None))

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


@dataclass
class RecordingMarkdownFeeler:
    calls: list[tuple[ChannelAddress, str]] = field(default_factory=list)

    async def present(
        self,
        address: ChannelAddress,
        markdown: str,
    ) -> IMMessageID | None:
        self.calls.append((address, markdown))
        return "markdown-message"


class NoopSegmentsFeeler:
    async def present(
        self,
        address: ChannelAddress,
        segments: list[MessageSegment],
    ) -> IMMessageID | None:
        return None


class RecordingOAuthFeeler(OAuthFeeler[NativeMessage]):
    """Records each authorization presented, event and all, instead of rendering
    it — what a test of the linking tools reads back."""

    def __init__(self, ink: ChannelInk[NativeMessage]) -> None:
        super().__init__(ink)
        self.presented: list[tuple[ChannelAddress, AuthorizationEvent]] = []

    async def send(
        self, address: ChannelAddress, event: AuthorizationEvent
    ) -> IMMessageID | None:
        self.presented.append((address, event))
        return "oauth-message"


@dataclass
class RecordingApprovalFeeler(ApprovalFeeler):
    presented: list[tuple[ChannelAddress, list[DeferredApproval]]] = field(
        default_factory=list
    )

    async def present(
        self,
        address: ChannelAddress,
        actions: list[DeferredApproval],
    ) -> dict[UUID7, IMMessageID | None]:
        self.presented.append((address, list(actions)))
        return {action.id: f"approval-{action.id}" for action in actions}


@dataclass
class RecordingQuestionFeeler(QuestionFeeler):
    presented: list[tuple[ChannelAddress, list[DeferredQuestion]]] = field(
        default_factory=list
    )

    async def present(
        self,
        address: ChannelAddress,
        actions: list[DeferredQuestion],
    ) -> dict[UUID7, IMMessageID | None]:
        self.presented.append((address, list(actions)))
        return {action.id: f"question-{action.id}" for action in actions}


@dataclass
class FakeOAuthInk:
    """The ink an `OAuthFeeler` asks for somewhere private to put a one-time code.

    `dm_chat_id` is what `open_dm` answers, so a test says whether this platform
    has one; `opened` records who it was asked for.
    """

    dm_chat_id: str | None = None
    opened: list[str] = field(default_factory=list)

    async def open_dm(self, user_id: str, opener: str | None = None) -> str | None:
        self.opened.append(user_id)
        return self.dm_chat_id
