"""The thread ledger tables: threads, messages, the ledgers each thread shows,
bindings, handoffs, and the full-text index."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, ClassVar

from arcanus.base import TransmuterProxiedMixin
from pydantic import UUID7, JsonValue
from sqlalchemy import (
    JSON,
    Boolean,
    ColumnElement,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Uuid,
    case,
    select,
    text,
)
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, declared_attr, mapped_column, relationship
from sqlalchemy.sql.functions import coalesce
from uuid_utils.compat import uuid7

from octomate.models.base import Base, MapperArgs, UTCDateTime
from octomate.models.conversation import Conversation
from octomate.types.threads import (
    ChannelActorKind,
    KickOutcome,
    MessageBindingKind,
    ThreadKind,
    ThreadMessageDirection,
    ThreadStatus,
)

if TYPE_CHECKING:
    from octomate.models.artifacts import Artifact
    from octomate.models.messages import ModelMessage
    from octomate.models.project import Project
    from octomate.models.user import UserProfile


class MessageBinding(Base, TransmuterProxiedMixin):
    """Association row between the chat ledger and the model ledger."""

    __tablename__ = "message_binding"

    thread_message_id: Mapped[UUID7] = mapped_column(
        Uuid,
        ForeignKey("thread_messages.id", ondelete="CASCADE"),
        primary_key=True,
    )
    model_message_id: Mapped[UUID7] = mapped_column(
        Uuid,
        ForeignKey("model_messages.id", ondelete="CASCADE"),
        primary_key=True,
    )
    kind: Mapped[MessageBindingKind] = mapped_column(
        String,
        primary_key=True,
    )

    run_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("agent_runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    tool_call_id: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        index=True,
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(UTC),
        index=True,
    )

    thread_message: Mapped[ThreadMessage] = relationship(
        "ThreadMessage",
        overlaps="thread_messages,model_messages",
        lazy="raise_on_sql",
    )

    model_message: Mapped[ModelMessage] = relationship(
        "ModelMessage",
        overlaps="thread_messages,model_messages",
        lazy="raise_on_sql",
    )


class ThreadLedger(Base, TransmuterProxiedMixin):
    """A ledger a thread shows: the messages delivered to one thread, up to a cut.

    Every thread shows its own ledger, whole and still growing. A fork shows each of
    its source's ledgers frozen where they stood at the fork, so whatever either
    thread says afterwards is its own.
    """

    __tablename__ = "thread_ledgers"

    thread_id: Mapped[UUID7] = mapped_column(
        Uuid,
        ForeignKey("threads.id", ondelete="CASCADE"),
        primary_key=True,
    )
    ledger_id: Mapped[UUID7] = mapped_column(
        Uuid,
        ForeignKey("threads.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
        comment="The thread whose delivered messages make up this ledger.",
    )
    cut_message_id: Mapped[UUID7 | None] = mapped_column(
        Uuid,
        ForeignKey("thread_messages.id"),
        nullable=True,
        comment=(
            "The ledger's last message this thread shows, frozen at the fork that "
            "shared it. NULL only for the thread's own ledger, shown whole as it "
            "grows."
        ),
    )


class ThreadCursor(Base, TransmuterProxiedMixin):
    """The agent's reading position and the owner's target on a chat surface."""

    __tablename__ = "thread_cursors"

    thread_id: Mapped[UUID7] = mapped_column(
        Uuid,
        ForeignKey("threads.id", ondelete="CASCADE"),
        primary_key=True,
    )
    position: Mapped[UUID7 | None] = mapped_column(
        Uuid,
        ForeignKey("thread_messages.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="ID of the last message the agent accepted. Reading resumes after it.",
    )
    target: Mapped[UUID7 | None] = mapped_column(
        Uuid,
        ForeignKey("thread_messages.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="ID of the last message the owner asked the agent to read, inclusive.",
    )


class ThreadAdditionalProject(Base):
    """An additional project in a thread's workspace; the primary stays on Thread."""

    __tablename__ = "thread_additional_projects"

    thread_id: Mapped[UUID7] = mapped_column(
        Uuid,
        ForeignKey("threads.id", ondelete="CASCADE"),
        primary_key=True,
        comment="The thread whose workspace includes this additional project.",
    )
    project_id: Mapped[UUID7] = mapped_column(
        Uuid,
        ForeignKey("projects.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
        comment="An additional workspace project, independent of the thread's primary project.",
    )


class Thread(Base, TransmuterProxiedMixin):
    """One IM channel/chat/thread surface, independent of sender and agent."""

    __tablename__ = "threads"
    # One row per thread, and one per chat that is not a thread. A single
    # constraint over all four columns cannot say that: `channel_thread_id` is NULL
    # off a thread, and NULL never equals NULL, so it would let duplicate DMs in.
    __table_args__ = (
        Index(
            "uq_threads_thread",
            "channel_tentacle_id",
            "chat_type",
            "chat_id",
            "channel_thread_id",
            unique=True,
            sqlite_where=text("channel_thread_id IS NOT NULL"),
        ),
        Index(
            "uq_threads_chat",
            "channel_tentacle_id",
            "chat_type",
            "chat_id",
            unique=True,
            # A chat room's sub-threads share its address — they have none of
            # their own — so the key that pins one row per chat has to let them past.
            sqlite_where=text("channel_thread_id IS NULL AND parent_thread_id IS NULL"),
        ),
    )

    id: Mapped[UUID7] = mapped_column(Uuid, primary_key=True, default=uuid7)

    kind: Mapped[ThreadKind] = mapped_column(
        String,
        nullable=False,
        index=True,
        comment=(
            "Which surface this thread is: dm, group, thread, or native_thread. "
            "Written when the row is created and never changed. Only a thread and a "
            "native_thread may carry a project_id."
        ),
    )
    owner_id: Mapped[UUID7 | None] = mapped_column(
        Uuid,
        ForeignKey("users.id", name="threads_owner_id_fkey"),
        nullable=True,
        comment="The registered owner of this thread, independent of its agent or execution mode.",
    )

    chat_type: Mapped[str] = mapped_column(String, nullable=False, index=True)
    chat_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    channel_tentacle_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    channel_thread_id: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        index=True,
        comment=(
            "The platform's own thread id — a Slack thread_ts, a Lark sub-thread's "
            "root message. NULL unless kind is thread."
        ),
    )

    parent_thread_id: Mapped[UUID7 | None] = mapped_column(
        Uuid,
        ForeignKey("threads.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
        comment=(
            "The thread this one was opened inside. A dm and a group chat have no "
            "end, so the work of answering one message there is a thread of its own, "
            "while the chat everyone sees stays on the chat room. NULL for a thread "
            "nobody opened. One level deep: a sub-thread never becomes a parent, so "
            "a thread's ledger is its own or its parent's, never further up."
        ),
    )

    entry_message_id: Mapped[UUID7 | None] = mapped_column(
        Uuid,
        ForeignKey(
            "thread_messages.id",
            name="threads_entry_message_id_fkey",
            ondelete="SET NULL",
            use_alter=True,
        ),
        nullable=True,
        unique=True,
        index=True,
        comment="The group-main message that started this task; NULL for tasks without a recorded entry.",
    )

    title: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        comment=(
            "What this thread goes by in a listing. Taken from the first thing a "
            "person said in it, and replaced by a name the runtime grabbed for "
            "itself — a Claude session's own ai-title, which is about the work "
            "rather than about its opening line. NULL until the thread has been "
            "spoken in, and a listing then falls back to the surface."
        ),
    )

    project_id: Mapped[UUID7 | None] = mapped_column(
        Uuid,
        ForeignKey("projects.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment=(
            "The declared project this thread's work is in; NULL is unattributed. "
            "Set once — when the row is created, or later by binding a thread that "
            "had none — and never moved after that: a thread's project is where its "
            "work happens, and its sessions' history is full of absolute paths, so "
            "moving it would resume them somewhere they do not fit. SET NULL rather "
            "than CASCADE: attribution describes a thread, and losing the project it "
            "named must not take the thread's history with it."
        ),
    )
    worktree: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("0"),
        comment="Prepare a persistent Git worktree for each selected project; fixed when the thread is created.",
    )
    status: Mapped[ThreadStatus] = mapped_column(
        String, nullable=False, default="active", index=True
    )

    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(UTC),
        index=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        index=True,
    )

    # No back reference: a project would collect every thread ever opened in it, and
    # nothing asks that question. Eager, because every reader of a thread's project
    # wants the row, not the id.
    project: Mapped[Project | None] = relationship("Project", lazy="selectin")
    additional_projects: Mapped[list[Project]] = relationship(
        "Project",
        secondary="thread_additional_projects",
        order_by="Project.id",
        lazy="raise_on_sql",
        passive_deletes=True,
    )

    # `remote_side` because both ends are this table: it names the side the foreign
    # key points at, which is what makes this the child's view of its parent rather
    # than the parent's of its children. Loaded only when a reader says so —
    # `ThreadManager.surface` answers the one question anybody asks of it, and a
    # listing that fetched every parent would read the same chat rooms over again.
    parent: Mapped[Thread | None] = relationship(
        "Thread",
        remote_side="Thread.id",
        lazy="raise_on_sql",
    )

    entry_message: Mapped[ThreadMessage | None] = relationship(
        "ThreadMessage",
        foreign_keys=[entry_message_id],
        lazy="raise_on_sql",
    )

    # The ledgers this thread shows: its own, which `__init__` gives every new
    # thread first, and the ones a fork froze into it. Deleting either side leaves
    # the `thread_ledgers` row to the database's cascade.
    ledgers: Mapped[list[Thread]] = relationship(
        "Thread",
        secondary="thread_ledgers",
        primaryjoin="Thread.id == ThreadLedger.thread_id",
        secondaryjoin="Thread.id == ThreadLedger.ledger_id",
        passive_deletes=True,
        lazy="raise_on_sql",
    )

    # Only senders on the thread's own ledger or entry participate. A fork's
    # inherited messages never grant access to the fork.
    participants: Mapped[list[UserProfile]] = relationship(
        "UserProfile",
        secondary="thread_messages",
        primaryjoin=(
            "or_(Thread.id == foreign(ThreadMessage.thread_id), "
            "Thread.entry_message_id == foreign(ThreadMessage.id))"
        ),
        secondaryjoin="UserProfile.id == foreign(ThreadMessage.sender_id)",
        viewonly=True,
        lazy="raise_on_sql",
    )

    # What the thread shows: each of its ledgers' messages, up to that ledger's cut.
    messages: Mapped[list[ThreadMessage]] = relationship(
        "ThreadMessage",
        secondary="thread_ledgers",
        primaryjoin="Thread.id == ThreadLedger.thread_id",
        secondaryjoin=(
            "and_(ThreadMessage.thread_id == foreign(ThreadLedger.ledger_id), "
            "or_(ThreadLedger.cut_message_id.is_(None), "
            "ThreadMessage.id <= ThreadLedger.cut_message_id))"
        ),
        viewonly=True,
        # Conversation order, not insert order. `id` is a uuid7 and so carries the
        # moment of writing, which is the same thing right up until history is replayed:
        # a session Octomate learns of mid-conversation has its backfill written after
        # the live turn that revealed it. It breaks ties, where one instant produced
        # several rows.
        order_by="(ThreadMessage.happened_at, ThreadMessage.id)",
        # A room's ledger has no ceiling, so nothing gets it by accident. Readers
        # that want one row ask `ThreadManager.find_message`; readers that want the
        # whole ledger say so with `selectinload`.
        lazy="raise_on_sql",
    )

    handoffs: Mapped[list[Handoff]] = relationship(
        "Handoff",
        back_populates="thread",
        cascade="all, delete-orphan",
        order_by="Handoff.id",
        lazy="selectin",
    )

    conversations: Mapped[list[Conversation]] = relationship(
        "Conversation",
        back_populates="thread",
        cascade="all, delete-orphan",
        order_by="Conversation.id",
        lazy="noload",
    )

    @hybrid_property
    def active_agent_tentacle_id(self) -> str | None:
        if self.handoffs:
            return self.handoffs[-1].to_agent_tentacle_id
        for conversation in reversed(self.conversations):
            if not conversation.subagent_id:
                return conversation.agent_tentacle_id
        return self.channel_tentacle_id if self.kind == "native_thread" else None

    @active_agent_tentacle_id.inplace.expression
    @classmethod
    def active_agent_expression(cls) -> ColumnElement[str | None]:
        return coalesce[str | None](
            select(Handoff.to_agent_tentacle_id)
            .where(Handoff.thread_id == cls.id)
            .correlate_except(Handoff)
            .order_by(Handoff.id.desc())
            .limit(1)
            .scalar_subquery(),
            select(Conversation.agent_tentacle_id)
            .where(Conversation.thread_id == cls.id, Conversation.subagent_id == "")
            .correlate_except(Conversation)
            .order_by(Conversation.id.desc())
            .limit(1)
            .scalar_subquery(),
            case((cls.kind == "native_thread", cls.channel_tentacle_id)),
        )

    def __init__(self, **values: UUID7 | str | datetime | None) -> None:
        """A new thread, showing its own ledger. A row loaded from the database is
        never constructed, so this runs once per thread, when it is created."""
        super().__init__(**values)
        self.ledgers.append(self)
        self.additional_projects = []


class ThreadMessage(Base, TransmuterProxiedMixin):
    """One user-facing message in a thread's chat ledger."""

    __tablename__ = "thread_messages"

    @declared_attr.directive
    def __mapper_args__(cls) -> MapperArgs:
        return {
            "polymorphic_on": "kind",
            "polymorphic_identity": "message",
            "with_polymorphic": "*",
        }

    # One row per delivery. A platform re-sends a message when it misses an ack, and
    # the second send is the same message — a duplicate here is a duplicate in
    # everyone's scroll-back and a second turn answering what is already answered.
    # `direction` is part of the key because a native runtime files a turn's prompt
    # and the answer to it under one id: the pair is what its transcript names.
    __table_args__ = (
        Index(
            "uq_thread_messages_delivery",
            "thread_id",
            "platform_message_id",
            "direction",
            unique=True,
            sqlite_where=text("platform_message_id IS NOT NULL"),
        ),
    )

    id: Mapped[UUID7] = mapped_column(Uuid, primary_key=True, default=uuid7)
    kind: Mapped[str] = mapped_column(
        String,
        nullable=False,
        server_default="message",
        comment="Whether this ledger row is a chat message, explicit command, or artifact reference.",
    )

    thread_id: Mapped[UUID7] = mapped_column(
        Uuid,
        ForeignKey("threads.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    platform_message_id: Mapped[str | None] = mapped_column(
        String, nullable=True, index=True
    )
    reply_id: Mapped[str] = mapped_column(
        String, nullable=False, default="", index=True
    )
    happened_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, index=True
    )

    direction: Mapped[ThreadMessageDirection] = mapped_column(
        String, nullable=False, index=True
    )
    actor_kind: Mapped[ChannelActorKind] = mapped_column(
        String, nullable=False, index=True
    )
    user_id: Mapped[str] = mapped_column(String, nullable=False, default="", index=True)
    agent_tentacle_id: Mapped[str | None] = mapped_column(
        String, nullable=True, index=True
    )

    sender_id: Mapped[UUID7] = mapped_column(
        Uuid,
        ForeignKey("user_profiles.id"),
        nullable=False,
        index=True,
        comment=(
            "The sender's registry profile row — inbound: the platform account; "
            "outbound: the channel bot or a native session's pseudo-user."
        ),
    )
    # A read-only view keyed off sender_id: the profile's lifecycle belongs to
    # UserManager, so a ledger write never creates or mutates one.
    sender: Mapped[UserProfile] = relationship(
        "UserProfile", lazy="selectin", viewonly=True
    )

    segments: Mapped[JsonValue] = mapped_column(JSON, nullable=False)
    message_text: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    raw: Mapped[str] = mapped_column(String, nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(UTC),
        index=True,
    )

    # The thread the message was delivered to: the ledger it is part of.
    thread: Mapped[Thread] = relationship(
        "Thread",
        foreign_keys=[thread_id],
        lazy="raise_on_sql",
    )
    model_messages: Mapped[list[ModelMessage]] = relationship(
        "ModelMessage",
        secondary=MessageBinding.__table__,
        back_populates="thread_messages",
        order_by="ModelMessage.id",
        lazy="selectin",
        viewonly=True,
        overlaps="thread_message,model_message",
    )


class ThreadCommand(ThreadMessage):
    """A command delivery in the shared ledger, separate from model input."""

    @declared_attr.directive
    def __mapper_args__(cls) -> MapperArgs:
        return {"polymorphic_identity": "command"}

    conversation_id: Mapped[UUID7 | None] = mapped_column(
        Uuid,
        ForeignKey(
            "conversations.id",
            name="fk_thread_command_conversation",
            ondelete="SET NULL",
            use_alter=True,
        ),
        nullable=True,
        comment="The command's target conversation; NULL after that conversation is deleted.",
    )
    intent: Mapped[JsonValue] = mapped_column(
        JSON,
        nullable=True,
        comment="Explicit command intent with raw arguments and resolved attachments.",
    )
    outcome: Mapped[JsonValue] = mapped_column(
        JSON(none_as_null=True),
        nullable=True,
        comment="Recorded command outcome; NULL means no terminal outcome was recorded, not permission to retry.",
    )


class ThreadArtifact(ThreadMessage):
    """An artifact's appearance in a ledger, independent of the content's lifetime."""

    @declared_attr.directive
    def __mapper_args__(cls) -> MapperArgs:
        return {"polymorphic_identity": "artifact"}

    artifact_id: Mapped[UUID7] = mapped_column(
        Uuid,
        ForeignKey("artifacts.id", name="fk_thread_artifact", ondelete="RESTRICT"),
        nullable=True,
        index=True,
        comment="Referenced artifact; its identity and ownership are independent of this ledger row.",
    )
    artifact: Mapped[Artifact] = relationship("Artifact", lazy="raise_on_sql")


class Handoff(Base, TransmuterProxiedMixin):
    """Append-only ownership transfer for a thread."""

    __tablename__ = "channel_handoffs"

    id: Mapped[UUID7] = mapped_column(Uuid, primary_key=True, default=uuid7)

    thread_id: Mapped[UUID7] = mapped_column(
        Uuid,
        ForeignKey("threads.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    source_agent_tentacle_id: Mapped[str | None] = mapped_column(
        String,
        nullable=True,
        index=True,
        comment=(
            "The agent whose turn decided this handoff. NULL when a route claimed "
            "the thread itself and nobody handed it over."
        ),
    )
    source_conversation_id: Mapped[UUID7 | None] = mapped_column(
        Uuid,
        ForeignKey("conversations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    source_run_id: Mapped[str | None] = mapped_column(
        String,
        ForeignKey("agent_runs.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    source_model_message_id: Mapped[UUID7 | None] = mapped_column(
        Uuid,
        ForeignKey("model_messages.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    to_agent_tentacle_id: Mapped[str] = mapped_column(
        String, nullable=False, index=True
    )
    to_model: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    target_conversation_id: Mapped[UUID7 | None] = mapped_column(
        Uuid,
        ForeignKey("conversations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    reason: Mapped[str] = mapped_column(String, nullable=False, default="")
    hint: Mapped[str] = mapped_column(String, nullable=False, default="")
    brief: Mapped[str] = mapped_column(String, nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        default=lambda: datetime.now(UTC),
        index=True,
    )

    thread: Mapped[Thread] = relationship(
        "Thread",
        back_populates="handoffs",
        lazy="raise_on_sql",
    )

    def __lt__(self, other: Handoff) -> bool:
        return self.id < other.id

    def __gt__(self, other: Handoff) -> bool:
        return self.id > other.id


class Kick(Base, TransmuterProxiedMixin):
    """One reflex from waking to falling asleep, written once it is asleep."""

    __tablename__ = "kicks"

    id: Mapped[UUID7] = mapped_column(Uuid, primary_key=True, default=uuid7)
    thread_id: Mapped[UUID7] = mapped_column(
        Uuid,
        ForeignKey("threads.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment=(
            "The thread the kick ended on: where it was asked, or where a move "
            "carried it."
        ),
    )
    woke_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        index=True,
        comment="When the reflex woke, before anything it did.",
    )
    slept_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        nullable=False,
        comment="When the reflex fell asleep, every run and move of the kick over.",
    )
    outcome: Mapped[KickOutcome] = mapped_column(
        String,
        nullable=False,
        comment="How the whole kick ended; deferred awaits a later kick to continue.",
    )


class ThreadMessageFTS(Base, TransmuterProxiedMixin):
    """The derived FTS5 index, with its schema managed by Alembic."""

    __tablename__ = "thread_messages_fts"
    # FTS5 returns -1 for generated rowids via RETURNING on batched inserts.
    __table_args__ = ({"implicit_returning": False},)
    # Alembic owns this virtual table, outside ordinary metadata.create_all().
    metadata: ClassVar[MetaData] = MetaData()

    rowid: Mapped[int] = mapped_column(Integer, primary_key=True)
    message_id: Mapped[UUID7] = mapped_column(Uuid)
    message_text: Mapped[str] = mapped_column(String)
    rank: Mapped[float | None] = mapped_column(Float)
