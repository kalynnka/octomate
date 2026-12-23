"""Signals that wake the reflex or control an active run."""

from __future__ import annotations

from dataclasses import field
from functools import cached_property
from typing import Annotated, Literal, Self

from pydantic import (
    UUID7,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    model_validator,
)
from pydantic.dataclasses import dataclass
from uuid_utils.compat import uuid7

from octomate.schemas.commands import CommandContext, CommandIntent
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.events import MessageEvent
from octomate.schemas.thread import ThreadKey, ThreadMessage
from octomate.schemas.triage import (
    ResponseTargetMode,
    RunName,
    SchemeDecision,
    SummonDecision,
    TeleportDecision,
)
from octomate.schemas.user import AgentPreferenceMap, UserProfile


class BaseSignal:
    """A request carried by the signal nerve."""


class AwakeSignal(BaseSignal):
    """Input that can wake a reflex or answer a live deferred request."""


@dataclass(config=ConfigDict(extra="forbid"), frozen=True)
class NativeAwakeSignal(AwakeSignal):
    """Observe an externally running conversation through its attached event source."""

    agent_id: str
    conversation_id: UUID7
    address: ChannelAddress
    user_profile: UserProfile
    event_kind: Literal["native_awake_signal"] = "native_awake_signal"


@dataclass(config=ConfigDict(extra="forbid"), frozen=True)
class DrivenAwakeSignal(AwakeSignal):
    """Messages using channel routing or a caller-selected agent."""

    messages: list[MessageEvent]
    trigger_message: ThreadMessage | None = None  # Persisted incoming message.
    agent_id: str | None = None  # Caller-selected executor; otherwise Route selects it.
    destination: ChannelAddress | None = None  # Platform thread opened for this task.
    agent_preferences: AgentPreferenceMap = field(
        default_factory=dict, repr=False, kw_only=True
    )
    event_kind: Literal["driven_awake_signal"] = "driven_awake_signal"

    def __bool__(self) -> bool:
        return bool(self.messages)

    @cached_property
    def address(self) -> ChannelAddress:
        if not self.messages:
            raise ValueError("empty user message signal has no conversation address")
        last_event = self.messages[-1]
        return ChannelAddress(
            channel_tentacle_id=last_event.tentacle_id,
            chat_type=last_event.chat_type,
            chat_id=last_event.chat_id,
            user_id=last_event.user_id,
            channel_thread_id=last_event.channel_thread_id,
            shared=last_event.shared,
        )


@dataclass(config=ConfigDict(extra="forbid"), frozen=True)
class GatewaySignal(AwakeSignal):
    """A Gateway operation carrying its authenticated caller through serialization."""

    user_profile: UserProfile
    owner_id: UUID7  # The owner authenticated by the Gateway session.

    @model_validator(mode="after")
    def matching_owner(self) -> Self:
        if self.user_profile.user_id != self.owner_id:
            raise ValueError("Gateway owner does not match its profile")
        return self


@dataclass(config=ConfigDict(extra="forbid"), frozen=True)
class NativeGatewaySignal(GatewaySignal):
    """A validated native spell, handled while its source continues running."""

    # A native session cannot be summoned: there is nothing here to hand over.
    decision: SchemeDecision | TeleportDecision
    # The native pseudo-channel the handoff is attributed to — its ledger `from` side.
    agent_id: str
    # The observed or attached thread, or the native agent's unbound address.
    source: ChannelAddress | None = None
    event_kind: Literal["native_gateway_signal"] = "native_gateway_signal"
    source_conversation_id: UUID7 | None = None  # Observed turn that issued the spell.


@dataclass(config=ConfigDict(extra="forbid"), frozen=True)
class CommandSignal(AwakeSignal):
    """Explicit command intent on an authenticated, resolved conversation surface."""

    context: CommandContext
    intent: CommandIntent

    delivery_id: str  # Stable across retries of the same explicit request.
    request_id: UUID7 = field(
        default_factory=uuid7
    )  # Correlates this publication, including retries.

    event_kind: Literal["command_signal"] = "command_signal"


@dataclass(config=ConfigDict(extra="forbid"), frozen=True)
class DrivenGatewaySignal(GatewaySignal):
    """An authenticated, validated operation on an existing thread."""

    thread_id: UUID7
    decision: SummonDecision | TeleportDecision
    agent_id: str
    source: ChannelAddress
    event_kind: Literal["driven_gateway_signal"] = "driven_gateway_signal"


@dataclass(config=ConfigDict(extra="forbid"), frozen=True)
class SummonSignal(GatewaySignal):
    """Start independent work requested through an owned Gateway session."""

    decision: SummonDecision
    destination: ChannelAddress  # Where the receiver runs and replies.
    agent_id: str  # The requesting agent, kept as the handoff's source.

    project: str | None = None  # The validated project to bind the new thread to.
    target_mode: ResponseTargetMode = "sub"  # Reply placement at the destination.
    source_conversation_id: UUID7 | None = None
    event_kind: Literal["summon_signal"] = "summon_signal"


@dataclass(config=ConfigDict(extra="forbid"), frozen=True)
class ContinueSignal(AwakeSignal):
    """Continue work on the receiving agent, retaining or starting a reflex there."""

    decision: SummonDecision
    destination: ChannelAddress
    agent_id: str  # The requesting agent, kept as the handoff's source.
    user_profile: UserProfile
    thread_id: UUID7  # Existing execution thread on the continuing reflex.
    origin: ChannelAddress  # Surface that owns the continuing reflex.
    source_address: ChannelAddress  # Original source of the continuing reflex.
    agent_preferences: AgentPreferenceMap = field(
        default_factory=dict, repr=False, kw_only=True
    )

    target_mode: ResponseTargetMode = "sub"
    # Absent when the destination wakes independently.
    woke_at: AwareDatetime | None = None
    run_name: RunName = "summon"  # The run label carried through the handoff.
    user_prompt: str | None = None  # Prepared prompt when continuing existing work.

    source_conversation_id: UUID7 | None = None
    source_thread_address: ChannelAddress | None = (
        None  # Source of referenced ledger messages.
    )
    source_thread_message_ids: list[UUID7] = field(
        default_factory=list
    )  # Source ledger messages carried into this handoff.

    record_handoff: bool = (
        False  # Whether this continuation must record an ownership change.
    )
    source_run_id: str | None = None  # Requesting run recorded on the ownership change.
    source_model_message_id: UUID7 | None = (
        None  # Requesting model message on the ownership change.
    )

    resume_batch_id: UUID7 | None = None  # Human-response batch being resumed.
    tool_results: dict[str, str] | None = None  # Resolved graph tool calls to continue.
    command_request_id: UUID7 | None = (
        None  # Command whose completion this reflex owes.
    )

    event_kind: Literal["continue_signal"] = "continue_signal"


# One question's answer: the text typed or the one choice picked, or the choices
# picked on a multi-select question.
type QuestionAnswer = str | list[str]


class DeferredActionBatchResponse(BaseModel, AwakeSignal):
    batch_id: UUID7
    responder_id: str = ""

    answers: dict[UUID7, QuestionAnswer] = Field(default_factory=dict)
    approvals: dict[UUID7, bool] = Field(default_factory=dict)
    allow_session: bool = False

    event_kind: Literal["action_batch_response"] = "action_batch_response"


@dataclass(config=ConfigDict(extra="forbid"), frozen=True)
class NudgeSignal(BaseSignal):
    """Ask the running invocation to read pending messages from its thread."""

    event_kind: Literal["nudge_signal"] = "nudge_signal"


class AsleepSignal(BaseModel, BaseSignal):
    """Request interruption of an active invocation, not resumable suspension."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    invocation_id: UUID7 | None = Field(
        default=None, description="Invocation to interrupt."
    )
    thread: ThreadKey | None = Field(
        default=None, description="Original surface of the reflex to interrupt."
    )

    event_kind: Literal["asleep_signal"] = "asleep_signal"

    @model_validator(mode="after")
    def target(self) -> Self:
        if (self.invocation_id is None) == (self.thread is None):
            raise ValueError(
                "An asleep signal requires exactly one invocation or thread"
            )
        return self


type Signal = Annotated[
    DrivenAwakeSignal
    | NativeAwakeSignal
    | CommandSignal
    | DrivenGatewaySignal
    | NativeGatewaySignal
    | SummonSignal
    | ContinueSignal
    | DeferredActionBatchResponse
    | NudgeSignal
    | AsleepSignal,
    Field(discriminator="event_kind"),
]

signal_adapter: TypeAdapter[Signal] = TypeAdapter(Signal)


class StillAwake(RuntimeError):
    """A kick refused because a reflex is still awake on the thread it was asked
    on: a thread holds one at a time."""

    def __init__(self) -> None:
        super().__init__("A turn is still running in this thread.")
