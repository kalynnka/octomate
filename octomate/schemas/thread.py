"""The thread ledger: threads, their messages, message bindings and handoffs."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Literal, Self

from arcanus import (
    BaseTransmuter,
    Identity,
    Relation,
    RelationCollection,
    Relationships,
    provided,
)
from pydantic import (
    UUID7,
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    computed_field,
    model_validator,
)
from uuid_utils.compat import uuid7

from octomate.config.agents import AgentRouteModelName
from octomate.models import thread as thread_models
from octomate.schemas.artifacts import Artifact
from octomate.schemas.base import sqlalchemy_materia
from octomate.schemas.commands import CommandIntent, CommandOutcome
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.pagination import PagedCriteria
from octomate.schemas.project import Project
from octomate.schemas.segments import MessageSegment
from octomate.schemas.user import UserProfile
from octomate.types.conversations import ChatType
from octomate.types.threads import (
    ChannelActorKind,
    KickOutcome,
    MessageBindingKind,
    ThreadKind,
    ThreadMessageDirection,
    ThreadStatus,
)
from octomate.utils import separate_zh_chars

if TYPE_CHECKING:
    from octomate.schemas.messages import ModelMessage, ModelRequest, ModelResponse

# The kinds that are a piece of work, and so can carry a project. A DM or a group chat
# outlives every project in it, and the binding is frozen.
ATTRIBUTABLE_KINDS: frozenset[ThreadKind] = frozenset({"thread", "native_thread"})


# One spelling for "no thread". A channel that reports it as `""` — Lark's does, for
# a message carrying neither a root nor a thread id — would otherwise file the same
# chat under a second row, and under the other of the two unique indexes at that,
# since `""` is not NULL and NULL is what the chat-room index looks for.
ChannelThreadId = Annotated[
    str | None,
    AfterValidator(lambda thread_id: thread_id or None),
]


class ThreadKey(BaseModel, frozen=True):
    """The channel's identity for a thread: channel, chat type, chat id, and the
    platform's thread id."""

    model_config = ConfigDict(from_attributes=True)

    channel_tentacle_id: str
    chat_type: ChatType
    chat_id: str
    channel_thread_id: ChannelThreadId = None

    def address(self, user_id: str) -> ChannelAddress:
        """The surface this key names, spoken to `user_id`."""
        return ChannelAddress(
            channel_tentacle_id=self.channel_tentacle_id,
            chat_type=self.chat_type,
            chat_id=self.chat_id,
            channel_thread_id=self.channel_thread_id,
            user_id=user_id,
        )

    def __str__(self) -> str:
        return (
            f"{self.channel_tentacle_id}/{self.chat_type}/"
            f"{self.chat_id}/{self.channel_thread_id or '-'}"
        )


class MessageSearchHit(BaseModel):
    id: UUID7 = Field(
        description="The chat row or model message shown in the timeline."
    )
    model_id: UUID7 | None = Field(
        description="The model row to open, absent for unbound chat."
    )
    role: Literal["user", "assistant"]
    excerpt: str


@sqlalchemy_materia.bless(thread_models.ThreadMessageFTS)
class ThreadMessageFTS(BaseTransmuter):
    """A row of the ledger's full-text index, with its search rank."""

    model_config = ConfigDict(from_attributes=True)

    rowid: Annotated[int | None, Identity] = None
    message_id: UUID7
    message_text: str
    rank: float | None = None


@sqlalchemy_materia.bless(thread_models.ThreadLedger)
class ThreadLedger(BaseTransmuter):
    """A ledger a thread shows: the messages delivered to one thread, up to a cut."""

    model_config = ConfigDict(from_attributes=True)

    thread_id: Annotated[UUID7, Identity]
    ledger_id: Annotated[UUID7, Identity] = Field(
        description="The thread whose delivered messages make up this ledger."
    )
    cut_message_id: UUID7 | None = Field(
        default=None,
        description=(
            "The ledger's last message the thread shows, frozen at the fork that "
            "shared it; None for the thread's own ledger, shown whole as it grows."
        ),
    )


@sqlalchemy_materia.bless(thread_models.ThreadCursor)
class ThreadCursor(BaseTransmuter):
    """The agent's reading position and the owner's target on a chat surface."""

    model_config = ConfigDict(from_attributes=True)

    thread_id: Annotated[UUID7, Identity]
    position: UUID7 | None = Field(
        default=None,
        description="ID of the last message the agent accepted. Reading resumes after it.",
    )
    target: UUID7 | None = Field(
        default=None,
        description="ID of the last message the owner asked the agent to read, inclusive.",
    )


@sqlalchemy_materia.bless(thread_models.ThreadMessage)
class ThreadMessage(BaseTransmuter):
    """One line of the thread ledger: who said what, when, and the model messages
    it is bound to."""

    model_config = ConfigDict(from_attributes=True)

    id: Annotated[UUID7, Identity] = Field(default_factory=uuid7, frozen=True)
    kind: Literal["message", "command", "artifact"] = Field(
        default="message",
        frozen=True,
        description="Whether this ledger row is a chat message, explicit command, or artifact reference.",
    )
    thread_id: UUID7
    platform_message_id: str | None = None
    reply_id: str = ""
    # When the message happened, and what the ledger orders on: a platform's or a
    # transcript's clock where one is known, else when Octomate recorded it. Never unset
    # — the order is only total if every row has one. `created_at` stays the bookkeeping
    # answer to "when was this written", which for replayed history is a different
    # instant entirely.
    happened_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    direction: ThreadMessageDirection
    actor_kind: ChannelActorKind
    user_id: str = ""
    agent_tentacle_id: str | None = None
    sender_id: UUID7 = Field(
        description=(
            "The sender's registry profile row (user_profiles); `sender` "
            "resolves it. Inbound: the platform account; outbound: the channel "
            "bot or a native session's pseudo-user."
        ),
    )
    sender: Relation[UserProfile] = Field(default_factory=Relation, frozen=True)
    segments: list[MessageSegment] = Field(default_factory=list)
    message_text: str | None = Field(default=None, frozen=True)
    raw: str = ""
    created_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))

    model_messages: RelationCollection[ModelRequest | ModelResponse] = Relationships()

    def search_entry(self) -> ThreadMessageFTS | None:
        if not self.message_text:
            return None
        return ThreadMessageFTS(
            message_id=self.id, message_text=separate_zh_chars(self.message_text)
        )

    def render_prompt(self, *, ceiling: int = 0) -> str:
        """Render segments and the loaded sender for an agent's input or recap."""
        if self.kind != "message":
            return ""
        text = "\n".join(str(segment) for segment in self.segments)
        if not text:
            return ""
        if ceiling and len(text) > ceiling:
            text = f"{text[:ceiling]}…"
        sender = self.sender.peek()
        display_name = (
            (sender.name or sender.nickname or "anonymous")
            if sender is not None
            else "anonymous"
        )
        owner = sender.user.peek() if sender is not None else None
        ids = (
            f"{self.user_id}, user:{owner.username}"
            if owner is not None
            else self.user_id
        )
        platform_id = (
            f" #msg:{self.platform_message_id}" if self.platform_message_id else ""
        )
        return f"{display_name} ({ids}){platform_id}:\n{text}"

    def __lt__(
        self, other: ModelMessage | ModelRequest | ModelResponse | ThreadMessage
    ) -> bool:
        return self.id < other.id

    def __gt__(
        self, other: ModelMessage | ModelRequest | ModelResponse | ThreadMessage
    ) -> bool:
        return self.id > other.id

    def __str__(self) -> str:
        """One line of a page: the row id, the `#msg:<id>` handle a brief cites,
        when, who, and what was said."""
        handle = f" #msg:{self.platform_message_id}" if self.platform_message_id else ""
        who = self.agent_tentacle_id or self.user_id or self.actor_kind
        return (
            f"{self.id}{handle} {self.happened_at:%Y-%m-%d %H:%M} "
            f"{self.actor_kind} {who}: {self.message_text or ''}"
        )


@sqlalchemy_materia.bless(thread_models.ThreadCommand)
class ThreadCommand(ThreadMessage):
    """A durable command receipt and its outcome, never ordinary prompt input.

    The inherited delivery key identifies retries. Record the receipt before
    invoking the runtime; an absent outcome does not make replay safe.
    """

    # Pydantic freezes this field; ty incorrectly treats it as writable.
    kind: Literal["command"] = Field(default="command", frozen=True)  # ty: ignore[incompatible-mutable-override]
    conversation_id: UUID7 | None = Field(
        description="The command's target conversation; null after that conversation is deleted."
    )
    intent: CommandIntent = Field(
        description="Explicit command intent with raw arguments and resolved attachments."
    )
    outcome: CommandOutcome | None = Field(
        default=None,
        description="Recorded command outcome; null means no terminal outcome was recorded, not permission to retry.",
    )

    @model_validator(mode="after")
    def has_delivery_id(self) -> Self:
        """A durable receipt must identify the delivery it protects from replay."""
        if not self.platform_message_id:
            raise ValueError("command deliveries require a platform_message_id")
        return self


@sqlalchemy_materia.bless(thread_models.ThreadArtifact)
class ThreadArtifact(ThreadMessage):
    """A ledger card referencing separately owned artifact content.

    Generic ledger responses contain `artifact_id` only. The row's own `id`
    identifies this appearance for live/history deduplication and fork cuts.
    Artifact data requires an independently authorized read.
    """

    kind: Literal["artifact"] = Field(default="artifact", frozen=True)  # ty: ignore[incompatible-mutable-override]
    artifact_id: UUID7 = Field(
        frozen=True,
        description="Referenced artifact UUID, distinct from this ledger row's UUID.",
    )
    artifact: Relation[Artifact] = Field(
        default_factory=Relation,
        exclude=True,
        repr=False,
        description="Content relation for persistence, never included in ledger serialization.",
    )


@sqlalchemy_materia.bless(thread_models.MessageBinding)
class MessageBinding(BaseTransmuter):
    """A link between a ledger message and a model message, by kind and run."""

    model_config = ConfigDict(from_attributes=True)

    thread_message_id: Annotated[UUID7, Identity]
    model_message_id: Annotated[UUID7, Identity]
    kind: Annotated[MessageBindingKind, Identity]
    run_id: str
    tool_call_id: str | None = None
    position: int = 0
    created_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))


@sqlalchemy_materia.bless(thread_models.Handoff)
class Handoff(BaseTransmuter):
    """A recorded change of the agent owning a thread, and where it came from."""

    model_config = ConfigDict(from_attributes=True)

    id: Annotated[UUID7, Identity] = Field(default_factory=uuid7, frozen=True)
    thread_id: UUID7
    source_agent_tentacle_id: str | None = None
    to_agent_tentacle_id: str
    to_model: AgentRouteModelName | None = None
    reason: str = ""
    hint: str = ""
    brief: str = ""
    source_conversation_id: UUID7 | None = None
    target_conversation_id: UUID7 | None = None
    source_run_id: str | None = None
    source_model_message_id: UUID7 | None = None
    created_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))

    def __lt__(self, other: Handoff) -> bool:
        return self.id < other.id

    def __gt__(self, other: Handoff) -> bool:
        return self.id > other.id


@sqlalchemy_materia.bless(thread_models.Kick)
class Kick(BaseTransmuter):
    """One reflex from waking to falling asleep: how long a kick took, whatever
    runs and moves it held."""

    model_config = ConfigDict(from_attributes=True)

    id: Annotated[UUID7, Identity] = Field(default_factory=uuid7, frozen=True)
    thread_id: UUID7
    woke_at: AwareDatetime
    slept_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    outcome: KickOutcome


@sqlalchemy_materia.bless(thread_models.Thread)
class Thread(BaseTransmuter):
    """One chat surface in the ledger: its kind and channel key, the project its
    work is in, and the handoffs that say which agent owns it."""

    model_config = ConfigDict(from_attributes=True)

    id: Annotated[UUID7, Identity] = Field(default_factory=uuid7, frozen=True)
    kind: ThreadKind = Field(
        frozen=True,
        description=(
            "Which surface this thread is. Native ingest records `native_thread` "
            "when the row is created; only a `thread` and a `native_thread` may "
            "carry a project."
        ),
    )
    owner_id: UUID7 | None = Field(
        default=None,
        description="The registered owner of this thread, independent of its agent or execution mode.",
    )

    chat_type: ChatType
    chat_id: str
    channel_tentacle_id: str
    channel_thread_id: str | None = Field(
        default=None,
        description=("The platform's own thread id; None unless `kind` is `thread`."),
    )
    parent_thread_id: UUID7 | None = Field(
        default=None,
        description=(
            "The thread this one was opened inside — a kick in a chat room works "
            "in a thread of its own, while the chat everyone sees stays on the chat "
            "room. None for a thread nobody opened; one level deep, never a chain."
        ),
    )
    entry_message_id: UUID7 | None = Field(
        default=None,
        description="The group-main message that started this task; None for tasks without a recorded entry.",
    )
    title: str | None = Field(
        default=None,
        description=(
            "What this thread goes by in a listing. Taken from the first thing a "
            "person said in it, and replaced by a name the runtime grabbed for "
            "itself — a Claude session's own ai-title. None until the thread has "
            "been spoken in, and a listing then falls back to the surface."
        ),
    )
    project_id: UUID7 | None = Field(
        default=None,
        description=(
            "The declared project this thread's work is in; None is unattributed, "
            "which is what a chat thread and a directory no project claims both "
            "produce. Set once — when the row is created, or later by "
            "`ThreadManager.bind` for a thread that had none — and never moved "
            "after that: an external session's history is full of absolute paths, "
            "so a thread that changed project would resume its sessions somewhere "
            "they do not fit. Not frozen, because settable once from None is a rule "
            "the manager can state and a field cannot."
        ),
    )
    worktree: bool = Field(
        default=False,
        frozen=True,
        description="Prepare a persistent Git worktree for each selected project; fixed when the thread is created.",
    )
    status: ThreadStatus = "active"
    # Keep datetime visible to Arcanus for filtering, ordering and cursor bookmarks.
    created_at: Annotated[datetime, AwareDatetime] = Field(
        default_factory=lambda: datetime.now(UTC)
    )
    updated_at: Annotated[datetime, AwareDatetime] = Field(
        default_factory=lambda: datetime.now(UTC)
    )

    project: Relation[Project | None] = Field(
        default_factory=Relation,
        frozen=True,
        exclude=True,
        description="The project this thread's work is in, eagerly loaded.",
    )
    additional_projects: RelationCollection[Project] = Relationships(
        exclude=True,
        description="Additional projects in this thread's workspace, loaded when requested.",
    )
    parent: Relation[Thread | None] = Field(default_factory=Relation, frozen=True)
    entry_message: Relation[ThreadMessage | None] = Field(
        default_factory=Relation,
        frozen=True,
        exclude=True,
        description="The group-main entry message, loaded only when requested.",
    )

    participants: RelationCollection[UserProfile] = Relationships(
        frozen=True, exclude=True
    )
    messages: RelationCollection[ThreadMessage | ThreadCommand | ThreadArtifact] = (
        Relationships()
    )
    handoffs: RelationCollection[Handoff] = Relationships()
    conversations: RelationCollection[Conversation] = Relationships(exclude=True)

    @model_validator(mode="after")
    def kind_agrees_with_the_key(self) -> Self:
        """A tailed thread has a thread address; other surfaces match their chat type."""
        chat_type = "thread" if self.kind == "native_thread" else self.kind
        if chat_type != self.chat_type:
            raise ValueError(
                f"thread {self.key} is a {self.chat_type}, "
                f"but the row calls itself a {self.kind}"
            )
        return self

    @property
    def key(self) -> ThreadKey:
        return ThreadKey(
            channel_tentacle_id=self.channel_tentacle_id,
            chat_type=self.chat_type,
            chat_id=self.chat_id,
            channel_thread_id=self.channel_thread_id,
        )

    @property
    def selected_projects(self) -> list[Project]:
        primary = self.project.value
        return [primary, *self.additional_projects] if primary is not None else []

    @property
    def latest_handoff(self) -> Handoff | None:
        return self.handoffs[-1] if self.handoffs else None

    @computed_field(description="Number of subagent conversations in this thread.")
    @property
    def nested_session_count(self) -> int:
        return sum(
            conversation.parent_conversation_id is not None
            for conversation in self.conversations
        )

    @property
    def active_conversation(self) -> Conversation | None:
        """The handoff target on this thread, or its latest root before any handoff."""
        handoff = self.latest_handoff
        newest_first: Iterator[Conversation] = reversed(self.conversations)
        if handoff is None:
            return next((c for c in newest_first if not c.subagent_id), None)
        return next(
            (c for c in newest_first if c.id == handoff.target_conversation_id), None
        )

    # Arcanus builds ThreadQuery before the circular message schemas are resolved.
    @computed_field(return_type=str | None)
    @provided
    @property
    def active_agent_tentacle_id(self) -> str | None:
        handoff = self.latest_handoff
        if handoff is not None:
            return handoff.to_agent_tentacle_id
        if conversation := self.active_conversation:
            return conversation.agent_tentacle_id
        return self.channel_tentacle_id if self.kind == "native_thread" else None

    @computed_field(return_type=str | None)
    @property
    def active_model(self) -> AgentRouteModelName | None:
        """The active conversation's selection, including a reset to the default."""
        if conversation := self.active_conversation:
            return conversation.model
        # A surface can hand off to a conversation on a separate task thread.
        handoff = self.latest_handoff
        return handoff.to_model if handoff else None


class ThreadQuery(PagedCriteria[Thread]):
    limit: int = Field(default=25, ge=1, le=100)
