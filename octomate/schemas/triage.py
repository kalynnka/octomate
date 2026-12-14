"""Gateway decisions a run leaves."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Annotated, Literal, NamedTuple, TypedDict

from octomate_protocol.gateway import GatewayTool
from pydantic import UUID7, BaseModel, ConfigDict, Field
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import DeferredToolRequests

from octomate.config.agents import AgentRouteModelName
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.model import ModelMeta
from octomate.types.json import JsonObject

ResponseTargetMode = Literal["main", "sub"]
# How the react loop was entered, and thus what to call the agent run it drives:
# `react` (an initial reaction to an inbound message), `summon` (a handoff to another
# agent), `teleport` (the same agent resuming in a forked sub-thread), or `resume`
# (continuing after human review). Labels each run's span and any batch it defers.
RunName = Literal["react", "summon", "teleport", "resume", "command"]

# What one `inspect` reveals. One facet per call, because each spell needs exactly one —
# a route for `summon`, a place for anything that lands somewhere, a project for
# `teleport` — and the routes alone run long enough that showing everything every time
# buried the line the caller came for. A tool result is the only place a per-user
# list can reach the model without forking a cached prompt segment.
InspectFacet = Literal["routes", "destinations"]
# The `teleport` deferral's declared metadata kind. The suspender and dispatch graph
# classify the deferral by this kind rather than the tool name, so the gateway (which
# emits it) and `reflex` (which resolves it) agree on one value without matching on
# the name.
TELEPORT_DEFER_KIND = "teleport"


class AgentRouteKey(NamedTuple):
    """An agent and a model, or None for the agent's native default."""

    agent_id: str
    model: AgentRouteModelName | None  # None preserves the harness's native default.


class SpellTarget(BaseModel):
    """Base of the places a spell's `destination` argument can name.

    A variant per place rather than one free string, so a tool definition says what
    it accepts instead of documenting it in prose. Channel IDs are runtime values:
    the schema stays stable while the tool validates reachability and access.
    """

    model_config = ConfigDict(frozen=True)


class HereTarget(SpellTarget):
    """This conversation, as it stands."""

    kind: Literal["here"] = "here"


class DirectTarget(SpellTarget):
    """The asking user's direct messages on a connected channel."""

    kind: Literal["dm"] = "dm"

    channel: str | None = Field(
        default=None,
        description="The connected channel ID; omit for this conversation's channel.",
    )


type SchemeTarget = DirectTarget
type SendTarget = Annotated[HereTarget | DirectTarget, Field(discriminator="kind")]

HERE_TARGET = HereTarget()
DIRECT_TARGET = DirectTarget()


class MessageDelivery(TypedDict):
    kind: Literal["message"]
    segment_index: int  # First segment in the group rendered as a message.
    platform_id: str


class FileDelivery(TypedDict):
    kind: Literal["file"]
    segment_index: int
    filename: str
    platform_id: str  # The channel's file ID or the ID of the message carrying it.


type Delivery = Annotated[MessageDelivery | FileDelivery, Field(discriminator="kind")]


class DeliveryFailure(TypedDict):
    segment_index: int  # First unconfirmed segment in the original request.
    reason: str


type DeliveryStatus = Literal["published", "delivered", "partial"]


@dataclass
class DeliveryResult:
    deliveries: list[Delivery] = field(default_factory=list)
    failure: DeliveryFailure | None = None

    @property
    def platform_message_id(self) -> str | None:
        return self.deliveries[0]["platform_id"] if self.deliveries else None

    @property
    def status(self) -> DeliveryStatus:
        if self.failure is not None:
            return "partial"
        return "delivered" if self.deliveries else "published"


class SendResult(BaseModel):
    status: DeliveryStatus = Field(
        description="Published to the thread, confirmed by the channel, or stopped after some confirmations."
    )
    thread_message_id: UUID7
    deliveries: list[Delivery] = Field(
        description="Channel confirmations in send order, using zero-based input segment indices."
    )
    failure: DeliveryFailure | None = None


class SummonDecision(BaseModel):
    """The selected agent and self-contained brief for a run or handoff."""

    action: Literal["summon"] = "summon"
    reason: str
    agent_id: str
    model: AgentRouteModelName | None = Field(
        description="Selected model, or null to use the harness's native default."
    )
    effort: str | None = None
    hint: str
    brief: str = Field(
        max_length=8_000,
        description="The receiver's whole opening prompt, refused over the cap rather "
        "than trimmed: what it leaves out, the receiver reads back through the "
        "handoff. Eight thousand characters is roughly two thousand tokens — the "
        "size a distilled handoff runs to, and well short of a pasted transcript.",
    )

    @property
    def key(self) -> AgentRouteKey:
        return AgentRouteKey(agent_id=self.agent_id, model=self.model)


class SchemeDecision(BaseModel):
    """Take this turn to the asking user's DM, from a brief.

    No agent is named: whoever already handles that user's DM picks the work up, so a
    group can never point someone's private assistant at an agent it chose. The
    receiver is resolved against the DM's own thread, which is why this carries a brief
    rather than a route.
    """

    action: Literal["scheme"] = "scheme"
    hint: str = Field(
        description="The line that opens the conversation over there. Nothing is "
        "posted where the request came from — the run's own reply closes that out."
    )
    brief: str = Field(max_length=8_000)
    destination: ChannelAddress = Field(
        description="Which direct messages, resolved by the gateway using the "
        "requesting user's linked identity, never a model-supplied user ID."
    )


class TeleportDecision(BaseModel):
    """The same agent continues somewhere else, its history with it; Reflex
    performs the move. A run ends on it — Inkling by deferring the call, a runtime
    a tool result cannot suspend by being interrupted on the recorded decision and
    ending its turn as the same deferral — and the graph resumes the agent in the
    new place: a sub-thread, a crossing, or this very thread when the move is only
    into a project's workspace.
    """

    action: Literal["teleport"] = "teleport"
    agent_id: str = Field(
        description="The driven agent selected to resume the history at the destination."
    )
    hint: str = Field(description="The short, user-facing thread-starter message.")
    destination: ChannelAddress = Field(
        description="Where the move goes: the chat a new thread opens in, or this "
        "conversation when the move only binds it to a project. A spell that names "
        "none means the current conversation, resolved before the decision exists."
    )
    new_thread: bool = Field(
        default=True,
        description="Create a thread at the address; false only binds the current thread to a project.",
    )
    project: str | None = Field(
        default=None,
        description="The project the thread landed in is bound to, and whose "
        "workspace the agent resumes in; None carries the conversation only.",
    )
    resume: bool = Field(
        default=False,
        description="Whether the agent carries on at once in a new thread; false "
        "waits for the next message there. Binding the current thread to a project "
        "always resumes the agent, regardless of this flag.",
    )
    prompt: str | None = Field(
        default=None,
        description="The user's next message, sent where the move lands; only the "
        "console's own Teleport has one.",
    )

    def metadata(self) -> JsonObject:
        """What the deferral carries, as plain values: enough for the graph to
        rebuild this decision at its boundary."""
        return {
            "kind": TELEPORT_DEFER_KIND,
            "hint": self.hint,
            "destination": asdict(self.destination),
            "new_thread": self.new_thread,
            "project": self.project or "",
            "resume": self.resume,
        }

    def deferral(self, tool_call_id: str) -> DeferredToolRequests:
        """This move as the deferral the graph performs — what an interrupted
        runtime's turn ends with, shaped as Inkling's own `CallDeferred` is."""
        return DeferredToolRequests(
            calls=[
                ToolCallPart(
                    tool_name=GatewayTool.TELEPORT,
                    args={
                        "hint": self.hint,
                        "destination": asdict(self.destination),
                        "new_thread": self.new_thread,
                        "project": self.project,
                        "resume": self.resume,
                    },
                    tool_call_id=tool_call_id,
                )
            ],
            metadata={tool_call_id: self.metadata()},
        )


# Every decision a gateway can record for the graph to act on after the turn.
type GatewayDecision = Annotated[
    SummonDecision | SchemeDecision | TeleportDecision, Field(discriminator="action")
]
# Which of those a decision is, by its `action`.
type GatewayAction = Literal["summon", "scheme", "teleport"]


@dataclass(frozen=True)
class AgentRoute:
    """A summonable (agent, model) pair with metadata from its model catalog."""

    agent_id: str
    model: AgentRouteModelName
    meta: ModelMeta

    @property
    def key(self) -> AgentRouteKey:
        return AgentRouteKey(agent_id=self.agent_id, model=self.model)

    def __str__(self) -> str:
        return f"- agent_id={self.agent_id}, model={self.model!r}: {self.meta}"
