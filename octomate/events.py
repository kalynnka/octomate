"""Typed event stream the agent run produces and channels consume.

One stream, with these event families:

- **Pydantic AI passthrough** (`AgentStreamEvent`) — thinking + tool-call events.
- **Output values** — text replies stream as Pydantic AI's native `TextPart`
  events, every validated output type is emitted as Pydantic AI's own
  `FinalResult[OutputT]`, and outputs that validate to `list[MessageSegment]`
  additionally stream one `ResultSegmentEvent` per completed segment as partial
  validation reveals it — except a trailing text segment, whose growth streams
  as `ResultTextDeltaEvent`s instead. Rendering (typing text, sending segments,
  or handling any other structured value) is a *consumer* concern; the event
  just carries the typed value.
- **Display events** (`DisplayEvent`) — fire-and-forget, e.g. a complete
  checklist (`TodoSnapshotEvent`) after a task change.
- **Action batch** (`ActionBatchEvent`) — a persisted batch of deferred actions
  (questions + approvals). Its response mode and blocking flag distinguish a live
  wait, a deferred continuation, and an asynchronous request.
- **Thread metadata** (`ThreadEvent`) — committed titles, project bindings,
  handoffs, ledger entries and command outcomes published by the thread manager.
- **Subagent lifecycle** (`SubagentStartedEvent`/`SubagentSettledEvent`) — an
  accomplice's run opening and finishing around its `commission` or `whisper` call.
- **Agent messages** (`AgentMessageEvent`) — another agent session's words
  reaching a native run as its prompt, published by the tailer.
- **System messages** (`SystemMessageEvent`) — a line the harness wrote into a
  native run in the person's place, published by the tailer.
- **Habitat lifecycle** (`HabitatEvent`) — the phases a user's habitat passes
  through, published by the habitat manager.

Display, action and subagent events are emitted by capabilities (a capability
bundles a tool + instructions + `wrap_run_event_stream`) or the suspender; the
output events are emitted by `Agent.stream_events` (see
octomate/tentacles/inkling/agent.py).

The reflex graph also reports outside any run (`GatewayEvent`, `RunErrorEvent`),
handing each to a channel's `Feelers.present`, and brackets what a kick does on
the nerve: `ReflexAwakeEvent` and `ReflexAsleepEvent` around the kick,
`RunStartedEvent` and `RunEndedEvent` around each agent run in it.
Driven and native results become `RunResultEvent` on the wire.

The run-stream union itself stays generic (`FinalResult[OutputT]`), so it has
no single serialized form — but the wire family is concrete, so `WireEvent` and
its `wire_event_adapter` live here too: the run stream as a wire consumer sees
it, with the generic/unserializable members replaced by their wire forms.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Literal, NamedTuple

from pydantic import (
    UUID7,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    field_validator,
)
from pydantic_ai import AgentRunResultEvent, AgentStreamEvent
from pydantic_ai.result import FinalResult
from pydantic_ai.tools import DeferredToolRequests
from pydantic_ai.usage import RunUsage

from octomate.schemas.annotations import MessageAgent
from octomate.schemas.auth import LinkProfileAuthorization
from octomate.schemas.commands import CommandOutcome, CommandOutcomeEvent
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.deferred import (
    DeferredActionBatch,
    DeferredApproval,
    DeferredQuestion,
)
from octomate.schemas.segments import MessageSegment
from octomate.schemas.thread import Handoff
from octomate.schemas.todos import TodoEntry
from octomate.schemas.triage import GatewayAction
from octomate.schemas.user import UserProfile
from octomate.signals import DeferredActionBatchResponse, QuestionAnswer
from octomate.types.deferred import DeferredResponseMode
from octomate.types.threads import KickOutcome, ThreadStatus

SubagentActivityKind = Literal["commission", "whisper", "subagent"]
SubagentActivityStatus = Literal["completed", "failed", "timed_out", "cancelled"]


class SubagentConversation(BaseModel):
    """Owner-visible identity of a persisted child, without its runs or messages."""

    id: UUID7
    thread_id: UUID7
    parent_conversation_id: UUID7
    agent_tentacle_id: str
    subagent_id: str
    name: str | None


class SubagentStartedEvent(BaseModel):
    """An accomplice's run opened, named by the call that started it; a channel
    draws it on a timeline of its own."""

    event_kind: Literal["subagent_started"] = "subagent_started"
    invocation_id: str
    kind: SubagentActivityKind
    name: str
    conversation: SubagentConversation | None = None


class SubagentSettledEvent(BaseModel):
    """The child run finished; `response` is its accumulated reply text."""

    event_kind: Literal["subagent_settled"] = "subagent_settled"
    invocation_id: str
    status: SubagentActivityStatus
    detail: str | None = None
    response: str = ""
    conversation: SubagentConversation | None = None


class AgentMessageEvent(BaseModel):
    """Another agent session's words reached a native run as its prompt: a
    subagent handing its report back, or a peer writing in. No person said them."""

    event_kind: Literal["agent_message"] = "agent_message"
    message_id: UUID7 = Field(
        description="The ledger row the message is on, for a reader to reconcile "
        "the live message with."
    )
    agent: MessageAgent
    text: str


class SystemMessageEvent(BaseModel):
    """A line the harness wrote into a native run in the person's place: the mark
    Claude leaves where the person stopped a turn. Kept as a `system` row."""

    event_kind: Literal["system_message"] = "system_message"
    message_id: UUID7 = Field(
        description="The ledger row the line is on, for a reader to reconcile the "
        "live line with."
    )
    text: str


class ReflexAwakeEvent(BaseModel):
    """A kick's first word: the reflex woken, before anything it does."""

    request_id: UUID7 | None = Field(
        default=None,
        description="Command signal publication starting this reflex, when applicable.",
    )
    event_kind: Literal["reflex_awake"] = "reflex_awake"


class ReflexAsleepEvent(BaseModel):
    """A kick's last word, the counterpart of `ReflexAwakeEvent`: the reflex
    asleep again, every run and move of the kick over, finished or failed. What
    a console waits for before it reads the thread again."""

    request_id: UUID7 | None = Field(
        default=None,
        description="Command signal publication completed by this reflex, when applicable.",
    )
    event_kind: Literal["reflex_asleep"] = "reflex_asleep"
    outcome: KickOutcome | None = Field(
        default=None,
        description="How the whole kick ended, after its runs and gateway operations. "
        "Deferred means awaiting a later continuation; None means unreported.",
    )


class ReflexPhaseChangedEvent(BaseModel):
    """The enclosing kick entered a phase, including work outside an agent run."""

    event_kind: Literal["reflex_phase_changed"] = "reflex_phase_changed"
    phase: Literal["preparing", "routing", "moving", "finalizing"] = Field(
        description="The phase the reflex has actually entered."
    )
    spell: GatewayAction | None = Field(
        default=None,
        description="The gateway spell a moving phase carries out; None in any "
        "other phase.",
    )


class ThreadTitleChangedEvent(BaseModel):
    """A committed title change, including a title derived from an opening message."""

    event_kind: Literal["thread_title_changed"] = "thread_title_changed"
    thread_id: UUID7
    title: str | None
    updated_at: AwareDatetime


class ThreadStatusChangedEvent(BaseModel):
    """A participant's thread was archived or restored."""

    event_kind: Literal["thread_status_changed"] = "thread_status_changed"
    thread_id: UUID7
    status: ThreadStatus


class ThreadProjectBoundEvent(BaseModel):
    """A thread committed its project binding."""

    event_kind: Literal["thread_project_bound"] = "thread_project_bound"
    thread_id: UUID7
    project_id: UUID7
    updated_at: AwareDatetime


class ThreadHandoffRecordedEvent(BaseModel):
    """A committed handoff identifies the thread's new agent and model."""

    event_kind: Literal["thread_handoff_recorded"] = "thread_handoff_recorded"
    thread_id: UUID7
    handoff: Handoff


class ThreadMessageRecordedEvent(BaseModel):
    """A ledger entry committed, advancing the thread's listing timestamp.

    Includes command receipts and fork notices. The first recorded entry makes
    the thread visible to its registered participants; an unknown thread can be
    loaded by its id. No message content is copied into a listing notification.
    """

    event_kind: Literal["thread_message_recorded"] = "thread_message_recorded"
    thread_id: UUID7
    message_id: UUID7
    updated_at: AwareDatetime


class ThreadCommandOutcomeRecordedEvent(BaseModel):
    """A command's terminal outcome committed to its receipt."""

    event_kind: Literal["thread_command_outcome_recorded"] = (
        "thread_command_outcome_recorded"
    )
    thread_id: UUID7
    receipt_id: UUID7
    outcome: CommandOutcome
    updated_at: AwareDatetime


type ThreadEvent = (
    ThreadTitleChangedEvent
    | ThreadStatusChangedEvent
    | ThreadProjectBoundEvent
    | ThreadHandoffRecordedEvent
    | ThreadMessageRecordedEvent
    | ThreadCommandOutcomeRecordedEvent
)


class HabitatObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    user_id: UUID7
    habitat: str
    name: str = Field(description="Configured habitat name.")
    sequence: int = Field(ge=0, description="Monotonic within this manager lifetime.")
    updated_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    invocation_id: UUID7 | None = None
    thread_id: UUID7 | None = None


class HabitatProgressEvent(HabitatObservation):
    event_kind: Literal["habitat_progress"] = "habitat_progress"
    phase: Literal["unknown", "preparing", "starting", "ready", "stopping", "stopped"]


class HabitatFailedEvent(HabitatObservation):
    event_kind: Literal["habitat_failed"] = "habitat_failed"
    phase: Literal["failed"] = "failed"
    message: str = Field(
        description="Operator-actionable text without guest diagnostics."
    )


type HabitatEvent = Annotated[
    HabitatProgressEvent | HabitatFailedEvent, Field(discriminator="event_kind")
]


class RunStartedEvent(BaseModel):
    """An agent run beginning, before anything it streams: the thread it reports
    into — another than the one asked about when a move carried the turn there.
    A kick holds one run or several, one after another."""

    event_kind: Literal["run_started"] = "run_started"
    external: bool = Field(
        default=False,
        description="Whether this run was started outside Octomate.",
    )
    address: ChannelAddress
    sender: UserProfile | None = Field(
        default=None,
        description="The profile supplying a native session's prompts; None "
        "when the run does not have a single native sender.",
    )
    agent_tentacle_id: str | None = Field(
        default=None,
        description="The agent taking this run, so a reader can say who picked "
        "the turn up; None means unreported.",
    )


class RunReadyEvent(BaseModel):
    """The harness has started executing and can receive an interruption."""

    event_kind: Literal["run_ready"] = "run_ready"


RunActivity = Literal["working", "thinking", "using_tools", "writing", "compacting"]


class HabitatPreparationEvent(BaseModel):
    """The run entered or completed preparation of its habitat."""

    event_kind: Literal["habitat_preparation"] = "habitat_preparation"
    phase: Literal["preparing", "ready"]


class RunActivityChangedEvent(BaseModel):
    """A harness reported activity within the enclosing run's existing brackets."""

    event_kind: Literal["run_activity_changed"] = "run_activity_changed"
    activity: RunActivity = Field(
        description="Canonical run activity, supported by a real signal. Existing "
        "part and tool events still describe their own activity."
    )
    display_text: str | None = Field(
        default=None,
        min_length=1,
        description="Optional harness label for this activity. None clears the "
        "previous label and selects standard wording.",
    )


class RunEndedEvent(BaseModel):
    """An agent run over, finished or failed, after everything it streamed: the
    counterpart of `RunStartedEvent`."""

    event_kind: Literal["run_ended"] = "run_ended"
    external: bool = Field(
        default=False,
        description="Whether this run was started outside Octomate.",
    )
    thread_message_id: UUID7 | None = Field(
        default=None,
        description="The ledger row of the run's reply, for the channel to mark "
        "with the platform id it renders the reply as; None for a run that left "
        "no reply.",
    )
    outcome: Literal["completed", "failed", "cancelled", "deferred"] | None = Field(
        default=None,
        description="How this invocation ended. Deferred returns requests to the "
        "reflex; it does not decide whether the whole kick waits or moves. "
        "None means unreported, and a completed run does not finish its reflex.",
    )


class RunResultEvent(BaseModel):
    """Output and usage from a driven run or a committed external transcript.

    The output lets a reply that never streamed reach the consumer.
    """

    event_kind: Literal["run_result"] = "run_result"
    output: str | list[MessageSegment] | None = None
    usage: RunUsage


class RunErrorEvent(BaseModel):
    """A turn the graph could not finish, reported to the channel it came from, or
    to the one it was operated from."""

    event_kind: Literal["run_error"] = "run_error"
    message: str
    trace_id: str | None = Field(
        default=None,
        description="The trace holding the failure's detail, or None when tracing is inactive.",
    )


class GatewayEvent(BaseModel):
    """A spell carried the conversation: the console's own operation, or one the
    agent cast itself mid-turn."""

    event_kind: Literal["gateway"] = "gateway"
    action: GatewayAction
    destination: ChannelAddress = Field(
        description="Where the conversation is now; a summon's own thread."
    )
    announcement: str | None = Field(
        default=None,
        description="The line the move leaves where the conversation was, or None "
        "when it leaves none there.",
    )
    thread_message_id: UUID7 | None = Field(
        default=None,
        description="The ledger row of that line, for the channel to mark with the "
        "platform id it posts the line as; None when the move recorded none.",
    )


@dataclass
class ResultSegmentEvent:
    """One completed message segment from a `list[MessageSegment]` output.

    This is a convenience streaming event for channel renderers. The full typed
    output, segment list or otherwise, still arrives as `FinalResult[OutputT]`.
    """

    segment: MessageSegment
    event_kind: Literal["result_segment"] = "result_segment"


@dataclass
class ResultTextDeltaEvent:
    """The trailing text segment of a `list[MessageSegment]` output, as it grows.

    A tool-backed segment reply carries its visible text inside the output
    tool's streamed arguments, where no native text events exist; partial
    validation reveals the trailing segment's text as it grows, and each event
    carries the newly revealed piece so the channel renders the reply while the
    model is still writing it. A segment that streamed this way is settled by
    its last delta and never re-emitted as a `ResultSegmentEvent`.
    """

    delta: str
    event_kind: Literal["result_text_delta"] = "result_text_delta"


class DisplayEvent(BaseModel):
    """Fire-and-forget outbound event; the run continues after it is emitted."""


class ArtifactAvailableEvent(DisplayEvent):
    """An artifact and its ledger reference have been committed.

    The message ID deduplicates this appearance across live events and history;
    the artifact ID identifies the content for an independently authorized read.
    No invocation data or resource contents travel in this event.
    """

    event_kind: Literal["artifact_available"] = "artifact_available"
    message_id: UUID7 = Field(
        description="Committed ledger row referencing the artifact."
    )
    artifact_id: UUID7 = Field(description="The artifact's independent identity.")


class ChecklistKey(NamedTuple):
    conversation_id: UUID7
    checklist_id: str | None = None


class TodoSnapshotEvent(DisplayEvent, frozen=True):
    """Replace one checklist in a conversation. An empty tuple clears it."""

    event_kind: Literal["todo_snapshot"] = "todo_snapshot"
    conversation_id: UUID7
    checklist_id: str | None = Field(
        default=None, min_length=1, description="Provider checklist ID, if supplied."
    )
    items: tuple[TodoEntry, ...]

    @field_validator("items")
    @classmethod
    def unique_refs(cls, items: tuple[TodoEntry, ...]) -> tuple[TodoEntry, ...]:
        refs = [item.ref for item in items if item.ref is not None]
        if len(refs) != len(set(refs)):
            raise ValueError("Task IDs must be unique within a checklist")
        return items

    @property
    def key(self) -> ChecklistKey:
        return ChecklistKey(self.conversation_id, self.checklist_id)


class MessageSentEvent(DisplayEvent):
    """A mid-turn send. Uploads finish while the source invocation is still open,
    so their events report a delivery the channel has already made."""

    event_kind: Literal["message_sent"] = "message_sent"
    segments: list[MessageSegment]
    presented: bool = Field(
        default=False,
        exclude=True,
        description="The channel already delivered these segments before publication.",
    )
    destination: ChannelAddress | None = Field(
        default=None,
        description="None for this conversation. Otherwise the address the gate "
        "already resolved from the target the model named, so the consumer delivers "
        "without re-deciding anything and a refused destination never reaches one.",
    )
    thread_message_id: UUID7 | None = Field(
        default=None,
        description="The ledger row the send left, for the channel to mark with the "
        "platform id it delivers it as; None for a send recorded nowhere.",
    )


class OAuthAuthorizationEvent(DisplayEvent):
    """An integration is waiting for this user to authorize their own account.

    Carries the authorization itself rather than a rendered message, so each channel
    presents it as well as it can — a link in a plain timeline, a card whose button
    opens the page where the platform has one. `connector_id` is the connection this
    authorization belongs to.

    Emitted as it stands by an authorization-code flow, where opening the link and
    approving is the whole errand: nothing to copy, and nothing to come back for
    because the provider's callback finishes the connection.
    """

    event_kind: Literal["oauth_authorization", "oauth_device_authorization"] = (
        "oauth_authorization"
    )
    connector_id: str
    label: str
    authorization_uri: str = Field(
        description="The page the user opens. A device flow's verification page, or "
        "the UUID-only link an authorization-code flow staged its provider request "
        "behind."
    )


class OAuthDeviceAuthorizationEvent(OAuthAuthorizationEvent):
    """A device flow, which asks the user for one thing more.

    Finishing is a second errand they have to come back for, which is why the code
    travels with the link and why a presenter asks them to return. A presenter that
    does not distinguish the two renders this as its base and simply leaves the code
    out — wrong, but not misleading.
    """

    # The declared type has to stay the base's, or the override is a narrowing of a
    # mutable field; only the default changes, which is what names this on the wire.
    event_kind: Literal["oauth_authorization", "oauth_device_authorization"] = (
        "oauth_device_authorization"
    )
    user_code: str = Field(description="The one-time code the user types on the page.")


class LinkProfileAuthorizationEvent(DisplayEvent):
    """A channel requests account authorization from the Octomate host.

    Delivered directly through private feelers, not the agent's run stream. The
    host keeps the request; browser consent links its profile without returning
    an OAuth credential to the channel.
    """

    event_kind: Literal["link_profile_authorization"] = "link_profile_authorization"
    host: str = Field(description="The Octomate host asking for browser consent.")
    authorization: LinkProfileAuthorization


class ActionBatchEvent(BaseModel):
    """A persisted batch of questions and approvals, which may block the run
    or leave it working while the user responds.

    Carries the batch's `questions` and `approvals` (the persisted actions) so the
    consumer renders + marks them together, and `batch_id` to correlate the reply
    back to the right run.
    """

    event_kind: Literal["action_batch"] = "action_batch"
    batch_id: str
    response_mode: DeferredResponseMode | None = Field(
        default=None,
        description="The existing batch response mode: answer a live caller or open "
        "a later continuation. None means unreported; resume alone does not imply waiting.",
    )
    blocks_run: bool | None = Field(
        default=None,
        description="Whether this batch blocks the run, as reported by the caller. "
        "False leaves the run active; None means unreported, not blocked.",
    )
    questions: list[DeferredQuestion] = Field(default_factory=list)
    approvals: list[DeferredApproval] = Field(default_factory=list)

    @classmethod
    def from_batch(
        cls, batch: DeferredActionBatch, *, blocks_run: bool | None = None
    ) -> ActionBatchEvent:
        return cls(
            batch_id=str(batch.id),
            response_mode=batch.response_mode,
            blocks_run=blocks_run,
            questions=list(batch.questions),
            approvals=list(batch.approvals),
        )


class ActionBatchUpdatedEvent(BaseModel):
    """Persisted draft feedback or closure changed; readers refresh existing cards."""

    event_kind: Literal["action_batch_updated"] = "action_batch_updated"
    batch_id: str
    closed: bool
    questions: list[DeferredQuestion]
    approvals: list[DeferredApproval]


class ActionBatchAnsweredEvent(BaseModel):
    """A batch's actions answered, from whichever surface answered them: every
    reader still showing the batch's cards marks them, so a card answered in one
    console, or on another channel, stops waiting everywhere."""

    event_kind: Literal["action_batch_answered"] = "action_batch_answered"
    batch_id: str
    approvals: dict[UUID7, bool] = Field(default_factory=dict)
    answers: dict[UUID7, QuestionAnswer] = Field(default_factory=dict)

    @classmethod
    def of(cls, response: DeferredActionBatchResponse) -> ActionBatchAnsweredEvent:
        return cls(
            batch_id=str(response.batch_id),
            approvals=response.approvals,
            answers=response.answers,
        )


# The stream a consumer matches on, generic over the run's output type.
type StreamEvents[OutputT] = (
    AgentStreamEvent
    | ResultSegmentEvent
    | ResultTextDeltaEvent
    | FinalResult[OutputT]
    | TodoSnapshotEvent
    | MessageSentEvent
    | ArtifactAvailableEvent
    | OAuthAuthorizationEvent
    | ActionBatchEvent
    | ActionBatchAnsweredEvent
    | ActionBatchUpdatedEvent
    | SubagentStartedEvent
    | SubagentSettledEvent
    | HabitatPreparationEvent
    | RunReadyEvent
    | RunActivityChangedEvent
    | RunStartedEvent
    | RunEndedEvent
    | AgentMessageEvent
    | SystemMessageEvent
)


def omit_native_discriminator(schema: dict[str, JsonValue]) -> None:
    """Keep native event variants without OpenAPI-invalid registry mappings.

    Native registries emit inline discriminator targets, while OpenAPI requires
    references. The generated oneOf still describes every event variant.
    """
    schema.pop("discriminator", None)


# The run stream as a wire consumer sees it: `StreamEvents` with the generic /
# unserializable members replaced by their wire forms (`FinalResult` dropped for
# `RunResultEvent`, the subagent timeline callbacks as events), every member
# discriminated by `event_kind`.
type WireEvent = (
    # Match our dataclasses before the native unknown-event serializer tries them.
    ResultSegmentEvent
    | ResultTextDeltaEvent
    | Annotated[
        AgentStreamEvent,
        Field(json_schema_extra=omit_native_discriminator),
    ]
    | TodoSnapshotEvent
    | MessageSentEvent
    | ArtifactAvailableEvent
    | OAuthDeviceAuthorizationEvent
    | OAuthAuthorizationEvent
    | ActionBatchEvent
    | ActionBatchAnsweredEvent
    | ActionBatchUpdatedEvent
    | SubagentStartedEvent
    | SubagentSettledEvent
    | AgentMessageEvent
    | SystemMessageEvent
    | RunResultEvent
    | ReflexAwakeEvent
    | ReflexAsleepEvent
    | ReflexPhaseChangedEvent
    | ThreadEvent
    | CommandOutcomeEvent
    | RunStartedEvent
    | RunReadyEvent
    | HabitatPreparationEvent
    | RunActivityChangedEvent
    | RunEndedEvent
    | RunErrorEvent
    | GatewayEvent
    | HabitatEvent
)

# Serialization-only: wire consumers never validate events back in, so the
# union needs no validation discriminator (the OAuth pair could not carry one
# anyway — both declare the same two-valued `event_kind` literal). Binary
# payloads (a `FilePart`, bytes in a tool return) travel base64 like
# pydantic-ai's own `tool_return_ta` does. Dump with warnings=False: the
# union's Any-typed provider fields (tool return content, provider_details, a
# callable thinking-signature slot) trip the serializer warning on ordinary
# events, which would log once per streamed delta.
# Optional tentacles register their capability events after this module loads.
wire_event_adapter: TypeAdapter[WireEvent] = TypeAdapter(
    WireEvent,
    config=ConfigDict(ser_json_bytes="base64", defer_build=True),
)
wire_event_batch_adapter: TypeAdapter[list[WireEvent]] = TypeAdapter(
    list[WireEvent],
    config=ConfigDict(ser_json_bytes="base64", defer_build=True),
)


def to_wire[OutputT: str | Sequence[MessageSegment] | DeferredToolRequests | None](
    item: StreamEvents[OutputT] | AgentRunResultEvent[OutputT],
) -> WireEvent | None:
    """One run stream item as its wire event, or None for the shapes the wire
    replaces (see the wire module docstring)."""
    match item:
        case AgentRunResultEvent():
            match item.result.output:
                case str() | None:
                    output: str | list[MessageSegment] | None = item.result.output
                case DeferredToolRequests():
                    # The suspension already went out as an ActionBatchEvent.
                    output = None
                case segments:
                    output = list(segments)
            return RunResultEvent(output=output, usage=item.result.usage)
        case FinalResult():
            return None
        case _:
            return item
