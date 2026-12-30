"""Agent conversations and their model message history."""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched
from operator import attrgetter
from pathlib import Path
from typing import ClassVar, Literal, TypeVar, cast

from arcanus import Cursor, Page, RelationCollection
from arcanus.criteria import Ordering
from arcanus.materia.sqlalchemy import (
    aliased,
    lazyload,
    noload,
    raiseload,
    selectinload,
    undefer,
)
from fastapi import UploadFile
from octomate_protocol.stream import TranscriptOffsets
from pydantic import UUID7, AwareDatetime, NonNegativeInt, TypeAdapter, validate_call
from pydantic_ai import Conversation as PydanticConversation

# Core's store uses these marks to distinguish appended messages from edited history.
from pydantic_ai._conversation_marks import mark_stored, stored_boundary
from pydantic_ai.conversation_store import (
    ConversationConflict,
    ConversationEntry,
    ConversationRecord,
)
from pydantic_ai.conversation_store import (
    ConversationStore as PydanticConversationStore,
)
from pydantic_ai.messages import ModelMessage as PydanticModelMessage
from pydantic_ai.messages import (
    ModelMessagesTypeAdapter,
    NativeToolCallPart,
    NativeToolReturnPart,
    ThinkingPart,
    ToolReturnPart,
)
from pydantic_ai.usage import RequestUsage, RunUsage
from sqlalchemy import (
    CTE,
    JSON,
    BigInteger,
    Select,
    and_,
    case,
    delete,
    func,
    insert,
    literal,
    or_,
    select,
    type_coerce,
    union_all,
)
from sqlalchemy import (
    cast as sql_cast,
)
from sqlalchemy.orm.exc import StaleDataError
from uuid_utils.compat import uuid7

from octomate.config.agents import AgentRouteModelName
from octomate.database import AsyncSession, async_session
from octomate.managers.base import Locks, Manager
from octomate.managers.files import FileManager, FileOffsetConflict
from octomate.schemas.compactions import (
    Compaction,
    CompactionMembership,
    ExternalCompaction,
    NativeMessage,
)
from octomate.schemas.conversation import (
    Conversation,
    ConversationCompaction,
    ConversationKey,
    ConversationRun,
)
from octomate.schemas.files import File, FileVariant, Jsonl
from octomate.schemas.messages import ModelMessage, ModelRequest, ModelResponse
from octomate.schemas.pagination import DEFAULT_MESSAGE_PAGE_SIZE, PagedCriteria
from octomate.schemas.runs import AgentRun, AgentRunBrief, ExternalAgentRun
from octomate.schemas.thread import (
    MessageBinding,
    Thread,
    ThreadCursor,
    ThreadLedger,
    ThreadMessage,
)
from octomate.schemas.user import UserProfile
from octomate.types.compactions import (
    CompactionRewrite,
    CompactionSessionKey,
    CompactionStage,
    CompactionTrigger,
)
from octomate.types.files import FileProviderName
from octomate.types.json import JsonObject, JsonValue
from octomate.types.permissions import AgentPermissionMode

RunT = TypeVar("RunT", bound=AgentRun)

request_usage_adapter: TypeAdapter[RequestUsage] = TypeAdapter(RequestUsage)
# Caps non-envelope previews in AgentRunBrief fetched lazily per hovered run/group.
RUN_BRIEF_MAX = 600
MESSAGE_ID_BATCH_SIZE = 500


def own_runs(
    thread_id: UUID7, conversation_id: UUID7 | None = None
) -> Select[tuple[str]]:
    """The runs in the history of the thread's own conversations — its agents', not
    the subagents' those agents spawned. A fork's history holds the runs it was
    forked with, so those are its own too. A selected conversation scopes the
    read to that conversation, including a subagent."""
    return (
        select(ConversationRun["run_id"])
        .join(Conversation, Conversation["id"] == ConversationRun["conversation_id"])
        .where(
            Conversation["thread_id"] == thread_id,
            Conversation["id"] == conversation_id
            if conversation_id is not None
            else Conversation["subagent_id"] == "",
        )
    )


class ConversationNotFound(ValueError):
    """The requested conversation no longer exists or was never created."""


class IncompleteCompactionContext(ValueError):
    """Native provenance cannot yet establish the effective context."""


@dataclass(frozen=True)
class SurvivingAfterSlice:
    compaction_id: UUID7
    min_position: int
    order_offset: int


@dataclass(frozen=True)
class EffectiveContextPlan:
    after_slices: tuple[SurvivingAfterSlice, ...]
    archive_skip: int
    archive_len: int | None

    @property
    def uncompacted(self) -> bool:
        return self.archive_len is None

    @property
    def has_surviving_archive(self) -> bool:
        return self.archive_len is not None and self.archive_skip < self.archive_len

    @property
    def empty(self) -> bool:
        return (
            self.archive_len is not None
            and not self.after_slices
            and self.archive_skip == self.archive_len
        )


def effective_ids_cte(conversation_id: UUID7, plan: EffectiveContextPlan) -> CTE:
    """Build a small CTE yielding surviving `(model_message_id, ord)` rows."""
    parts: list[Select[tuple[UUID7, int]]] = []
    if plan.after_slices:
        slice_filters = [
            and_(
                CompactionMembership["compaction_id"] == item.compaction_id,
                CompactionMembership["position"] >= item.min_position,
            )
            for item in plan.after_slices
        ]
        if len(plan.after_slices) == 1:
            order_offset = literal(plan.after_slices[0].order_offset)
            after_where = [CompactionMembership["stage"] == "after", slice_filters[0]]
        else:
            order_offset = case(
                *(
                    (
                        CompactionMembership["compaction_id"] == item.compaction_id,
                        literal(item.order_offset),
                    )
                    for item in plan.after_slices
                )
            )
            after_where = [
                CompactionMembership["stage"] == "after",
                CompactionMembership["compaction_id"].in_(
                    [item.compaction_id for item in plan.after_slices]
                ),
                or_(*slice_filters),
            ]
        parts.append(
            select(
                CompactionMembership["model_message_id"].label("model_message_id"),
                sql_cast(
                    order_offset + CompactionMembership["position"], BigInteger
                ).label("ord"),
            )
            .select_from(CompactionMembership)
            .where(*after_where)
        )
    if plan.has_surviving_archive:
        archive_rows = (
            select(
                ModelMessage["id"].label("model_message_id"),
                (
                    func.row_number().over(
                        order_by=(
                            AgentRun["started_at"],
                            AgentRun["id"],
                            ModelMessage["id"],
                        )
                    )
                    - 1
                ).label("ord"),
            )
            .select_from(ConversationRun)
            .join(AgentRun, AgentRun["id"] == ConversationRun["run_id"])
            .join(ModelMessage, ModelMessage["run_id"] == AgentRun["id"])
            .where(ConversationRun["conversation_id"] == conversation_id)
            .subquery("archive_rows")
        )
        parts.append(
            select(
                archive_rows.c.model_message_id.label("model_message_id"),
                archive_rows.c.ord.label("ord"),
            ).where(archive_rows.c.ord >= plan.archive_skip)
        )
    statement = parts[0] if len(parts) == 1 else union_all(*parts)
    return statement.cte("effective_ids")


@dataclass(eq=False, kw_only=True)
class ConversationManager(Manager, Locks[ConversationKey | CompactionSessionKey]):
    """Resolves and persists agent `Conversation` entities, and owns their model
    message history.

    A `Conversation` is one agent's model context within a `Thread` — not a human
    chat log; the user-facing chat ledger is `ThreadManager`'s `ThreadMessage`
    rows. A thread owns one conversation per agent, so the identity is
    `(thread_id, agent_tentacle_id, subagent_id)`: every sender in a group thread
    keys to the same owning agent's conversation, regardless of who woke it.
    """

    files: FileManager

    @validate_call
    async def get(
        self,
        conversation_id: UUID7,
        *,
        with_runs: bool = True,
        with_messages: bool = False,
    ) -> Conversation:
        """Read an existing conversation by id; raise on an unknown id.

        `with_runs` loads runs and their messages. Independently, `with_messages`
        loads effective context, cumulative usage, and deferred tool requests for
        an agent run, with upstream's persistence cursor. Disable both for a
        metadata-only read. Thread ownership is established by ensure().
        """
        options = [lazyload(Conversation["runs"])]
        if with_messages:
            options.extend(
                [
                    undefer(Conversation["usage"]),
                    undefer(Conversation["deferred_tool_requests"]),
                ]
            )
        async with async_session() as session:
            conversation = await session.get(
                Conversation,
                conversation_id,
                options=options,
            )
            if conversation is None:
                raise ConversationNotFound(f"unknown conversation {conversation_id}")
            if with_runs:
                await conversation.runs
        if with_messages:
            conversation.messages = list(await self.effective_messages(conversation))
            mark_stored(conversation, conversation.messages)
        return conversation

    @validate_call
    async def history(
        self, conversation_id: UUID7, *, limit: NonNegativeInt | None = None
    ) -> list[ModelRequest | ModelResponse]:
        """Read original run messages in order, including history replaced by compaction.

        A limit selects the most recent messages. Shared fork runs are included;
        compaction-owned replacements belong to get(..., with_messages=True).
        """
        statement = (
            select(ModelMessage)
            .select_from(Conversation)
            .join(Conversation["runs"])
            .join(AgentRun["messages"])
            .where(Conversation["id"] == conversation_id)
        )
        order = (AgentRun["started_at"], AgentRun["id"], ModelMessage["id"])
        if limit is not None:
            statement = statement.order_by(*(column.desc() for column in order)).limit(
                limit
            )
        else:
            statement = statement.order_by(*order)
        async with async_session() as session:
            # The polymorphic query anchor materializes its concrete message schemas.
            messages = list(
                cast(
                    Sequence[ModelRequest | ModelResponse],
                    (await session.scalars(statement)).all(),
                )
            )
        if limit is not None:
            messages.reverse()
        return messages

    @validate_call
    async def has_history(self, conversation_id: UUID7) -> bool:
        """Whether the conversation has any archived run messages."""
        async with async_session() as session:
            return bool(
                await session.scalar(
                    select(
                        select(ModelMessage["id"])
                        .select_from(Conversation)
                        .join(Conversation["runs"])
                        .join(AgentRun["messages"])
                        .where(Conversation["id"] == conversation_id)
                        .exists()
                    )
                )
            )

    async def plan_effective_context(
        self,
        session: AsyncSession,
        conversation_id: UUID7,
        *,
        pending: tuple[UUID7, ...] = (),
    ) -> EffectiveContextPlan:
        """Validate compaction links and compute surviving slices from stage counts.

        Only the `K` linked compaction summaries are loaded into Python; exact
        prefix equality is enforced when compactions are recorded.
        """
        link_filters = [ConversationCompaction["conversation_id"] == conversation_id]
        unlinked_filters = [Compaction["conversation_id"] == conversation_id]
        if pending:
            link_filters.append(ConversationCompaction["compaction_id"].not_in(pending))
            unlinked_filters.append(Compaction["id"].not_in(pending))
        linked_ids = select(ConversationCompaction["compaction_id"]).where(
            *link_filters
        )
        unlinked_filters.append(Compaction["id"].not_in(linked_ids))

        archive_count = (
            select(func.count())
            .select_from(ConversationRun)
            .join(ModelMessage, ModelMessage["run_id"] == ConversationRun["run_id"])
            .where(ConversationRun["conversation_id"] == conversation_id)
            .scalar_subquery()
        )
        conv_exists, unlinked, archive_len = (
            await session.execute(
                select(
                    select(Conversation["id"])
                    .where(Conversation["id"] == conversation_id)
                    .exists(),
                    select(Compaction["id"]).where(*unlinked_filters).exists(),
                    case(
                        (linked_ids.exists(), archive_count),
                        else_=sql_cast(literal(None), BigInteger),
                    ),
                )
            )
        ).one()
        if not conv_exists:
            raise ConversationNotFound(f"unknown conversation {conversation_id}")
        if unlinked:
            raise IncompleteCompactionContext(
                "effective context requires every compaction to be linked"
            )
        if archive_len is None:
            return EffectiveContextPlan(
                after_slices=(), archive_skip=0, archive_len=None
            )

        links = (
            await session.execute(
                select(
                    ConversationCompaction["compaction_id"],
                    ConversationCompaction["position"],
                    Compaction["membership_complete"],
                    func.count(case((CompactionMembership["stage"] == "before", 1))),
                    func.count(case((CompactionMembership["stage"] == "after", 1))),
                    func.max(
                        case(
                            (
                                CompactionMembership["stage"] == "before",
                                CompactionMembership["position"],
                            )
                        )
                    ),
                    func.max(
                        case(
                            (
                                CompactionMembership["stage"] == "after",
                                CompactionMembership["position"],
                            )
                        )
                    ),
                )
                .select_from(ConversationCompaction)
                .join(
                    Compaction,
                    Compaction["id"] == ConversationCompaction["compaction_id"],
                )
                .outerjoin(
                    CompactionMembership,
                    CompactionMembership["compaction_id"]
                    == ConversationCompaction["compaction_id"],
                )
                .where(*link_filters)
                .group_by(
                    ConversationCompaction["compaction_id"],
                    ConversationCompaction["position"],
                    Compaction["membership_complete"],
                )
                .order_by(ConversationCompaction["position"])
            )
        ).all()

        shift = 0
        steps: list[tuple[UUID7, int, int, int]] = []
        for index, (
            compaction_id,
            position,
            complete,
            before_len,
            after_len,
            before_max_pos,
            after_max_pos,
        ) in enumerate(links):
            if position != index or not complete:
                raise IncompleteCompactionContext(
                    "effective context requires complete, ordered compactions"
                )
            if (
                before_len == 0
                or before_max_pos != before_len - 1
                or (after_len > 0 and after_max_pos != after_len - 1)
            ):
                raise IncompleteCompactionContext(
                    "compaction input does not match the effective context"
                )
            watermark = shift + before_len
            shift = watermark - after_len
            steps.append((compaction_id, after_len, shift, watermark))

        later_max: int | None = None
        surviving: list[SurvivingAfterSlice] = []
        for compaction_id, after_len, shift_after, watermark in reversed(steps):
            min_position = 0 if later_max is None else max(0, later_max - shift_after)
            if min_position < after_len:
                surviving.append(
                    SurvivingAfterSlice(compaction_id, min_position, shift_after)
                )
            later_max = watermark if later_max is None else max(later_max, watermark)

        archive_skip = later_max or 0
        if archive_skip > archive_len:
            raise IncompleteCompactionContext(
                "compaction input does not match the effective context"
            )
        return EffectiveContextPlan(
            after_slices=tuple(surviving),
            archive_skip=archive_skip,
            archive_len=archive_len,
        )

    async def effective_messages(
        self, conversation: Conversation, *, pending: tuple[UUID7, ...] = ()
    ) -> list[ModelRequest | ModelResponse]:
        """Load only the bodies remaining after replaying complete compactions."""
        async with async_session() as session:
            plan = await self.plan_effective_context(
                session, conversation.id, pending=pending
            )
            if plan.empty:
                return []
            if plan.uncompacted:
                statement = (
                    select(ModelMessage)
                    .select_from(ConversationRun)
                    .join(AgentRun, AgentRun["id"] == ConversationRun["run_id"])
                    .join(ModelMessage, ModelMessage["run_id"] == AgentRun["id"])
                    .where(ConversationRun["conversation_id"] == conversation.id)
                    .order_by(
                        AgentRun["started_at"], AgentRun["id"], ModelMessage["id"]
                    )
                )
            else:
                effective_ids = effective_ids_cte(conversation.id, plan)
                statement = (
                    select(ModelMessage)
                    .select_from(effective_ids)
                    .join(
                        ModelMessage,
                        ModelMessage["id"] == effective_ids.c.model_message_id,
                    )
                    .where(
                        ModelMessage["id"].in_(select(effective_ids.c.model_message_id))
                    )
                    .order_by(effective_ids.c.ord)
                )
            # Arcanus resolves the abstract query anchor through its concrete mappings.
            return list(
                cast(
                    Sequence[ModelRequest | ModelResponse],
                    (await session.scalars(statement)).all(),
                )
            )

    async def effective_message_ids(
        self, conversation: Conversation, *, pending: tuple[UUID7, ...] = ()
    ) -> list[UUID7]:
        """Resolve surviving message ids in effective order in the database.

        Unknown membership or order cannot be replayed safely and is refused
        rather than reviving the archive. Native adapters may exclude their
        pending boundaries while proving the next rewrite; agent context reads
        never exclude a boundary.
        """
        async with async_session() as session:
            plan = await self.plan_effective_context(
                session, conversation.id, pending=pending
            )
            if plan.empty:
                return []
            if plan.uncompacted:
                statement = (
                    select(ModelMessage["id"])
                    .select_from(ConversationRun)
                    .join(AgentRun, AgentRun["id"] == ConversationRun["run_id"])
                    .join(ModelMessage, ModelMessage["run_id"] == AgentRun["id"])
                    .where(ConversationRun["conversation_id"] == conversation.id)
                    .order_by(
                        AgentRun["started_at"], AgentRun["id"], ModelMessage["id"]
                    )
                )
            else:
                effective_ids = effective_ids_cte(conversation.id, plan)
                statement = select(effective_ids.c.model_message_id).order_by(
                    effective_ids.c.ord
                )
            return list((await session.scalars(statement)).all())

    async def record_context_compaction(
        self,
        conversation: Conversation,
        *,
        before: list[ModelRequest | ModelResponse],
        after: list[ModelRequest | ModelResponse],
        trigger: CompactionTrigger,
        happened_at: AwareDatetime | None = None,
        usage: RunUsage | None = None,
    ) -> str | None:
        """Persist an exact history rewrite after its original run messages exist.

        Retained inputs keep their ids and ownership. New replacement messages
        belong to the compaction, whose two ordered stages include every input
        and output message. A later suffix already archived by the run is allowed.
        Return the saved revision, or None for unchanged membership. The supplied
        conversation keeps its runtime context and persistence cursor.
        When supplied, cumulative usage is saved with the rewrite in the same transaction.
        """
        before_ids = [message.id for message in before]
        after_ids = [message.id for message in after]
        if before_ids == after_ids:
            return None
        inputs = set(before_ids)
        if (
            not before_ids
            or len(inputs) != len(before_ids)
            or len(set(after_ids)) != len(after_ids)
        ):
            raise ValueError(
                "compaction requires nonempty input and unique stage members"
            )
        async with self.lock(conversation.key), async_session() as session:
            current = await session.one(
                Conversation,
                expressions=[Conversation["id"] == conversation.id],
                options=[lazyload(Conversation["runs"])],
            )
            if current.revision != conversation.revision:
                raise ConversationConflict(str(conversation.id))
            effective = await self.effective_message_ids(conversation)
            if effective[: len(before)] != before_ids:
                raise ValueError(
                    "compaction input does not match the effective context"
                )
            replacements = [message for message in after if message.id not in inputs]
            if any(
                message.run_id is not None or message.compaction_id is not None
                for message in replacements
            ):
                raise ValueError("replacement messages must not already have an owner")
            for message in replacements:
                message.conversation_id = str(conversation.id)
            compaction = Compaction(
                conversation_id=conversation.id,
                trigger=trigger,
                happened_at=happened_at,
                membership_complete=True,
                messages=RelationCollection(replacements),
            )
            current.revision = str(uuid7())
            if usage is not None:
                current.usage = usage
            await session.flush()
            position = await session.count(
                ConversationCompaction,
                expressions=[
                    ConversationCompaction["conversation_id"] == conversation.id
                ],
            )
            session.add(compaction)
            await session.flush()
            stages: tuple[tuple[CompactionStage, list[UUID7]], ...] = (
                ("before", before_ids),
                ("after", after_ids),
            )
            session.add_all(
                CompactionMembership(
                    compaction_id=compaction.id,
                    stage=stage,
                    position=index,
                    model_message_id=message_id,
                )
                for stage, message_ids in stages
                for index, message_id in enumerate(message_ids)
            )
            session.add(
                ConversationCompaction(
                    conversation_id=conversation.id,
                    compaction_id=compaction.id,
                    position=position,
                )
            )
            await session.commit()
            return current.revision

    async def native_compactions(
        self, conversation: Conversation, native_session_id: str
    ) -> list[Compaction]:
        """Read canonical native records across driven and transcript owners."""
        async with async_session() as session:
            rows = await session.list(
                Compaction,
                limit=None,
                expressions=[
                    Compaction["conversation_id"].in_(
                        select(Conversation["id"]).where(
                            Conversation["agent_tentacle_id"]
                            == conversation.agent_tentacle_id,
                            Conversation["subagent_id"] == conversation.subagent_id,
                        )
                    ),
                    Compaction["native_session_id"] == native_session_id,
                ],
                options=[selectinload(Compaction["messages"])],
            )
            return list(rows)

    async def session_run_ids(
        self, conversation: Conversation, native_session_id: str
    ) -> set[str]:
        """Read native-session ownership without hydrating the archived messages."""
        async with async_session() as session:
            return set(
                await session.scalars(
                    select(AgentRun["id"])
                    .select_from(Conversation)
                    .join(Conversation["runs"])
                    .where(
                        Conversation["id"] == conversation.id,
                        AgentRun["native_session_id"] == native_session_id,
                    )
                )
            )

    async def record_native_memberships(
        self,
        conversation: Conversation,
        native_session_id: str,
    ) -> None:
        """Complete proven replacements; missing or split source identities stay unknown."""
        records = await self.native_compactions(conversation, native_session_id)
        pending = sorted(row for row in records if not row.membership_complete)
        if not pending or any(
            row.conversation_id != pending[0].conversation_id for row in pending
        ):
            return
        first = pending[0]
        if not first.messages or first.native_compaction_id is None:
            return
        first_boundary = NativeMessage.model_validate(
            first.messages[0].metadata or {}
        ).compaction_context
        if first_boundary is None or len(set(first_boundary.replacement_ids)) != len(
            first_boundary.replacement_ids
        ):
            return
        owner = await self.get(first.conversation_id, with_runs=False)
        pending_ids = tuple(row.id for row in pending)
        response = aliased(ModelResponse, name="effective_response")
        async with async_session() as session:
            try:
                plan = await self.plan_effective_context(
                    session, owner.id, pending=pending_ids
                )
            except IncompleteCompactionContext:
                return
            if plan.empty:
                context_rows: Sequence[tuple[UUID7, JsonObject | None, str | None]] = ()
            elif plan.uncompacted:
                context_rows = (
                    await session.execute(
                        select(
                            ModelMessage["id"],
                            ModelMessage["metadata"],
                            response["provider_response_id"],
                        )
                        .select_from(ConversationRun)
                        .join(AgentRun, AgentRun["id"] == ConversationRun["run_id"])
                        .join(ModelMessage, ModelMessage["run_id"] == AgentRun["id"])
                        .outerjoin(response, response["id"] == ModelMessage["id"])
                        .where(ConversationRun["conversation_id"] == owner.id)
                        .order_by(
                            AgentRun["started_at"], AgentRun["id"], ModelMessage["id"]
                        )
                    )
                ).all()
            else:
                effective_ids = effective_ids_cte(owner.id, plan)
                context_rows = (
                    await session.execute(
                        select(
                            effective_ids.c.model_message_id,
                            ModelMessage["metadata"],
                            response["provider_response_id"],
                        )
                        .select_from(effective_ids)
                        .outerjoin(
                            ModelMessage,
                            ModelMessage["id"] == effective_ids.c.model_message_id,
                        )
                        .outerjoin(
                            response,
                            response["id"] == effective_ids.c.model_message_id,
                        )
                        .order_by(effective_ids.c.ord)
                    )
                ).all()

        context_ids: list[UUID7] = []
        meta_by_id: dict[UUID7, JsonObject | None] = {}
        response_id_by_id: dict[UUID7, str | None] = {}
        for message_id, metadata, provider_response_id in context_rows:
            context_ids.append(message_id)
            meta_by_id[message_id] = metadata
            if provider_response_id is not None:
                response_id_by_id[message_id] = provider_response_id

        base_refs: dict[UUID7, list[str]] = {}
        missing_refs: list[UUID7] = []
        for message_id in context_ids:
            refs = NativeMessage.model_validate(
                meta_by_id.get(message_id) or {}
            ).native_item_ids
            if refs:
                base_refs[message_id] = refs
            else:
                missing_refs.append(message_id)

        hydrated: dict[UUID7, ModelRequest | ModelResponse] = {}
        if missing_refs:
            async with async_session() as session:
                for batch in batched(missing_refs, MESSAGE_ID_BATCH_SIZE, strict=False):
                    rows = cast(
                        Sequence[ModelRequest | ModelResponse],
                        await session.list(
                            ModelMessage,
                            limit=None,
                            expressions=[ModelMessage["id"].in_(batch)],
                        ),
                    )
                    for message in rows:
                        hydrated[message.id] = message
            for message_id in missing_refs:
                message = hydrated.get(message_id)
                refs = []
                if message is not None:
                    refs = [
                        ("call:" if isinstance(part, NativeToolCallPart) else "return:")
                        + part.tool_call_id
                        for part in message.parts
                        if isinstance(part, NativeToolCallPart | NativeToolReturnPart)
                    ]
                if not refs and (provider_id := response_id_by_id.get(message_id)):
                    refs = [provider_id]
                base_refs[message_id] = refs

        for row in pending:
            for message in row.messages:
                hydrated[message.id] = message
                refs = NativeMessage.model_validate(
                    message.metadata or {}
                ).native_item_ids
                if not refs:
                    refs = [
                        ("call:" if isinstance(part, NativeToolCallPart) else "return:")
                        + part.tool_call_id
                        for part in message.parts
                        if isinstance(part, NativeToolCallPart | NativeToolReturnPart)
                    ]
                if (
                    not refs
                    and isinstance(message, ModelResponse)
                    and message.provider_response_id
                ):
                    refs = [message.provider_response_id]
                base_refs[message.id] = refs

        rewrites: list[CompactionRewrite] = []
        context = list(context_ids)
        for row in pending:
            if not row.messages or row.native_compaction_id is None:
                break
            boundary = NativeMessage.model_validate(
                row.messages[0].metadata or {}
            ).compaction_context
            if boundary is None:
                break
            if len(set(boundary.replacement_ids)) != len(boundary.replacement_ids):
                break
            identities: dict[str, list[UUID7]] = {}
            sources: dict[UUID7, list[str]] = {}
            cutoff: int | None = None
            row_ids = [message.id for message in row.messages]
            for index, message_id in enumerate([*context, *row_ids]):
                refs = base_refs[message_id]
                if boundary.item_aliases:
                    refs = [boundary.item_aliases.get(ref, ref) for ref in refs]
                sources[message_id] = refs
                for ref in refs:
                    identities.setdefault(ref, []).append(message_id)
                if boundary.last_item_id in refs and index < len(context):
                    cutoff = index + 1
            if cutoff is None or any(
                ref not in identities for ref in boundary.replacement_ids
            ):
                break
            duplicate_ids = {
                message_id
                for message_ids in identities.values()
                if len(message_ids) > 1
                for message_id in message_ids
            }
            if duplicate_ids:
                to_load = [
                    message_id
                    for message_id in duplicate_ids
                    if message_id not in hydrated
                ]
                if to_load:
                    async with async_session() as session:
                        for batch in batched(
                            to_load, MESSAGE_ID_BATCH_SIZE, strict=False
                        ):
                            rows = cast(
                                Sequence[ModelRequest | ModelResponse],
                                await session.list(
                                    ModelMessage,
                                    limit=None,
                                    expressions=[ModelMessage["id"].in_(batch)],
                                ),
                            )
                            for message in rows:
                                hydrated[message.id] = message
                if any(
                    len(message_ids) > 1
                    and not all(
                        isinstance(part, ThinkingPart)
                        for message_id in message_ids
                        for part in hydrated[message_id].parts
                    )
                    for message_ids in identities.values()
                ):
                    break
            before = context[:cutoff]
            allowed = {*before, *row_ids}
            selected = set(boundary.replacement_ids)
            after = list(
                dict.fromkeys(
                    message_id
                    for ref in boundary.replacement_ids
                    for message_id in identities[ref]
                )
            )
            if any(
                message_id not in allowed or not set(sources[message_id]) <= selected
                for message_id in after
            ):
                break
            rewrites.append(CompactionRewrite(row.id, before, after))
            context[:cutoff] = after
        await self.record_compaction_memberships(owner, rewrites)

    async def record_compaction_memberships(
        self, conversation: Conversation, rewrites: list[CompactionRewrite]
    ) -> None:
        """Complete an ordered native prefix using existing archive identities.

        Previously completed snapshots are immutable. All reads and writes are
        batched, and inherited links acquire the proven order without copying
        either messages or compactions.
        """
        if not rewrites:
            return
        ids = [rewrite.compaction_id for rewrite in rewrites]
        if len(set(ids)) != len(ids):
            raise ValueError("compaction identities must be unique")
        async with self.lock(conversation.key), async_session() as session:
            inherited = select(ConversationCompaction["compaction_id"]).where(
                ConversationCompaction["conversation_id"] == conversation.id
            )
            compactions = {
                row.id: row
                for row in await session.list(
                    Compaction,
                    limit=None,
                    expressions=[
                        or_(Compaction["id"].in_(ids), Compaction["id"].in_(inherited)),
                    ],
                )
            }
            if any(
                id_ not in compactions
                or compactions[id_].conversation_id != conversation.id
                for id_ in ids
            ):
                raise ValueError("membership must belong to the owning conversation")
            links = await session.list(
                ConversationCompaction,
                limit=None,
                expressions=[ConversationCompaction["compaction_id"].in_(compactions)],
            )
            members = await session.execute(
                select(
                    CompactionMembership["compaction_id"],
                    CompactionMembership["stage"],
                    CompactionMembership["model_message_id"],
                )
                .where(CompactionMembership["compaction_id"].in_(compactions))
                .order_by(CompactionMembership["position"])
            )
            stored: dict[UUID7, dict[CompactionStage, list[UUID7]]] = {
                id_: {"before": [], "after": []} for id_ in compactions
            }
            for compaction_id, stage, message_id in members:
                stored[compaction_id][stage].append(message_id)
            effective = deque(
                await session.scalars(
                    select(ModelMessage["id"])
                    .select_from(Conversation)
                    .join(Conversation["runs"])
                    .join(AgentRun["messages"])
                    .where(Conversation["id"] == conversation.id)
                    .order_by(
                        AgentRun["started_at"], AgentRun["id"], ModelMessage["id"]
                    )
                )
            )
            replacements: dict[UUID7, set[UUID7]] = {id_: set() for id_ in ids}
            for message_id, owner in await session.execute(
                select(ModelMessage["id"], ModelMessage["compaction_id"]).where(
                    ModelMessage["compaction_id"].in_(ids)
                )
            ):
                replacements[owner].add(message_id)
            prefix = sorted(
                link
                for link in links
                if link.conversation_id == conversation.id
                and link.compaction_id not in ids
            )
            for position, link in enumerate(prefix):
                if (
                    link.position != position
                    or not compactions[link.compaction_id].membership_complete
                ):
                    raise ValueError(
                        "prior compactions require complete, ordered membership"
                    )
                prior = stored[link.compaction_id]
                if (
                    not prior["before"]
                    or len(prior["before"]) > len(effective)
                    or any(
                        effective.popleft() != message_id
                        for message_id in prior["before"]
                    )
                ):
                    raise ValueError(
                        "compaction input does not match the effective context"
                    )
                effective.extendleft(reversed(prior["after"]))
            positions = {
                id_: len(prefix) + position for position, id_ in enumerate(ids)
            }
            for rewrite in rewrites:
                before, after = rewrite.before, rewrite.after
                if (
                    not before
                    or len(before) > len(effective)
                    or any(effective.popleft() != message_id for message_id in before)
                ):
                    raise ValueError(
                        "compaction input does not match the effective context"
                    )
                inputs, outputs = set(before), set(after)
                if len(inputs) != len(before) or len(outputs) != len(after):
                    raise ValueError("compaction stage members must be unique")
                if outputs - inputs - replacements[rewrite.compaction_id]:
                    raise ValueError(
                        "replacement messages must belong to this compaction"
                    )
                effective.extendleft(reversed(after))
                row = compactions[rewrite.compaction_id]
                if row.membership_complete:
                    if stored[row.id] != {"before": before, "after": after}:
                        raise ValueError("completed compaction membership is immutable")
                    continue
                stages: tuple[tuple[CompactionStage, list[UUID7]], ...] = (
                    ("before", before),
                    ("after", after),
                )
                session.add_all(
                    CompactionMembership(
                        compaction_id=row.id,
                        stage=stage,
                        position=index,
                        model_message_id=message_id,
                    )
                    for stage, message_ids in stages
                    for index, message_id in enumerate(message_ids)
                )
                row.membership_complete = True
            owned: set[UUID7] = set()
            for link in links:
                if link.compaction_id not in positions:
                    continue
                position = positions[link.compaction_id]
                if link.position is not None and link.position != position:
                    raise ValueError("completed compaction order is immutable")
                link.position = position
                if link.conversation_id == conversation.id:
                    owned.add(link.compaction_id)
            session.add_all(
                ConversationCompaction(
                    conversation_id=conversation.id,
                    compaction_id=id_,
                    position=position,
                )
                for id_, position in positions.items()
                if id_ not in owned
            )
            await session.commit()

    async def record_driven_compaction(
        self,
        conversation: Conversation,
        *,
        native_session_id: str,
        native_compaction_id: str,
        trigger: CompactionTrigger,
        happened_at: AwareDatetime | None,
        messages: list[ModelRequest | ModelResponse] | None = None,
    ) -> Compaction | None:
        """Persist a completed native item once, without inventing unavailable content."""
        async with (
            self.lock(
                CompactionSessionKey(
                    conversation.agent_tentacle_id,
                    native_session_id,
                )
            ),
            self.lock(conversation.key),
            async_session() as session,
        ):
            expressions = [
                Compaction["conversation_id"].in_(
                    select(Conversation["id"]).where(
                        Conversation["agent_tentacle_id"]
                        == conversation.agent_tentacle_id
                    )
                ),
                Compaction["native_session_id"] == native_session_id,
                Compaction["native_compaction_id"] == native_compaction_id,
            ]
            existing = await session.one_or_none(
                Compaction,
                expressions=expressions,
                options=[selectinload(Compaction["messages"])] if messages else [],
            )
            if existing is not None:
                if messages:
                    existing.enrich_messages(messages)
                if existing.trigger == "unknown":
                    existing.trigger = trigger
                if existing.happened_at is None:
                    existing.happened_at = happened_at
                await session.commit()
                return None
            compaction = Compaction(
                conversation_id=conversation.id,
                native_session_id=native_session_id,
                native_compaction_id=native_compaction_id,
                trigger=trigger,
                happened_at=happened_at,
                messages=RelationCollection(messages or []),
            )
            session.add(compaction)
            await session.commit()
            return compaction

    async def record_external_compaction(
        self,
        conversation: Conversation,
        *,
        native_session_id: str,
        source: str,
        start_offset: int | None,
        end_offset: int | None,
        happened_at: AwareDatetime,
        messages: list[ModelRequest | ModelResponse],
        native_compaction_id: str | None = None,
        trigger: CompactionTrigger = "unknown",
    ) -> ExternalCompaction | None:
        """Record one completed transcript observation, including driven sessions.

        Replaying the same byte range is a no-op. An active runtime binding owns
        the observation when present; otherwise the native conversation does.
        """
        async with (
            self.lock(
                CompactionSessionKey(conversation.agent_tentacle_id, native_session_id)
            ),
            self.lock(conversation.key),
            async_session() as session,
        ):
            coordinates = and_(
                ExternalCompaction["source"] == source,
                ExternalCompaction["start_offset"] == start_offset,
                ExternalCompaction["end_offset"] == end_offset,
            )
            identity = coordinates
            if native_compaction_id is not None:
                identity = Compaction["native_compaction_id"] == native_compaction_id
                if start_offset is not None and end_offset is not None:
                    identity = or_(identity, coordinates)
            expressions = [
                Compaction["conversation_id"].in_(
                    select(Conversation["id"]).where(
                        Conversation["agent_tentacle_id"]
                        == conversation.agent_tentacle_id
                    )
                ),
                Compaction["native_session_id"] == native_session_id,
                identity,
            ]
            if native_compaction_id is None and await session.scalar(
                select(select(Compaction["id"]).where(*expressions).exists())
            ):
                return None
            matches = (
                await session.list(
                    Compaction,
                    expressions=expressions,
                    order_bys=[Compaction["recorded_at"], Compaction["id"]],
                    options=[selectinload(Compaction["messages"])],
                )
                if native_compaction_id is not None
                else []
            )
            if not matches:
                owner = None
                if not conversation.subagent_id:
                    owner = await session.one_or_none(
                        Conversation,
                        expressions=[
                            Conversation["external_id"] == native_session_id,
                            Conversation["agent_tentacle_id"]
                            == conversation.agent_tentacle_id,
                            Conversation["id"] != conversation.id,
                            Conversation["subagent_id"] == "",
                        ],
                        options=[
                            noload(Conversation["runs"]),
                        ],
                    )
                compaction = ExternalCompaction(
                    conversation_id=owner.id if owner is not None else conversation.id,
                    native_session_id=native_session_id,
                    native_compaction_id=native_compaction_id,
                    trigger=trigger,
                    source=source,
                    start_offset=start_offset,
                    end_offset=end_offset,
                    happened_at=happened_at,
                    messages=RelationCollection(messages),
                )
                session.add(compaction)
                await session.commit()
                return compaction
            matches = sorted(
                matches, key=attrgetter("membership_complete"), reverse=True
            )
            existing = matches[0]
            links = (
                await session.list(
                    ConversationCompaction,
                    limit=None,
                    expressions=[
                        ConversationCompaction["compaction_id"].in_(
                            [match.id for match in matches]
                        )
                    ],
                )
                if len(matches) > 1
                else []
            )
            inherited = {
                link.conversation_id: link
                for link in links
                if link.compaction_id == existing.id
            }
            for link in links:
                if link.compaction_id == existing.id:
                    continue
                if link.conversation_id in inherited:
                    await session.delete(link)
                    continue
                link.compaction_id = existing.id
                inherited[link.conversation_id] = link
            if links:
                await session.flush()
            for duplicate in matches[1:]:
                if not existing.messages:
                    content = list(duplicate.messages)
                    duplicate.messages.clear()
                    existing.messages.extend(content)
                if existing.trigger == "unknown":
                    existing.trigger = duplicate.trigger
                if existing.happened_at is None:
                    existing.happened_at = duplicate.happened_at
                await session.delete(duplicate)
            if existing.native_compaction_id not in {None, native_compaction_id}:
                raise ValueError(
                    "Compaction coordinates identify a different native item"
                )
            existing.native_compaction_id = native_compaction_id
            add_messages = bool(messages) and not existing.messages
            if messages:
                existing.enrich_messages(messages)
            if existing.happened_at is None:
                existing.happened_at = happened_at
            if existing.trigger == "unknown":
                existing.trigger = trigger
            if (
                add_messages
                and isinstance(existing, ExternalCompaction)
                and existing.source == source
            ):
                existing.end_offset = end_offset
            await session.commit()
            return None

    async def latest_model(self, conversation_id: UUID7) -> str | None:
        """Read the last reported model without loading the conversation's history."""
        async with async_session() as session:
            model_name: str | None = await session.scalar(
                select(AgentRun["model_name"])
                .where(
                    AgentRun["id"].in_(
                        select(ConversationRun["run_id"]).where(
                            ConversationRun["conversation_id"] == conversation_id
                        )
                    ),
                    AgentRun["model_name"].is_not(None),
                )
                .order_by(AgentRun["started_at"].desc(), AgentRun["id"].desc())
                .limit(1)
            )
            return model_name

    async def latest_request_metadata(
        self, conversation_id: UUID7, key: str
    ) -> JsonValue:
        """Newest non-null value for a request metadata key, including inherited runs."""
        field = type_coerce(ModelRequest["metadata"], JSON)[key]
        async with async_session() as session:
            value: JsonValue = await session.scalar(
                select(field)
                .select_from(Conversation)
                .join(Conversation["runs"])
                .join(AgentRun["messages"])
                .where(
                    Conversation["id"] == conversation_id,
                    field.as_string().is_not(None),
                )
                .order_by(
                    AgentRun["started_at"].desc(),
                    AgentRun["id"].desc(),
                    ModelRequest["id"].desc(),
                )
                .limit(1)
            )
            return value

    async def latest_context_window(self, conversation_id: UUID7) -> int | None:
        """The latest run's capacity, including None when its route reported none."""
        async with async_session() as session:
            context_window: int | None = await session.scalar(
                select(AgentRun["context_window"])
                .where(
                    AgentRun["id"].in_(
                        select(ConversationRun["run_id"]).where(
                            ConversationRun["conversation_id"] == conversation_id
                        )
                    )
                )
                .order_by(AgentRun["started_at"].desc(), AgentRun["id"].desc())
                .limit(1)
            )
            return context_window

    async def latest_cwd(self, conversation_id: UUID7) -> Path | None:
        """The last run's directory, for harnesses whose session cannot relocate."""
        async with async_session() as session:
            cwd: Path | None = await session.scalar(
                select(AgentRun["cwd"])
                .where(
                    AgentRun["id"].in_(
                        select(ConversationRun["run_id"]).where(
                            ConversationRun["conversation_id"] == conversation_id
                        )
                    )
                )
                .order_by(AgentRun["started_at"].desc(), AgentRun["id"].desc())
                .limit(1)
            )
            return cwd

    async def ensure(
        self,
        thread_id: UUID7,
        *,
        agent_tentacle_id: str,
        subagent_id: str = "",
        model: AgentRouteModelName | None = None,
        name: str | None = None,
        parent_conversation_id: UUID7 | None = None,
        with_runs: bool = True,
        with_run_messages: bool = True,
        native: bool = False,
    ) -> Conversation:
        """Resolve the conversation owned by `agent_tentacle_id` in `thread_id`,
        creating it if it does not yet exist. The owning agent is part of the
        identity — two agents in the same thread keep separate conversations — so callers must always
        supply it. `subagent_id` narrows to one subagent's own context; empty is
        the agent's long-lived conversation in the thread. A subagent context
        names the conversation that spawned it, and only a subagent context may.
        Disable `with_runs` for identity or permissions alone. Tailers disable
        `with_run_messages` to read run IDs and offsets without decoding history.
        Effective context is loaded through get(..., with_messages=True).

        Native ingest sets `native=True` to resolve its uploaded thread's context.
        A native context belongs to one configured agent; another owner is refused.
        The thread's persisted native kind remains unchanged.
        """
        if bool(subagent_id) != (parent_conversation_id is not None):
            raise ValueError(
                "a subagent conversation requires both subagent_id and "
                "parent_conversation_id; a bare conversation takes neither"
            )
        # Serialize first sightings so the loser reads the committed row.
        async with async_session() as session:
            expressions = [
                Conversation["thread_id"] == thread_id,
                Conversation["subagent_id"] == subagent_id,
            ]
            if not native:
                expressions.append(
                    Conversation["agent_tentacle_id"] == agent_tentacle_id
                )
            else:
                thread = await session.get(Thread, thread_id)
                if thread is None or thread.kind != "native_thread":
                    raise ValueError("Native ingest requires a tailed thread")
            # Native claims share a lock across agents because the context has one owner.
            async with self.lock(
                ConversationKey(
                    thread_id=thread_id,
                    agent_id="" if native else agent_tentacle_id,
                    subagent_id=subagent_id,
                )
            ):
                conversation = await session.one_or_none(
                    Conversation,
                    options=[
                        selectinload(Conversation["runs"]).raiseload(
                            AgentRun["messages"]
                        )
                        if with_runs and not with_run_messages
                        else lazyload(Conversation["runs"]),
                    ],
                    expressions=expressions,
                )
                if (
                    native
                    and conversation is not None
                    and conversation.agent_tentacle_id != agent_tentacle_id
                ):
                    raise ValueError("The tailed thread belongs to another agent")
                if conversation is None:
                    conversation = Conversation(
                        thread_id=thread_id,
                        agent_tentacle_id=agent_tentacle_id,
                        subagent_id=subagent_id,
                        model=model,
                        parent_conversation_id=parent_conversation_id,
                    )
                    session.add(conversation)
                if name and not conversation.name:
                    conversation.name = name.strip() or None
                await session.flush()
                await session.commit()
            if with_runs:
                await conversation.runs
            return conversation

    async def link_parent_run(
        self,
        run_id: str,
        *,
        parent_run_id: str | None,
        parent_tool_call_id: str | None,
    ) -> None:
        """Stamp a recorded run's place in the run tree, after the fact. The
        runner stays ignorant of why it ran; the caller that spawned it links
        the turn to its own run and tool call once the child returns. MCP callers
        supply only the tool call id; saving the parent's tool result supplies
        its run id. A run that recorded nothing has no row to link — not an error.
        """
        async with async_session() as session:
            run = await session.one_or_none(
                AgentRun, expressions=[AgentRun["id"] == run_id]
            )
            if run is None:
                return
            run.parent_run_id = parent_run_id
            run.parent_tool_call_id = parent_tool_call_id
            await session.commit()

    async def subagents(
        self, parent_conversation_id: UUID7, *, with_run_messages: bool = True
    ) -> list[Conversation]:
        """Child conversations and runs, optionally omitting the runs' messages."""
        async with async_session() as session:
            rows = await session.list(
                Conversation,
                limit=None,
                options=[]
                if with_run_messages
                else [
                    selectinload(Conversation["runs"]).raiseload(AgentRun["messages"])
                ],
                expressions=[
                    Conversation["parent_conversation_id"] == parent_conversation_id
                ],
            )
        return list(rows)

    async def for_thread(self, thread_id: UUID7) -> list[Conversation]:
        """The thread's agent conversations, subagents included, each with its runs.

        Run messages are not loaded: a reader after the messages pages through
        them with `messages_page`.
        """
        async with async_session() as session:
            rows = await session.list(
                Conversation,
                limit=None,
                options=[
                    selectinload(Conversation["runs"]).noload(AgentRun["messages"]),
                ],
                expressions=[Conversation["thread_id"] == thread_id],
            )
            for conversation in rows:
                await conversation.runs
        return list(rows)

    async def messages_page(
        self,
        thread_id: UUID7,
        cursor: str | None = None,
        *,
        limit: int | None = DEFAULT_MESSAGE_PAGE_SIZE,
        conversation_id: UUID7 | None = None,
        query: PagedCriteria[ModelMessage] | None = None,
    ) -> Page[ModelRequest | ModelResponse]:
        """The model messages of the thread's own conversations, newest first by
        default, continued from an Arcanus `cursor`. Ids are uuid7 and a
        run's messages are appended in processing order, so id order preserves
        each transcript's sequence across committed turns.

        Each carries the chat rows bound to it — the ones a request was built from,
        the ones a response was delivered as — so a reader has who said what
        without the prompt's dressing. Without `conversation_id`, subagents stay
        out; selecting a conversation reads only its own messages.
        """
        async with async_session() as session:
            return await self.load_messages_page(
                session,
                thread_id,
                cursor,
                conversation_id=conversation_id,
                limit=limit,
                query=query,
            )

    async def load_messages_page(
        self,
        session: AsyncSession,
        thread_id: UUID7,
        cursor: str | None = None,
        *,
        limit: int | None,
        conversation_id: UUID7 | None = None,
        query: PagedCriteria[ModelMessage] | None = None,
    ) -> Page[ModelRequest | ModelResponse]:
        if query is None:
            query = PagedCriteria[ModelMessage].model_validate({"cursor": cursor})
        scope = [
            ModelMessage["run_id"].in_(own_runs(thread_id, conversation_id)),
            *query.filters,
        ]
        bookmark = query.bookmark
        orders = query.orders(Ordering[ModelMessage])
        rows = await session.list(
            ModelMessage,
            limit=None if limit is None else limit + 1,
            offset=query.offset if query.cursor is None else None,
            order_bys=orders,
            options=[
                selectinload(ModelMessage["thread_messages"]).noload(
                    ThreadMessage["model_messages"]
                ),
                selectinload(ModelMessage["thread_messages"])
                .joinedload(ThreadMessage["sender"])
                .noload(UserProfile["user"]),
            ],
            expressions=scope if bookmark is None else [*scope, bookmark],
        )
        total = (
            len(rows)
            if query.cursor is None
            and not query.offset
            and (limit is None or len(rows) <= limit)
            else await session.count(ModelMessage, expressions=scope)
        )
        # The polymorphic read materializes every row as one of the two.
        page_rows = rows[:limit]
        items = tuple(
            row for row in page_rows if isinstance(row, ModelRequest | ModelResponse)
        )
        for item in items:
            await item.thread_messages
        return Page(
            items=items,
            total=total,
            next_cursor=query.next_cursor(
                Cursor[ModelMessage],
                page_rows[-1] if page_rows else None,
                order_bys=orders,
                limit=limit,
            ),
            has_more=len(rows) > len(page_rows),
        )

    async def usage(
        self, thread_id: UUID7, *, conversation_id: UUID7 | None = None
    ) -> RequestUsage:
        """The tokens the thread's own conversations spent, every response's usage
        summed, or just the selected conversation's, including a subagent's.
        Only the usage column is read: summing a thread must not load its parts."""
        async with async_session() as session:
            return await self.load_usage(
                session, thread_id, conversation_id=conversation_id
            )

    async def load_usage(
        self,
        session: AsyncSession,
        thread_id: UUID7,
        *,
        conversation_id: UUID7 | None = None,
    ) -> RequestUsage:
        usages = await session.scalars(
            select(ModelResponse["usage"]).where(
                ModelResponse["run_id"].in_(own_runs(thread_id, conversation_id)),
                ModelResponse["usage"].is_not(None),
            )
        )
        return sum(
            map(request_usage_adapter.validate_python, usages),
            RequestUsage(),
        )

    async def run_briefs(
        self,
        thread_id: UUID7,
        run_ids: list[str],
    ) -> list[AgentRunBrief]:
        """Lightweight summaries for the requested agent runs in any conversation
        of `thread_id` (parent or subagent). Traverses relationships and sorts in
        the database without deserializing model message `parts`."""
        if not run_ids:
            return []
        async with async_session() as session:
            run_scope = (
                Conversation["thread_id"] == thread_id,
                AgentRun["id"].in_(run_ids),
            )
            bound_prompts = (
                select(
                    AgentRun["started_at"].label("run_started_at"),
                    AgentRun["id"].label("run_id"),
                    Conversation["id"].label("conversation_id"),
                    case(
                        (AgentRun["kind"] == "external", ModelMessage["id"]),
                        else_=ThreadMessage["id"],
                    ).label("sort_key"),
                    literal(0).label("order_bias"),
                    ThreadMessage["id"].label("uid"),
                    literal(True).label("is_user"),
                    ThreadMessage["happened_at"].label("ts"),
                    ThreadMessage["message_text"].label("body"),
                    ModelMessage["id"].label("model_message_id"),
                )
                .select_from(Conversation)
                .join(Conversation["runs"])
                .join(AgentRun["messages"])
                .join(ModelMessage["thread_messages"])
                .where(
                    *run_scope,
                    ThreadMessage["direction"] == "inbound",
                    ThreadMessage["actor_kind"] == "human",
                    ThreadMessage["kind"] != "artifact",
                    ThreadMessage["message_text"].is_not(None),
                    ThreadMessage["message_text"] != "",
                )
                .cte("bound_prompts")
            )
            bound_entries = select(
                bound_prompts.c.run_started_at,
                bound_prompts.c.run_id,
                bound_prompts.c.conversation_id,
                bound_prompts.c.sort_key,
                bound_prompts.c.order_bias,
                bound_prompts.c.uid,
                bound_prompts.c.is_user,
                bound_prompts.c.ts,
                bound_prompts.c.body,
            )
            model_entries = (
                select(
                    AgentRun["started_at"].label("run_started_at"),
                    AgentRun["id"].label("run_id"),
                    Conversation["id"].label("conversation_id"),
                    ModelMessage["id"].label("sort_key"),
                    case((ModelMessage["role"] == "user", 0), else_=1).label(
                        "order_bias"
                    ),
                    ModelMessage["id"].label("uid"),
                    case(
                        (ModelMessage["role"] == "user", literal(True)),
                        else_=literal(False),
                    ).label("is_user"),
                    ModelMessage["timestamp"].label("ts"),
                    ModelMessage["message_text"].label("body"),
                )
                .select_from(Conversation)
                .join(Conversation["runs"])
                .join(AgentRun["messages"])
                .where(
                    *run_scope,
                    ModelMessage["message_text"].is_not(None),
                    ModelMessage["message_text"] != "",
                    ModelMessage["id"].not_in(select(bound_prompts.c.model_message_id)),
                )
            )
            combined = union_all(bound_entries, model_entries).subquery()
            statement = select(combined).order_by(
                combined.c.run_started_at,
                combined.c.run_id,
                combined.c.sort_key,
                combined.c.order_bias,
                combined.c.uid,
            )
            rows = (await session.execute(statement)).all()

        briefs: list[AgentRunBrief] = []
        by_run: dict[str, AgentRunBrief] = {}
        has_user_prompt: set[str] = set()
        for (
            run_started_at,
            run_id,
            conv_id,
            _,
            _,
            uid,
            is_user,
            timestamp,
            raw_body,
        ) in rows:
            body = (raw_body or "").strip()
            if not body:
                continue
            brief = by_run.get(run_id)
            if is_user:
                if run_id in has_user_prompt:
                    continue
                has_user_prompt.add(run_id)
                # Keep native question reply envelopes whole so the console can unwrap them.
                prompt = (
                    body
                    if body.startswith(
                        ("<send_user_message_question_reply>", '{"kind"')
                    )
                    else body[:RUN_BRIEF_MAX]
                )
                if brief is None:
                    brief = AgentRunBrief(
                        run_id=run_id,
                        conversation_id=conv_id,
                        uid=str(uid),
                        prompt=prompt,
                        reply="",
                        timestamp=timestamp or run_started_at,
                    )
                    by_run[run_id] = brief
                    briefs.append(brief)
                else:
                    brief.uid = str(uid)
                    brief.prompt = prompt
                    brief.timestamp = timestamp or run_started_at
                continue
            reply = body[:RUN_BRIEF_MAX]
            if brief is None:
                brief = AgentRunBrief(
                    run_id=run_id,
                    conversation_id=conv_id,
                    uid=str(uid),
                    prompt=reply,
                    reply="",
                    timestamp=timestamp or run_started_at,
                )
                by_run[run_id] = brief
                briefs.append(brief)
            elif run_id in has_user_prompt:
                brief.reply = reply
            else:
                brief.prompt = reply
        return briefs

    async def thread_id(self, conversation_id: UUID7) -> UUID7 | None:
        async with async_session() as session:
            conversation = await session.get(
                Conversation, conversation_id, options=[lazyload(Conversation["runs"])]
            )
        if conversation is None:
            return None
        return conversation.thread_id

    async def record_agent_run(
        self,
        conversation: Conversation,
        run_id: str,
        messages: Sequence[PydanticModelMessage],
        *,
        name: str | None = None,
        model_name: str | None = None,
        context_window: int | None = None,
        context_used: int | None = None,
        permission_mode: AgentPermissionMode | None = None,
        cwd: Path | None = None,
        external_id: str | None = None,
        native_turn_id: str | None = None,
        parent_run_id: str | None = None,
        parent_tool_call_id: str | None = None,
    ) -> AgentRun | None:
        """Persist an agent run's archive, completing its registration if present.
        `cwd` is the directory the run happened in, None when its caller has none.
        `external_id`, when given, updates the conversation's resumable agent
        session handle in the same commit (external-runtime agents own their own
        session). The parent pair marks a subagent's turn: the run whose tool
        call spawned it, and which call it answers."""
        if not messages:
            return None
        async with async_session() as session:
            run = await session.one_or_none(
                AgentRun,
                expressions=[
                    AgentRun["id"] == run_id,
                    AgentRun["metadata"].is_not(None),
                    ~AgentRun["messages"].any(),
                ],
                options=[noload(AgentRun["messages"])],
            )
        if run is None:
            run = AgentRun(
                id=run_id,
                conversation_id=conversation.id,
                parent_run_id=parent_run_id,
                started_at=messages[0].timestamp,
            )
        elif run.conversation_id != conversation.id:
            raise ValueError("Run is registered to a different conversation")
        elif parent_run_id not in (None, run.parent_run_id):
            raise ValueError("Run is registered with a different parent")
        run.absorb(
            type(run).Update.model_validate(
                {
                    "name": name,
                    "model_name": model_name,
                    "context_window": context_window,
                    "context_used": context_used,
                    "permission_mode": permission_mode,
                    "cwd": cwd,
                    "native_session_id": external_id,
                    "native_turn_id": native_turn_id,
                    "parent_tool_call_id": parent_tool_call_id,
                },
            )
        )
        run.messages.extend([vars(m) for m in messages])
        return await self.persist_run(run)

    async def record_run_metadata(
        self,
        run_id: str,
        *,
        name: str,
        model_name: str | None,
        context_window: int | None,
        context_used: int | None,
        permission_mode: AgentPermissionMode | None,
        cwd: Path | None,
        returned_calls: set[str],
        parent_run_id: str | None = None,
        parent_tool_call_id: str | None = None,
    ) -> None:
        """Complete a stored run's metadata and returned child links without loading its archive."""
        async with async_session() as session:
            run = await session.one(
                AgentRun,
                expressions=[AgentRun["id"] == run_id],
                options=[noload(AgentRun["messages"])],
            )
            run.name = name
            run.model_name = model_name
            run.context_window = context_window
            run.context_used = context_used
            run.permission_mode = permission_mode
            run.cwd = cwd
            if parent_run_id is not None:
                run.parent_run_id = parent_run_id
            if parent_tool_call_id is not None:
                run.parent_tool_call_id = parent_tool_call_id
            if returned_calls:
                children = await session.list(
                    AgentRun,
                    limit=None,
                    expressions=[
                        AgentRun["parent_run_id"].is_(None),
                        AgentRun["parent_tool_call_id"].in_(returned_calls),
                        AgentRun["conversation_id"].in_(
                            select(Conversation["id"]).where(
                                Conversation["parent_conversation_id"]
                                == run.conversation_id
                            )
                        ),
                    ],
                    options=[noload(AgentRun["messages"])],
                )
                for child in children:
                    child.parent_run_id = run_id
            await session.commit()

    async def driven_run(
        self, agent_tentacle_id: str, session_id: str, turn_id: str
    ) -> AgentRun | None:
        """Find the driven owner of a native turn without loading its messages."""
        async with async_session() as session:
            return await session.one_or_none(
                AgentRun,
                expressions=[
                    AgentRun["kind"] == "octomate",
                    AgentRun["conversation_id"].in_(
                        select(Conversation["id"]).where(
                            Conversation["agent_tentacle_id"] == agent_tentacle_id
                        )
                    ),
                    AgentRun["native_session_id"] == session_id,
                    AgentRun["native_turn_id"] == turn_id,
                ],
                options=[noload(AgentRun["messages"])],
            )

    async def record_external_run(
        self,
        conversation: Conversation,
        run_id: str,
        messages: Sequence[PydanticModelMessage] = (),
        *,
        name: str | None = None,
        model_name: str | None = None,
        context_window: int | None = None,
        context_used: int | None = None,
        permission_mode: AgentPermissionMode | None = None,
        cwd: Path | None = None,
        native_session_id: str,
        native_turn_id: str | None = None,
        source: str | None = None,
        start_offset: int | None = None,
        end_offset: int | None = None,
        last_line_uuid: str | None = None,
        parent_run_id: str | None = None,
        parent_tool_call_id: str | None = None,
    ) -> ExternalAgentRun | None:
        """Reserve or complete a native turn without duplicating a driven run.

        Empty input reserves its identity and can identify its spawning call
        without loading a previously recorded turn's messages.
        A stored end_offset marks a completed transcript; replay returns None.
        Completing an unfinished run replaces provisional messages atomically.

        The native session becomes the conversation's resumable external_id;
        cwd records the directory reported by the hook or transcript.
        """
        turn_key = native_turn_id or run_id
        driven = await self.driven_run(
            conversation.agent_tentacle_id, native_session_id, turn_key
        )
        if driven is not None:
            return None
        reserving = not messages and end_offset is None
        async with async_session() as session:
            stored = await session.get(
                AgentRun,
                run_id,
                options=[raiseload(AgentRun["messages"])] if reserving else [],
            )
            if (
                stored is None
                and native_turn_id is not None
                and native_turn_id != run_id
            ):
                legacy = await session.one_or_none(
                    ExternalAgentRun,
                    expressions=[
                        ExternalAgentRun["conversation_id"] == conversation.id,
                        ExternalAgentRun["native_session_id"] == native_session_id,
                        ExternalAgentRun["id"] == native_turn_id,
                    ],
                    options=[raiseload(AgentRun["messages"])],
                )
                if legacy is not None and legacy.end_offset is not None:
                    return None
            if stored is not None and not isinstance(stored, ExternalAgentRun):
                return None
            if stored is not None:
                if reserving:
                    if (
                        parent_tool_call_id is not None
                        and stored.parent_tool_call_id != parent_tool_call_id
                    ):
                        stored.parent_tool_call_id = parent_tool_call_id
                        await session.commit()
                    return stored
                if stored.end_offset is not None:
                    return None

            run = stored or ExternalAgentRun(id=run_id, conversation_id=conversation.id)
            run.absorb(
                ExternalAgentRun.Update.model_validate(
                    {
                        "conversation_id": conversation.id,
                        "native_session_id": native_session_id,
                        "native_turn_id": turn_key,
                        "parent_run_id": parent_run_id,
                        "parent_tool_call_id": parent_tool_call_id
                        or run.parent_tool_call_id,
                        "name": name,
                        "model_name": model_name,
                        "context_window": context_window,
                        "context_used": context_used,
                        "permission_mode": permission_mode,
                        "cwd": cwd,
                        "started_at": messages[0].timestamp if messages else None,
                        "source": source,
                        "start_offset": start_offset,
                        "end_offset": end_offset,
                        "last_line_uuid": last_line_uuid,
                    },
                )
            )

            # The relationship has no delete-orphan cascade; clear() only detaches.
            if run.messages:
                await session.execute(
                    delete(ModelMessage).where(ModelMessage["run_id"] == run.id)
                )
                run.messages.clear()
            run.messages.extend([vars(message) for message in messages])

            if stored is not None:
                owner = await session.get(
                    Conversation,
                    conversation.id,
                    options=[noload(Conversation["runs"])],
                )
                if owner is not None:
                    owner.external_id = native_session_id
                await session.commit()
                return run
        return await self.persist_run(run)

    async def persist_run(self, run: RunT) -> RunT:
        """Persist the supplied run and its messages in one transaction.
        Registered runs already have a conversation link.
        The run's native session ID updates the conversation's resumable handle
        in the same commit.

        Only the supplied run and its messages are added, never the caller's whole
        conversation graph: re-merging it (prior runs and their message
        collections) can make SQLAlchemy believe a message was dropped from a
        stale run collection and null its NOT NULL `run_id`, raising an
        IntegrityError.
        """
        async with async_session() as session:
            session.add(run)
            reloaded = await session.one_or_none(
                Conversation,
                expressions=[Conversation["id"] == run.conversation_id],
                options=[
                    noload(Conversation["runs"]),
                ],
            )
            if reloaded is not None:
                if run.metadata is None:
                    reloaded.runs.append(run)
                reloaded.external_id = run.native_session_id
            returned_calls = {
                part.tool_call_id
                for message in await run.messages
                if isinstance(message, ModelRequest)
                for part in message.parts
                if isinstance(part, ToolReturnPart)
            }
            if returned_calls:
                children = await session.list(
                    AgentRun,
                    limit=None,
                    expressions=[
                        AgentRun["parent_run_id"].is_(None),
                        AgentRun["parent_tool_call_id"].in_(returned_calls),
                        AgentRun["conversation_id"].in_(
                            select(Conversation["id"]).where(
                                Conversation["parent_conversation_id"]
                                == run.conversation_id
                            )
                        ),
                    ],
                    options=[noload(AgentRun["messages"])],
                )
                for child in children:
                    child.parent_run_id = run.id
            await session.commit()
            await run.messages
        return run

    async def fork(
        self,
        source: Conversation,
        target: Conversation,
        *,
        carry_external_id: bool = False,
        external_id: str | None = None,
        transcript: Jsonl | None = None,
        end_offset: int | None = None,
        permission_mode: AgentPermissionMode | None = None,
    ) -> str | None:
        """Continue `source`'s history in an empty `target`, in one transaction.

        Nothing is copied. The target's history points at the source's runs through
        `conversation_runs`, and its thread shows the source thread's ledgers through
        `thread_ledgers`, each frozen where it stands now: whatever either side says
        afterwards is its own. Only the selected conversation receives the
        independently forked runtime handle.

        A native import passes `end_offset`, where the transcript's last completed
        turn ends (an uploaded snapshot's size by default), to leave out the turns
        and compactions that end past it and cut the source's ledger before their
        chat. Compactions with unknown boundaries cannot be cut safely. Inherited
        compactions keep their identities and any unknown membership or order.
        `carry_external_id` moves the existing handle instead, for runtimes whose
        continuation requires it. Return the id of the last run the target's history
        includes, if any.
        """
        if source.thread_id == target.thread_id:
            raise ValueError("A fork requires an independent destination thread")
        if transcript is not None and (external_id is None or carry_external_id):
            raise ValueError("An imported transcript requires an independent session")
        if external_id is not None and (
            carry_external_id or external_id == source.external_id
        ):
            raise ValueError(
                "a fork requires a new external id without carrying the source"
            )
        if end_offset is None and transcript is not None:
            end_offset = transcript.size

        async with async_session() as session:
            stored_target = await session.get(
                Conversation,
                target.id,
                options=[
                    noload(Conversation["runs"]),
                ],
            )
            if stored_target is None:
                raise ValueError(f"unknown conversation {target.id}")
            if stored_target.revision is not None:
                raise ValueError("fork target already holds a saved context")
            target_thread = await session.get(Thread, target.thread_id)
            if target_thread is None:
                raise ValueError(f"unknown thread {target.thread_id}")
            if await session.count(
                Conversation,
                expressions=[
                    Conversation["thread_id"] == target.thread_id,
                    or_(
                        Conversation["id"] != target.id,
                        Conversation["runs"].any(),
                        Conversation["id"].in_(select(Compaction["conversation_id"])),
                        Conversation["id"].in_(
                            select(ConversationCompaction["conversation_id"])
                        ),
                    ),
                ],
            ) or await session.count(
                Thread,
                expressions=[
                    Thread["id"] == target.thread_id,
                    Thread["messages"].any(ThreadMessage["actor_kind"] != "system"),
                ],
            ):
                raise ValueError(
                    "fork target already holds history; refusing to splice histories"
                )

            source_thread = await session.get(Thread, source.thread_id)
            if source_thread is None:
                raise ValueError(f"unknown thread {source.thread_id}")
            origin = await session.get(
                Conversation,
                source.id,
                options=[
                    undefer(Conversation["usage"]),
                    undefer(Conversation["deferred_tool_requests"]),
                    selectinload(Conversation["runs"]).noload(AgentRun["messages"]),
                ],
            )
            if origin is None:
                raise ValueError(f"unknown conversation {source.id}")
            if origin.revision is not None:
                if end_offset is not None:
                    raise ValueError(
                        "a current context cannot be cut at a transcript offset"
                    )
                stored_target.usage = origin.usage
                stored_target.deferred_tool_requests = origin.deferred_tool_requests
                stored_target.revision = str(uuid7())
            compactions = (
                select(
                    literal(target.id),
                    Compaction["id"],
                    ConversationCompaction["position"],
                )
                .select_from(Compaction)
                .outerjoin(
                    ConversationCompaction,
                    and_(
                        ConversationCompaction["compaction_id"] == Compaction["id"],
                        ConversationCompaction["conversation_id"] == source.id,
                    ),
                )
                .where(
                    or_(
                        Compaction["conversation_id"] == source.id,
                        ConversationCompaction["conversation_id"] == source.id,
                    )
                )
            )
            if end_offset is not None:
                if await session.scalar(
                    select(
                        compactions.where(
                            or_(
                                literal(origin.external_id).is_(None),
                                Compaction["native_session_id"].is_(None),
                                and_(
                                    Compaction["native_session_id"]
                                    == origin.external_id,
                                    ExternalCompaction["end_offset"].is_(None),
                                ),
                            )
                        ).exists()
                    )
                ):
                    raise ValueError(
                        "cannot place compaction at the requested transcript boundary"
                    )
                compactions = compactions.where(
                    or_(
                        Compaction["native_session_id"] != origin.external_id,
                        ExternalCompaction["end_offset"] <= end_offset,
                    )
                )
            await session.execute(
                insert(ConversationCompaction).from_select(
                    ["conversation_id", "compaction_id", "position"], compactions
                )
            )
            dropped: set[str] = set()
            # Without an end offset the cut is the ledger's last message. With one,
            # it falls after the last chat of a completed turn: bound to one, or
            # neither bound to nor filed under an unfinished turn (a native ledger
            # names a turn's prompt by the turn's id), and said no later than the last
            # message the fork keeps.
            cut = select(func.max(ThreadMessage["id"])).where(
                ThreadMessage["thread_id"] == source.thread_id
            )
            if end_offset is not None:
                # A turn of the origin's own session that ends past the offset is
                # unfinished, and so is the subagent work it spawned. The offset is a
                # position in that session's transcript, so it judges no other run.
                unfinished = (
                    select(ExternalAgentRun["id"])
                    .where(
                        ExternalAgentRun["id"].in_(
                            select(ConversationRun["run_id"]).where(
                                ConversationRun["conversation_id"] == source.id
                            )
                        ),
                        ExternalAgentRun["native_session_id"] == origin.external_id,
                        or_(
                            ExternalAgentRun["end_offset"].is_(None),
                            ExternalAgentRun["end_offset"] > end_offset,
                        ),
                    )
                    .cte(recursive=True)
                )
                unfinished = unfinished.union(
                    select(AgentRun["id"]).where(
                        AgentRun["parent_run_id"] == unfinished.c.id
                    )
                )
                dropped = set(await session.scalars(select(unfinished.c.id)))
                dropped_turn_ids = (
                    set(
                        await session.scalars(
                            select(ExternalAgentRun["native_turn_id"]).where(
                                ExternalAgentRun["id"].in_(dropped),
                                ExternalAgentRun["native_turn_id"].is_not(None),
                            )
                        )
                    )
                    if dropped
                    else set()
                )
                # Every run in the history of a conversation in the source thread,
                # but the unfinished ones.
                kept = select(ConversationRun["run_id"]).where(
                    ConversationRun["conversation_id"].in_(
                        select(Conversation["id"]).where(
                            Conversation["thread_id"] == source.thread_id
                        )
                    ),
                    ConversationRun["run_id"].not_in(dropped),
                )
                bound = select(MessageBinding["thread_message_id"])
                cut = cut.where(
                    or_(
                        ThreadMessage["id"].in_(
                            bound.where(MessageBinding["run_id"].in_(kept))
                        ),
                        and_(
                            ThreadMessage["id"].not_in(
                                bound.where(MessageBinding["run_id"].in_(dropped))
                            ),
                            or_(
                                ThreadMessage["platform_message_id"].is_(None),
                                ThreadMessage["platform_message_id"].not_in(
                                    dropped | dropped_turn_ids
                                ),
                            ),
                            ThreadMessage["happened_at"]
                            <= select(func.max(ModelMessage["timestamp"]))
                            .where(ModelMessage["run_id"].in_(kept))
                            .scalar_subquery(),
                        ),
                    )
                )
            own_cut = await session.scalar(cut)
            ledgers = await session.list(
                ThreadLedger,
                limit=None,
                order_bys=[ThreadLedger["ledger_id"]],
                expressions=[ThreadLedger["thread_id"] == source.thread_id],
            )
            # Every ledger the source shows reaches the fork frozen: its own at the
            # cut, and the ones a fork froze into it where they already stop.
            cuts = {ledger.ledger_id: ledger.cut_message_id for ledger in ledgers}
            cuts[source.thread_id] = own_cut
            session.add_all(
                ThreadLedger(
                    thread_id=target.thread_id,
                    ledger_id=ledger_id,
                    cut_message_id=cut,
                )
                for ledger_id, cut in cuts.items()
                if cut is not None
            )

            await session.execute(
                insert(ConversationRun).from_select(
                    ["conversation_id", "run_id"],
                    select(literal(target.id), ConversationRun["run_id"]).where(
                        ConversationRun["conversation_id"] == source.id,
                        ConversationRun["run_id"].not_in(dropped),
                    ),
                )
            )
            # The cursor stops where the source's did, within what the fork shows.
            shown = max(
                (cut for cut in cuts.values() if cut is not None),
                default=None,
            )
            if shown is not None:
                cursor = await session.get(ThreadCursor, source_thread.id)
                position = cursor.position if cursor is not None else None
                session.add(
                    ThreadCursor(
                        thread_id=target_thread.id,
                        position=shown if position is None else min(position, shown),
                    )
                )
            stored_target.name = origin.name
            stored_target.model = origin.model
            stored_target.permission_mode = permission_mode or origin.permission_mode
            stored_target.effort = origin.effort
            stored_target.allowed_tools = list(origin.allowed_tools)
            if transcript is not None:
                transcript.expires_at = (
                    datetime.now(UTC) + self.files.config.transcript_retention
                )
                session.add(transcript)
                await session.flush()
                stored_target.transcript_file_id = transcript.id
            if carry_external_id:
                stored_target.external_id = origin.external_id
                origin.external_id = None
            elif external_id is not None:
                stored_target.external_id = external_id
            await session.commit()
        if carry_external_id:
            source.external_id = None
        elif external_id is not None:
            target.external_id = external_id
        forked: list[str] = [run.id for run in origin.runs if run.id not in dropped]
        return forked[-1] if forked else None

    async def transcript_offsets(
        self, conversation: Conversation, *, owner_id: UUID7, provider: FileProviderName
    ) -> TranscriptOffsets:
        """Read retained sizes for this invocation and its direct subagents."""
        async with async_session() as session:
            rows = await session.execute(
                select(Conversation["id"], Conversation["subagent_id"], File["size"])
                .outerjoin(
                    File,
                    and_(
                        File["id"] == Conversation["transcript_file_id"],
                        File["owner_id"] == owner_id,
                        File["provider"] == provider,
                    ),
                )
                .where(
                    or_(
                        Conversation["id"] == conversation.id,
                        Conversation["parent_conversation_id"] == conversation.id,
                    ),
                    Conversation["agent_tentacle_id"] == conversation.agent_tentacle_id,
                )
            )
            offsets: dict[UUID7, int] = {}
            subagents: dict[UUID7, str] = {}
            for id_, subagent_id, size in rows:
                offsets[id_] = size or 0
                if id_ != conversation.id:
                    subagents[id_] = subagent_id
            return TranscriptOffsets(offsets=offsets, subagents=subagents)

    async def store_transcript(
        self,
        uploaded: UploadFile,
        start: int,
        *,
        conversation: Conversation,
        owner_id: UUID7,
        replace: bool = False,
    ) -> FileVariant:
        """Persist new bytes of a native conversation's owner-scoped transcript.

        A new rollout gets its own file. Keep the old bytes and switch the
        reference only once the first upload of the replacement succeeds.
        """
        async with self.lock(conversation.key):
            current = await self.get(conversation.id, with_runs=False)
            previous_id = current.transcript_file_id
            expected_id = conversation.transcript_file_id
            if previous_id != expected_id and (
                replace or (previous_id is not None and expected_id is not None)
            ):
                raise ConversationConflict(str(conversation.id))
            if previous_id is not None and not replace:
                return await self.files.append(
                    previous_id,
                    uploaded.file,
                    offset=start,
                    owner_id=owner_id,
                    transcript=True,
                )
            if start != 0:
                raise FileOffsetConflict(0)
            async with (
                self.files.upload(
                    uploaded,
                    owner_id=owner_id,
                    compress=True,
                ) as transcript,
                async_session() as session,
            ):
                transcript.expires_at = (
                    datetime.now(UTC) + self.files.config.transcript_retention
                )
                await self.files.persist(session, transcript)
                stored = await self.load_metadata(session, conversation.id)
                if stored.transcript_file_id is not None:
                    await self.files.schedule_expiry(session, stored.transcript_file_id)
                stored.transcript_file_id = transcript.id
                await session.commit()
            return transcript

    async def load_metadata(
        self, session: AsyncSession, conversation_id: UUID7
    ) -> Conversation:
        """Load the conversation row for an update in the caller's transaction."""
        stored = await session.get(
            Conversation, conversation_id, options=[lazyload(Conversation["runs"])]
        )
        if stored is None:
            raise ValueError(f"unknown conversation {conversation_id}")
        return stored

    async def set_external_id(
        self, conversation: Conversation, external_id: str
    ) -> None:
        """Bind the runtime session, clearing its transcript reference when the ID changes."""
        async with async_session() as session:
            stored = await self.load_metadata(session, conversation.id)
            if (
                stored.external_id != external_id
                and stored.transcript_file_id is not None
            ):
                await self.files.schedule_expiry(session, stored.transcript_file_id)
                stored.transcript_file_id = None
            stored.external_id = external_id
            await session.commit()

    async def set_permission_mode(
        self,
        conversation: Conversation,
        mode: AgentPermissionMode | None,
    ) -> Conversation:
        """Store the approval posture this conversation's agent works under.

        Callers selecting a mode validate against the running agent's catalog.
        Native observers also store modes that are no longer selectable. None clears
        the selection and lets the agent's configured default decide.

        This method only persists the selection. User changes go through the
        owning agent tentacle, which also updates its live runtime when supported.
        """
        async with async_session() as session:
            stored = await self.load_metadata(session, conversation.id)
            stored.permission_mode = mode
            await session.commit()
        conversation.permission_mode = mode
        return conversation

    async def set_effort(
        self, conversation: Conversation, effort: str | None
    ) -> Conversation:
        """Store the reasoning effort this conversation's runs ask for.

        Callers validate the level against the route the conversation runs on;
        None clears it and lets the runtime's own default decide.
        """
        async with async_session() as session:
            stored = await self.load_metadata(session, conversation.id)
            stored.effort = effort
            await session.commit()
        conversation.effort = effort
        return conversation

    async def set_name(self, conversation: Conversation, name: str) -> Conversation:
        """Store the name the runtime running this session grabbed for itself.

        Only a runtime that names its own sessions has one to store, and it revises
        it as the session goes on, so this overwrites. A name with nothing in it is
        not one, and leaves the conversation as it was.
        """
        named = name.strip()
        if not named or conversation.name == named:
            return conversation
        async with self.lock(conversation.key), async_session() as session:
            stored = await self.load_metadata(session, conversation.id)
            stored.name = named
            await session.commit()
        conversation.name = named
        return conversation

    async def grant_session_tool(
        self,
        conversation: Conversation,
        tool_name: str,
    ) -> None:
        """Persist an `allow for session` grant on the conversation, so the tool
        auto-approves on later turns."""
        fresh = await self.ensure(
            conversation.thread_id,
            agent_tentacle_id=conversation.agent_tentacle_id,
            with_runs=False,
        )
        if tool_name in fresh.allowed_tools:
            return
        async with async_session() as session:
            stored = await session.get(
                Conversation, fresh.id, options=[lazyload(Conversation["runs"])]
            )
            if stored is None:
                return
            stored.allowed_tools = [*stored.allowed_tools, tool_name]
            await session.commit()

    async def search_messages(
        self,
        conversation_id: UUID7,
        query: str,
        *,
        role: Literal["user", "assistant"] | None = None,
        limit: int = 10,
    ) -> list[ModelMessage]:
        """Conversation messages whose `message_text` contains `query`
        (case-insensitive), ordered chronologically. One polymorphic select spans
        both kinds, so an unfiltered search returns user and assistant hits in a
        single pass; `role` narrows it when set. Tool-call/thinking messages carry
        no `message_text` and never match — reach them via
        `messages_before`/`messages_after`."""
        expressions = [
            ModelMessage["conversation_id"] == str(conversation_id),
            ModelMessage["message_text"].ilike(f"%{query}%"),
        ]
        if role is not None:
            expressions.append(ModelMessage["role"] == role)
        async with async_session() as session:
            rows = await session.list(
                ModelMessage,
                limit=limit,
                order_bys=[ModelMessage["id"]],
                expressions=expressions,
            )
        return list(rows)

    async def messages_before(
        self,
        conversation_id: UUID7,
        anchor_id: UUID7,
        *,
        limit: int = 5,
    ) -> list[ModelMessage]:
        """The `limit` messages immediately preceding `anchor_id` in the
        conversation (all kinds), oldest-first."""
        async with async_session() as session:
            rows = await session.list(
                ModelMessage,
                limit=limit,
                order_bys=[ModelMessage["id"].desc()],
                expressions=[
                    ModelMessage["conversation_id"] == str(conversation_id),
                    ModelMessage["id"] < anchor_id,
                ],
            )
        return list(reversed(rows))

    async def messages_after(
        self,
        conversation_id: UUID7,
        anchor_id: UUID7,
        *,
        limit: int = 5,
    ) -> list[ModelMessage]:
        """The `limit` messages immediately following `anchor_id` in the
        conversation (all kinds), oldest-first."""
        async with async_session() as session:
            rows = await session.list(
                ModelMessage,
                limit=limit,
                order_bys=[ModelMessage["id"]],
                expressions=[
                    ModelMessage["conversation_id"] == str(conversation_id),
                    ModelMessage["id"] > anchor_id,
                ],
            )
        return list(rows)

    async def related_chat_messages(
        self,
        model_message_id: UUID7,
    ) -> list[ThreadMessage]:
        async with async_session() as session:
            message = await session.one_or_none(
                ModelMessage,
                options=[selectinload(ModelMessage["thread_messages"])],
                expressions=[ModelMessage["id"] == model_message_id],
            )
            if message is None:
                return []
            return [
                ThreadMessage.model_validate(thread_message)
                for thread_message in message.thread_messages
            ]


@dataclass
class ConversationStore(PydanticConversationStore):
    """Upstream conversation bookkeeping over the shared conversation manager.

    Loading delegates to the manager; record_conversation appends run messages and
    carryover state through Arcanus. Linked-entry persistence is not implemented,
    so upstream save, branch, fork, listing, and deletion remain unavailable.
    """

    manager: ConversationManager
    conversation_id_adapter: ClassVar[TypeAdapter[UUID7]] = TypeAdapter(UUID7)

    async def load(
        self,
        conversation_id: str,
        *,
        limit: int | None = None,
        scope: str | None = None,
    ) -> Conversation | None:
        if limit is not None or scope is not None:
            raise NotImplementedError(
                "Scoped and windowed conversation loading is not implemented"
            )
        identity = self.conversation_id_adapter.validate_python(conversation_id)
        try:
            return await self.manager.get(identity, with_runs=False, with_messages=True)
        except ConversationNotFound:
            return None

    @validate_call
    async def record_conversation(
        self,
        conversation: PydanticConversation,
    ) -> list[ModelRequest | ModelResponse]:
        """Append new run messages and replace carryover state in one transaction.

        Follows upstream load/save bookkeeping, returning the new archive rows
        instead of wrapping them in ConversationEntry objects. Runs retain their
        ownership; compaction replacements must be recorded through
        manager.record_context_compaction before loading or saving the context.
        This store does not treat an unrecorded rewrite as an implicit branch.
        Keep the passed conversation to retain its updated revision and cursor.
        """
        conversation_id = self.conversation_id_adapter.validate_python(
            conversation.conversation_id
        )
        if conversation.new_message_index is not None and not (
            0 <= conversation.new_message_index <= len(conversation.messages)
        ):
            raise ValueError("new_message_index is outside the conversation history")
        boundary = stored_boundary(conversation)
        revision = str(uuid7())
        saved: list[ModelRequest | ModelResponse] = []
        links: list[ConversationRun] = []
        async with async_session() as session:
            current = await session.get(
                Conversation,
                conversation_id,
                options=[lazyload(Conversation["runs"])],
            )
            if current is None or current.revision != conversation.revision:
                raise ConversationConflict(str(conversation_id))
            if boundary is None:
                history = await self.manager.effective_messages(current)
                if conversation.new_message_index is not None:
                    history = history[len(history) - conversation.new_message_index :]
                stored = ModelMessagesTypeAdapter.validate_python(
                    [vars(message) for message in history]
                )
                if conversation.messages[: len(stored)] != stored:
                    raise ValueError(
                        "record context compaction before saving rewritten history"
                    )
                boundary = len(stored)
            pending = conversation.messages[boundary:]
            by_run: dict[str, list[PydanticModelMessage]] = {}
            for message in pending:
                if message.run_id is None:
                    raise ValueError("new conversation messages require a run owner")
                if message.conversation_id not in (None, str(conversation_id)):
                    raise ValueError("message belongs to a different conversation")
                by_run.setdefault(message.run_id, []).append(message)
            current.usage = conversation.usage
            current.deferred_tool_requests = conversation.deferred_tool_requests
            current.revision = revision
            try:
                await session.flush()
            except StaleDataError as error:
                raise ConversationConflict(str(conversation_id)) from error
            runs = (
                {
                    run.id: run
                    for run in await session.list(
                        AgentRun,
                        limit=None,
                        expressions=[AgentRun["id"].in_(by_run)],
                        options=[noload(AgentRun["messages"])],
                    )
                }
                if by_run
                else {}
            )
            for run_id, messages in by_run.items():
                run = runs.get(run_id)
                if run is None:
                    run = AgentRun(
                        id=run_id,
                        conversation_id=conversation_id,
                        started_at=messages[0].timestamp,
                    )
                    session.add(run)
                    links.append(
                        ConversationRun(conversation_id=conversation_id, run_id=run_id)
                    )
                elif run.conversation_id != conversation_id or isinstance(
                    run, ExternalAgentRun
                ):
                    raise ValueError(
                        "run belongs to a different conversation or harness"
                    )
                rows = run.messages.bless([vars(message) for message in messages])
                for row in rows:
                    row.conversation_id = str(conversation_id)
                run.messages.extend(rows)
                saved.extend(rows)
            if links:
                await session.flush()
                session.add_all(links)
            await session.commit()
        conversation.revision = revision
        mark_stored(conversation, conversation.messages)
        return saved

    @validate_call
    async def record_compaction(
        self,
        conversation: PydanticConversation,
        *,
        after: list[PydanticModelMessage],
        trigger: CompactionTrigger,
    ) -> None:
        """Record an accepted rewrite of an already archived context.

        Resolve retained objects to their existing rows only when a rewrite occurs.
        Copies with changed parts are new compaction-owned messages. Advance the
        supplied conversation's revision and cursor for the remaining run.
        """
        identity = self.conversation_id_adapter.validate_python(
            conversation.conversation_id
        )
        current = await self.manager.get(identity, with_runs=False, with_messages=True)
        if current.revision != conversation.revision:
            raise ConversationConflict(str(identity))
        current_messages = current.ledger_messages
        retained = {
            id(message): row
            for message, row in zip(
                conversation.messages, current_messages, strict=True
            )
        }
        replacements: list[ModelRequest | ModelResponse] = []
        for message in after:
            row = retained.get(id(message))
            if row is None:
                schema = ModelRequest if message.kind == "request" else ModelResponse
                row = schema.model_validate({**vars(message), "run_id": None})
            replacements.append(row)
        revision = await self.manager.record_context_compaction(
            current,
            before=current_messages,
            after=replacements,
            trigger=trigger,
            usage=conversation.usage,
        )
        if revision is None:
            return
        conversation.messages = after
        conversation.revision = revision
        mark_stored(conversation, after)

    async def read_record(self, conversation_id: str) -> ConversationRecord | None:
        raise NotImplementedError("Conversation record heads are not persisted yet")

    async def read_records(
        self, *, scope: str | None = None, limit: int | None = None
    ) -> list[ConversationRecord]:
        raise NotImplementedError("Conversation record listing is not implemented")

    async def write_record(
        self,
        record: ConversationRecord,
        *,
        new_entries: Sequence[ConversationEntry] = (),
        expected_revision: str | None,
    ) -> None:
        raise NotImplementedError("Linked conversation entries are not persisted yet")

    async def delete_record(
        self, conversation_id: str, *, expected_revision: str
    ) -> None:
        raise NotImplementedError(
            "Revision-checked conversation record deletion is not implemented"
        )

    async def read_entry(self, entry_id: str) -> ConversationEntry:
        raise NotImplementedError("Linked conversation entries are not persisted yet")
