"""Channel addresses and agent conversations."""

from __future__ import annotations

from dataclasses import field, fields
from functools import cached_property
from typing import TYPE_CHECKING, Annotated, NamedTuple

from arcanus import (
    BaseTransmuter,
    Identity,
    RelationCollection,
    Relationships,
    Transient,
    Transmuter,
)
from arcanus.dataclass import dataclass as arcanus_dataclass
from pydantic import (
    UUID7,
    ConfigDict,
    Field,
    SerializeAsAny,
    ValidateAs,
    with_config,
)
from pydantic.dataclasses import dataclass
from pydantic_ai import Conversation as PydanticConversation
from pydantic_ai.messages import ModelMessage as PydanticModelMessage
from typing_extensions import TypedDict
from uuid_utils.compat import uuid7

from octomate.config.agents.common import AgentRouteModelName
from octomate.models.conversation import Conversation as ConversationModel
from octomate.models.conversation import (
    ConversationCompaction as ConversationCompactionModel,
)
from octomate.models.conversation import ConversationRun as ConversationRunModel
from octomate.schemas.base import sqlalchemy_materia
from octomate.schemas.messages import ModelRequest, ModelResponse
from octomate.schemas.runs import AgentRun, ExternalAgentRun
from octomate.types.conversations import ChatType
from octomate.types.permissions import AgentPermissionMode

if TYPE_CHECKING:
    from octomate.schemas.thread import ThreadKey


@with_config(ConfigDict(extra="allow"))
class AddressMetadata(TypedDict, total=False):
    """What a channel adds to an address to show it; each channel types its own."""

    name: str
    # Lists what is inside; set on a place to open, absent on one to land in.
    inside: str
    # Why a thread cannot land here; absent on an address that can be used.
    barred: str


@dataclass(frozen=True, eq=False)
class ChannelAddress:
    """One surface on a channel — a DM, a group, a thread — and the user spoken to
    on it."""

    channel_tentacle_id: Annotated[
        str,
        Field(
            description="Connected channel ID from an inspected or known address; not a platform chat ID."
        ),
    ]
    chat_type: Annotated[
        ChatType,
        Field(
            description="Surface type copied from the address. A thread may be private or shared; preserve shared separately."
        ),
    ]
    chat_id: Annotated[
        str,
        Field(
            description="Platform chat ID from the address, not an Octomate thread or conversation ID. Preserve an empty value returned for a DM."
        ),
    ]
    user_id: Annotated[
        str,
        Field(
            description="Requesting user's linked identity on this channel, copied from the address; not the bot ID or Octomate account ID."
        ),
    ]
    channel_thread_id: Annotated[
        str | None,
        Field(
            description="Platform thread ID, such as Slack thread_ts; never an Octomate Thread.id. Use null on a parent address when creating a new thread."
        ),
    ] = None
    shared: Annotated[
        bool,
        Field(
            description="Whether people besides user_id can read this surface. Preserve the address's visibility; do not infer it from chat_type or omit a known true value."
        ),
    ] = False
    metadata: Annotated[
        AddressMetadata,
        Field(
            description="Discovery hints, not address identity: inside is passed to inspect to browse a container; barred explains why landing is unavailable. Preserve channel-specific extras."
        ),
    ] = field(default_factory=AddressMetadata, compare=False)

    # A channel's subclass only types `metadata`, so it is still the same address.
    def __eq__(self, other: object) -> bool:
        return isinstance(other, ChannelAddress) and all(
            getattr(self, field.name) == getattr(other, field.name)
            for field in fields(self)
            if field.compare
        )

    def __hash__(self) -> int:
        return hash(
            tuple(getattr(self, field.name) for field in fields(self) if field.compare)
        )

    @cached_property
    def key(self) -> ThreadKey:
        # The thread schema imports ChannelAddress.
        from octomate.schemas.thread import ThreadKey

        return ThreadKey.model_validate(self)

    @cached_property
    def group_id(self) -> str:
        return self.chat_id if self.chat_type == "group" else ""

    @cached_property
    def user_memory_key(self) -> str:
        return f"user:{self.channel_tentacle_id}:{self.user_id}"

    def __str__(self) -> str:
        return (
            f"{self.channel_tentacle_id}/{self.chat_type}/{self.chat_id}"
            f"/{self.channel_thread_id or '-'}/{self.user_id}"
        )


class ConversationKey(NamedTuple):
    """Identity of an agent conversation: the owning thread, the agent, and —
    for a context spawned by one of that agent's runs — the subagent. The
    empty subagent_id is the agent's own conversation (the
    `Thread.channel_thread_id` sentinel convention): a thread owns one bare
    conversation per agent, so
    every sender in a group thread keys to that one, independent of who woke
    it; each subagent keys to its own."""

    thread_id: UUID7
    agent_id: str
    subagent_id: str = ""


@sqlalchemy_materia.bless(ConversationRunModel)
class ConversationRun(BaseTransmuter):
    """A run in a conversation's history: one it ran, or one it was forked with."""

    model_config = ConfigDict(from_attributes=True)

    conversation_id: Annotated[UUID7, Identity]
    run_id: Annotated[str, Identity]


@sqlalchemy_materia.bless(ConversationCompactionModel)
class ConversationCompaction(BaseTransmuter):
    """A shared compaction in a conversation's own or frozen inherited history."""

    model_config = ConfigDict(from_attributes=True)

    conversation_id: Annotated[UUID7, Identity]
    compaction_id: Annotated[UUID7, Identity] = Field(
        description="Shared compaction identity; deletion is blocked while a conversation still includes it.",
    )
    position: int | None = Field(
        default=None,
        ge=0,
        description="Zero-based compaction order in this conversation; None when the order has not been established.",
    )

    def __lt__(self, other: ConversationCompaction) -> bool:
        return (self.position if self.position is not None else -1) < (
            other.position if other.position is not None else -1
        )

    def __gt__(self, other: ConversationCompaction) -> bool:
        return (self.position if self.position is not None else -1) > (
            other.position if other.position is not None else -1
        )


@sqlalchemy_materia.bless(ConversationModel)
@arcanus_dataclass(kw_only=True)
class Conversation(Transmuter, PydanticConversation):
    """One agent's model context within a thread, keyed by thread, agent and
    subagent. messages is the effective context loaded by the store; the store's
    history() reads the original run archive.
    """

    id: Annotated[UUID7, Identity] = Field(default_factory=uuid7, frozen=True)
    conversation_id: str = Field(default="", init=False)
    version: int = Field(default=1, exclude=True, repr=False)
    external_id: str | None = None
    transcript_file_id: UUID7 | None = Field(
        default=None,
        description="Live native transcript, or the independent starting copy of an imported fork.",
    )

    thread_id: UUID7 = Field(
        frozen=True,
        description=(
            "The owning thread; with agent_tentacle_id it is the conversation's "
            "identity."
        ),
    )
    agent_tentacle_id: str = Field(
        frozen=True,
        description=(
            "The owning configured agent; with thread_id it is the conversation's "
            "identity."
        ),
    )
    subagent_id: str = Field(
        default="",
        frozen=True,
        description=(
            "Empty for the agent's own conversation in the thread; a subagent's "
            "stable identity (Claude agentId, Codex child thread id, a "
            "commission's name) for a context spawned by one run."
        ),
    )
    parent_conversation_id: UUID7 | None = Field(
        default=None,
        frozen=True,
        description=(
            "The conversation whose run spawned this subagent's context — set "
            "iff subagent_id is. Which parent turn drove each child run stays "
            "on the run (parent_run_id)."
        ),
    )

    name: str | None = None
    status: str = "active"
    model: AgentRouteModelName | None = Field(
        default=None,
        description="Explicit model route. Omit to inherit the user's default.",
    )
    permission_mode: AgentPermissionMode | None = Field(
        default=None,
        description=(
            "Approval posture this conversation's agent works under, in that agent's "
            "own vocabulary. None declares nothing, and the agent's configured "
            "default decides. Seeded from the project at creation and owned here "
            "after, so a change made mid-thread is never revoked by a later ensure."
        ),
    )
    effort: str | None = Field(
        default=None,
        description=(
            "Reasoning effort this conversation's runs ask for, one of the levels its "
            "agent's route claims for the model. None declares nothing, and the "
            "runtime's own default decides. A run given an effort of its own, as a "
            "summon is, uses that one instead."
        ),
    )
    allowed_tools: list[str] = Field(
        default_factory=list,
        description=(
            "Tools the user allowed for the life of this conversation ('allow for "
            "session'), auto-approved without raising a card again."
        ),
    )

    runs: RelationCollection[AgentRun | ExternalAgentRun] = Relationships()
    messages: SerializeAsAny[
        Annotated[
            list[PydanticModelMessage],
            ValidateAs(list[ModelRequest | ModelResponse], lambda messages: messages),
            Transient,
        ]
    ] = Field(
        default_factory=list,
        description="Effective context populated by ConversationManager.get with with_messages=True; an ordinary list, not a persistence relationship.",
    )
    new_message_index: Annotated[int | None, Transient] = field(
        default=None, compare=False
    )

    def __post_init__(self) -> None:
        self.conversation_id = str(self.id)

    @property
    def ledger_messages(self) -> list[ModelRequest | ModelResponse]:
        """Context messages with ledger identities, for persistence operations."""
        messages: list[ModelRequest | ModelResponse] = []
        for message in self.messages:
            if not isinstance(message, ModelRequest | ModelResponse):
                raise TypeError("context contains a message without a ledger identity")
            messages.append(message)
        return messages

    @property
    def native_run_ids(self) -> set[str]:
        """Native runs with a completed transcript range, safe to skip on replay.

        Empty hook reservations and incomplete imports still need their transcript.
        """
        return {
            run.id
            for run in self.runs
            if isinstance(run, ExternalAgentRun) and run.end_offset is not None
        }

    @property
    def latest_run(self) -> AgentRun | ExternalAgentRun | None:
        """The last run in the loaded, ordered history, or None before the first run."""
        return self.runs[-1] if self.runs else None

    @property
    def key(self) -> ConversationKey:
        return ConversationKey(self.thread_id, self.agent_tentacle_id, self.subagent_id)
