"""The thread chat ledger: threads, their messages, bindings to model messages,
handoffs, and history search."""

from __future__ import annotations

import re
import uuid
from asyncio import TaskGroup
from collections.abc import Sequence
from datetime import UTC, datetime
from itertools import groupby
from typing import TYPE_CHECKING, Any, TypedDict

import anyio
from arcanus import Cursor, Page, Relation
from arcanus.criteria import Ordering, with_identity_tiebreak
from arcanus.expression import Expression
from arcanus.materia.sqlalchemy import aliased, joinedload, noload, selectinload
from pydantic import UUID7, AwareDatetime
from pydantic_ai.messages import (
    BaseToolCallPart,
    BinaryContent,
    FilePart,
    TextContent,
    TextPart,
    UserContent,
)
from pydantic_ai.usage import RequestUsage
from sqlalchemy import (
    ColumnElement,
    and_,
    case,
    func,
    or_,
    select,
    union,
    union_all,
)
from sqlalchemy import update as sql_update
from uuid_utils.compat import NIL

from octomate.config.agents import AgentRouteModelName
from octomate.database import AsyncSession, async_session
from octomate.events import (
    SubagentActivityKind,
    SubagentActivityStatus,
    SubagentConversation,
    SubagentSettledEvent,
    SubagentStartedEvent,
    ThreadCommandOutcomeRecordedEvent,
    ThreadEvent,
    ThreadHandoffRecordedEvent,
    ThreadMessageRecordedEvent,
    ThreadProjectBoundEvent,
    ThreadStatusChangedEvent,
    ThreadTitleChangedEvent,
)
from octomate.managers.base import Locks, Manager
from octomate.managers.conversation import (
    ConversationManager,
    ConversationNotFound,
    own_runs,
)
from octomate.managers.deferred import DeferredActionManager
from octomate.managers.files import FileManager
from octomate.managers.invocation import Invocation, RunInterrupted
from octomate.managers.project import ProjectManager
from octomate.managers.user import UserManager
from octomate.nerve import Impulse, Nerve, UserTopic
from octomate.prompts import tagged
from octomate.schemas.annotations import MessageAnnotations
from octomate.schemas.artifacts import Artifact, McpAppArtifact
from octomate.schemas.commands import CommandOutcome
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.deferred import DeferredActionBatch
from octomate.schemas.events import MessageEvent
from octomate.schemas.files import InlineAttachment
from octomate.schemas.mcp import NativeAppCall
from octomate.schemas.messages import ModelMessage, ModelRequest, ModelResponse
from octomate.schemas.pagination import DEFAULT_MESSAGE_PAGE_SIZE, PagedCriteria
from octomate.schemas.project import Project
from octomate.schemas.runs import AgentRun, ExternalAgentRun
from octomate.schemas.segments import (
    FileSegment,
    HabitatFileData,
    MarkdownSegment,
    MessageSegment,
    QuoteSegment,
    StoredFileData,
    TextSegment,
    replace_attachments_with_limit_notice,
)
from octomate.schemas.thread import (
    ChannelActorKind,
    Handoff,
    Kick,
    KickOutcome,
    MessageBinding,
    MessageBindingKind,
    MessageSearchHit,
    Thread,
    ThreadArtifact,
    ThreadCommand,
    ThreadCursor,
    ThreadKey,
    ThreadLedger,
    ThreadMessage,
    ThreadMessageDirection,
    ThreadMessageFTS,
    ThreadQuery,
)
from octomate.schemas.user import UserProfile
from octomate.tentacles.agent import TranscriptTrait
from octomate.types.conversations import ChatType
from octomate.types.threads import ThreadStatus
from octomate.utils import is_zh_char, separate_zh_chars

if TYPE_CHECKING:
    from octomate.managers.conversation import ConversationManager
    from octomate.managers.invocation import InvocationManager, ResolvedPreferences
    from octomate.managers.workspaces import WorkspaceManager
    from octomate.tentacles.agent import AgentTentacle
    from octomate.types.model import ModelCatalog

RECAP_HEADER = (
    "Use this recap as background only. Address the current messages together, "
    "taking later corrections into account."
)


def history_match_query(query: str) -> str:
    """Chinese and English keywords expressed safely in FTS5's query language.

    Each whitespace-delimited term is its own quoted phrase, so every term must
    match and FTS operators supplied by a caller are treated as text.
    """
    terms = query.split()
    if not terms:
        raise ValueError("history search query must contain at least one word")
    escaped = [separate_zh_chars(term).replace('"', '""') for term in terms]
    return " AND ".join(f'"{term}"' for term in escaped)


def message_text_from_segments(segments: list[MessageSegment]) -> str | None:
    parts = [
        segment.data["text"]
        for segment in segments
        if isinstance(segment, (TextSegment, MarkdownSegment))
    ]
    if not parts:
        return None
    return "\n".join(parts)


def keyed(key: ThreadKey) -> list[Expression[bool]]:
    """The row a key names. A sub-thread shares its chat room's address, so a key
    names the thread nobody opened — the line the unique index draws."""
    return [
        Thread["channel_tentacle_id"] == key.channel_tentacle_id,
        Thread["chat_type"] == key.chat_type,
        Thread["chat_id"] == key.chat_id,
        Thread["channel_thread_id"] == key.channel_thread_id,
        Thread["parent_thread_id"].is_(None),
    ]


def participated_in(user_id: UUID7) -> Expression[bool]:
    """Only participation in the thread's own ledger or entry grants access."""
    return Thread["participants"].any(UserProfile["user_id"] == user_id)


def shown_by(threads: Expression[bool]) -> ColumnElement[bool]:
    """The messages shown by the threads `threads` picks out of `thread_ledgers`:
    those delivered to one of their ledgers, up to that ledger's cut."""
    return (
        select(ThreadLedger["thread_id"])
        .where(
            threads,
            ThreadLedger["ledger_id"] == ThreadMessage["thread_id"],
            or_(
                ThreadLedger["cut_message_id"].is_(None),
                ThreadMessage["id"] <= ThreadLedger["cut_message_id"],
            ),
        )
        .exists()
    )


def in_ledger(thread_id: UUID7) -> ColumnElement[bool]:
    """The messages a thread shows."""
    return shown_by(ThreadLedger["thread_id"] == thread_id)


def in_history_of(senders: list[UUID7]) -> ColumnElement[bool]:
    """Messages in threads these senders participated in, including task entries.

    Inherited messages are readable history, not participation in the destination.
    """
    # Aliased, so the rows said here never correlate with the rows being shown.
    said = aliased(ThreadMessage)
    spoken_in = select(said["thread_id"]).where(
        said["sender_id"].in_(senders),
    )
    spoken_in = spoken_in.union(
        select(Thread["id"]).where(
            Thread["entry_message_id"].in_(
                select(said["id"]).where(said["sender_id"].in_(senders))
            )
        )
    )
    return shown_by(ThreadLedger["thread_id"].in_(spoken_in))


# What a listing can show of an opening line before it stops reading as a name.
TITLE_MAX = 72


def thread_title(text: str | None) -> str | None:
    """A name for a thread, out of one line of what was said in it.

    Whitespace is folded because a directive arrives with its own newlines and a
    listing has one line to give it. A message with nothing in it names nothing,
    and the row goes on falling back to its surface.
    """
    line = " ".join((text or "").split())
    if not line:
        return None
    return line if len(line) <= TITLE_MAX else f"{line[:TITLE_MAX].rstrip()}…"


class ThreadDetail(TypedDict):
    thread: Thread
    conversations: list[Conversation]
    projects: list[Project]
    batches: list[DeferredActionBatch]
    usage: RequestUsage
    model: Page[ModelRequest | ModelResponse]
    unbound: Page[ThreadMessage | ThreadCommand | ThreadArtifact] | None


class ThreadManager(Manager, Locks[ThreadKey]):
    """Owns durable thread chat ledger persistence."""

    users: UserManager
    files: FileManager
    projects: ProjectManager
    conversations: ConversationManager
    deferred_actions: DeferredActionManager
    nerve: Nerve

    def __init__(
        self,
        *,
        users: UserManager,
        files: FileManager,
        projects: ProjectManager,
        conversations: ConversationManager,
        deferred_actions: DeferredActionManager,
        nerve: Nerve,
    ) -> None:
        # Every ledger row references its sender's registry profile — the host
        # constructs this manager around its one identity registry.
        self.users = users
        self.files = files
        self.projects = projects
        self.conversations = conversations
        self.deferred_actions = deferred_actions
        self.nerve = nerve

    async def ensure(
        self,
        address_or_key: ChannelAddress | ThreadKey,
        *,
        project: Project | None = None,
        additional_projects: list[Project] | None = None,
        worktree: bool | None = None,
        title: str | None = None,
        new: bool = False,
        native: bool = False,
        owner_id: UUID7 | None = None,
        entry_message_id: UUID7 | None = None,
    ) -> Thread:
        """The thread this key names, created if it is new.

        A key names a surface, so it resolves the thread nobody opened. A chat
        room's sub-threads share its address and are reached by id, through it.

        A channel-supplied `title` refreshes the surface's stored name, including
        existing groups and DMs previously named from an opening line.

        `project` and `additional_projects` attribute a thread being created and
        are ignored for one that already exists: the selection is frozen, so
        declaring a project later attributes new threads rather than rewriting old
        ones. It is not part of the key either — the key is what the thread's history
        is filed under, and attribution must never move it.

        Only a thread and a native thread can take projects. Additional projects
        require a primary, and every selected project must be enabled and belong
        to `owner_id`. The complete selection is stored in one transaction.
        `worktree` chooses separate retained checkouts at creation; omit it on
        continuation to retain the stored choice. An explicit change is refused.

        `new=True` refuses an existing surface under the creation lock. A native
        provider claiming a fresh session cannot thereby attach an existing one.
        `native=True` marks a tailed thread at creation, independently of its
        configured agent's address, and refuses an existing ordinary thread.

        `owner_id` records the first registered caller without replacing one.
        Native intake additionally requires that owner; driven access is governed
        by its existing caller authorization, independently of this attribution.
        DMs require an owner and never claim existing ownerless history.
        `entry_message_id` links a new platform task to its group-main request;
        an existing task cannot acquire a different entry.
        """
        if isinstance(address_or_key, ChannelAddress):
            key = ThreadKey.model_validate(address_or_key)
        else:
            key = address_or_key
        if entry_message_id is not None and (native or key.chat_type != "thread"):
            raise ValueError("Only a platform task can record an entry here")
        if native and key.chat_type != "thread":
            raise ValueError("Native ingest requires a thread address")
        # The lock spans the read, the insert and the commit: a loser that woke
        # after the winner's read but before its commit would still find nothing.
        async with self.lock(key), async_session() as session:
            thread = await session.one_or_none(
                Thread,
                options=[
                    selectinload(Thread["conversations"]).noload("*"),
                    selectinload(Thread["additional_projects"]),
                ],
                expressions=keyed(key),
            )
            if new and thread is not None:
                raise ValueError("The thread already exists")
            if (
                thread is not None
                and entry_message_id is not None
                and thread.entry_message_id != entry_message_id
            ):
                raise ValueError("The task already exists with a different entry")
            if native and thread is not None and thread.kind != "native_thread":
                raise ValueError("Native ingest cannot claim an ordinary thread")
            if (
                thread is not None
                and worktree is not None
                and thread.worktree != worktree
            ):
                raise ValueError("A thread's worktree mode cannot be changed")
            if (
                key.chat_type == "dm"
                and (thread.owner_id if thread is not None else owner_id) is None
            ):
                raise ValueError("DM threads require a registered owner")
            if thread is None:
                if worktree and (project is None or native):
                    raise ValueError("Worktree mode requires a driven project thread")
                thread = Thread(
                    channel_tentacle_id=key.channel_tentacle_id,
                    chat_type=key.chat_type,
                    chat_id=key.chat_id,
                    channel_thread_id=key.channel_thread_id,
                    kind="native_thread" if native else key.chat_type,
                    owner_id=owner_id,
                    entry_message_id=entry_message_id,
                    worktree=worktree or False,
                )
                await self.projects.bind(
                    session, thread, project, additional_projects or []
                )
                session.add(thread)
            if (
                native
                and owner_id is not None
                and thread.owner_id is not None
                and thread.owner_id != owner_id
            ):
                raise PermissionError("Native session belongs to another user")
            if thread.owner_id is None and owner_id is not None:
                thread.owner_id = owner_id
            title_changed = title is not None and thread.title != title
            if title_changed:
                thread.title = title
                thread.updated_at = datetime.now(UTC)
            await session.flush()
            await thread.handoffs
            await thread.project
            await thread.additional_projects
            await session.commit()
        if title_changed:
            await self.publish(
                thread,
                ThreadTitleChangedEvent(
                    thread_id=thread.id,
                    title=thread.title,
                    updated_at=thread.updated_at,
                ),
            )
        return thread

    async def open_sub_thread(
        self,
        parent: Thread,
        *,
        owner_id: UUID7 | None = None,
        entry_message_id: UUID7 | None = None,
    ) -> Thread:
        """The thread one kick in `parent` does its work in.

        Flat group channels use internal tasks while their messages stay in the
        group ledger. Platforms with subthreads use their own destinations.

        Opened, never looked up: a sub-thread has no address of its own to be found
        by, and each kick wants its own. A redelivered event therefore opens a
        second — that is a duplicate to stop where it is made, in the ledger, not
        here.
        """
        if parent.parent_thread_id is not None:
            raise ValueError(
                f"thread {parent.id} is already a sub-thread of "
                f"{parent.parent_thread_id}: a chat room nests one level"
            )
        if parent.kind == "dm" and parent.owner_id is None:
            raise ValueError("DM threads require a registered owner")
        key = parent.key
        thread = Thread(
            channel_tentacle_id=key.channel_tentacle_id,
            chat_type=key.chat_type,
            chat_id=key.chat_id,
            # The chat room's own, verbatim: the platform never made this thread, so
            # there is no id of its own to carry, and anything invented here would be
            # sent back to the platform as a real one. Sharing the address is what
            # makes a sub-thread's key resolve to the chat room it was opened in.
            channel_thread_id=key.channel_thread_id,
            kind=key.chat_type,
            parent_thread_id=parent.id,
            entry_message_id=entry_message_id,
            owner_id=parent.owner_id if parent.kind == "dm" else owner_id,
        )
        async with async_session() as session:
            session.add(thread)
            await session.flush()
            await thread.handoffs
            await thread.project
            await session.commit()
        return thread

    async def enter(
        self,
        address_or_key: ChannelAddress | ThreadKey,
        *,
        current: Thread | None = None,
        owner_id: UUID7 | None = None,
    ) -> Thread:
        """The thread a turn arriving at this surface does its work in.

        DMs keep a continuous conversation on their main surface, just as platform
        threads and native threads keep theirs. A group main is admitted only
        as a source; routing opens its platform task thread before execution.

        `current` is the thread the turn is already in, and it is kept when this
        surface is the chat room that thread was opened in: an agent taking the
        conversation over in place is still answering the same kick, and a second
        sub-thread would split one answer across two model contexts.

        An existing task requires its recorded owner,
        including after the platform profile is unlinked or linked to another user.
        """
        surface = await self.ensure(address_or_key, owner_id=owner_id)
        target = (
            current
            if current is not None and current.parent_thread_id == surface.id
            else surface
        )
        if target is surface and surface.kind == "group":
            return surface
        if target.owner_id is None or target.owner_id != owner_id:
            raise PermissionError("Only the thread owner may control this task")
        return target

    async def surface(self, thread: Thread) -> Thread:
        """The surface this thread is on: itself, or the chat room it was opened in.

        A sub-thread has none of its own — no address, no chat ledger, no thread
        cursor — so this is the one place the split between where a run happens and
        where it is seen gets made. Nesting is one level, so it never walks.
        """
        if thread.parent_thread_id is None:
            return thread
        parent = await self.get(thread.parent_thread_id, with_messages=False)
        if parent is None:
            raise ValueError(
                f"thread {thread.id} names parent {thread.parent_thread_id}, "
                "which does not exist"
            )
        return parent

    @staticmethod
    def fork_title(source: Conversation, thread: Thread) -> str | None:
        """What a fork of `source`, from `thread`, is first called: what the source
        goes by, the name its runtime gave the session or else the thread's title.
        None when it goes by nothing, and the fork takes a name the way a new thread
        does."""
        return thread_title(source.name or thread.title)

    async def set_status(self, thread: Thread, status: ThreadStatus) -> None:
        """Change the thread's status without touching its ledger or bindings."""
        async with async_session() as session:
            await session.execute(
                sql_update(Thread).filter_by(id=thread.id).values(status=status)
            )
            await session.commit()
        thread.status = status
        await self.publish(
            thread, ThreadStatusChangedEvent(thread_id=thread.id, status=status)
        )

    async def rename(
        self,
        thread: Thread,
        title: str | None,
        *,
        replay: bool = False,
    ) -> Thread:
        """Give the thread the name the runtime running it grabbed for itself.

        Unlike the opening line `store_messages` falls back to, this is a name for
        the work rather than for how it was asked for, so it overwrites — and goes
        on overwriting, because the runtime revises it as the session goes on. A
        name with nothing in it is not one, and leaves the thread as it was.
        A group's main chat keeps its platform name, and a DM keeps the bot's
        name; only their work sub-threads take generated titles.

        When `replay=True`, the title comes from historical transcript catch-up,
        so `updated_at` is left untouched and no live `UserTopic` event is sent.
        """
        if thread.kind in {"group", "dm"} and thread.parent_thread_id is None:
            return thread
        named = thread_title(title)
        if named is None or thread.title == named:
            return thread
        async with async_session() as session:
            stored = await session.get(Thread, thread.id)
            if stored is None:
                raise ValueError(f"unknown thread {thread.id}")
            stored.title = named
            if not replay:
                stored.updated_at = datetime.now(UTC)
            await session.commit()
        thread.title = named
        if not replay:
            await self.publish(
                thread,
                ThreadTitleChangedEvent(
                    thread_id=thread.id,
                    title=named,
                    updated_at=stored.updated_at,
                ),
            )
        return thread

    async def bind(
        self,
        thread_id: UUID7,
        project: Project,
        *,
        additional_projects: list[Project] | None = None,
    ) -> Thread:
        """Attribute an unbound thread to a primary and additional projects, once.

        Every selected project must be enabled and belong to the recorded owner.
        Validation and the complete selection are committed in one transaction.

        The one exception to a project being written when the row is created: a
        chat thread exists before anyone has said what it is about, so the
        attribution has to be able to arrive later. It arrives once. A second bind
        is refused rather than switching — the first project's workspace holds work
        nobody has reviewed yet, and a thread whose project moved is a record of
        what it did somewhere it no longer says it was. A different project is a
        different thread.

        A DM and a group chat are refused for the reason `ATTRIBUTABLE_KINDS`
        gives: they outlive every project in them. Both refusals are `BindRefusal`;
        a thread that does not exist is a plain `ValueError`, a wiring bug.

        No workspace is made here. A run's working directory is fixed when its
        process spawns, so this takes effect on the thread's next turn and the
        caller has to say so.
        """
        async with async_session() as session:
            thread = await session.get(Thread, thread_id, options=[noload("*")])
            if thread is None:
                raise ValueError(f"no thread {thread_id} to bind")
            key = thread.key

        async with self.lock(key), async_session() as session:
            thread = await session.get(
                Thread, thread_id, options=[selectinload(Thread["additional_projects"])]
            )
            if thread is None:
                raise ValueError(f"no thread {thread_id} to bind")
            await self.projects.bind(
                session, thread, project, additional_projects or []
            )
            await session.commit()

        # Read the thread back rather than returning the row that changed. `project`
        # is eagerly loaded, so the copy that set the id is still holding the answer
        # it was loaded with.
        bound = await self.get(thread_id)
        if bound is None:
            raise ValueError(f"thread {thread_id} vanished while binding")
        await self.publish(
            bound,
            ThreadProjectBoundEvent(
                thread_id=bound.id,
                project_id=project.id,
                updated_at=bound.updated_at,
            ),
        )
        return bound

    async def set_additional_projects(
        self, thread: Thread, projects: list[Project]
    ) -> Thread:
        """Replace an owned thread's additional projects without changing its primary."""
        async with self.lock(thread.key), async_session() as session:
            stored = await session.get(
                Thread,
                thread.id,
                options=[selectinload(Thread["additional_projects"])],
            )
            if stored is None:
                raise ValueError(f"unknown thread {thread.id}")
            await self.projects.set_additional_projects(session, stored, projects)
            stored.updated_at = datetime.now(UTC)
            await session.commit()
        updated = await self.get(thread.id)
        if updated is None:
            raise ValueError(f"thread {thread.id} vanished while updating projects")
        return updated

    async def get(
        self,
        thread_id: UUID7 | ThreadKey,
        *,
        with_messages: bool = True,
        user_id: UUID7 | None = None,
    ) -> Thread | None:
        """The thread by primary key, or by the key it is filed under, or None —
        its handoffs with the row, its ledger only when asked for. A key never
        creates one, unlike `ensure`.

        `with_messages=True` is the whole ledger, deliberately: it is what a reader
        rebuilding a thread wants, and it is unbounded in a room, so a caller after
        one row wants `find_message` and a caller after the recent ones wants
        `chat_messages_before`.

        Either way the model ledger stays behind: it hangs off a message, and
        `related_model_messages` is how a caller asks for it — dragging it here
        would put a query per message behind every thread read.

        `user_id` restricts access to participation in the thread's own ledger or entry;
        messages inherited from another thread grant no access.
        """
        options = (
            [selectinload(Thread["messages"]).noload(ThreadMessage["model_messages"])]
            if with_messages
            else []
        )
        options.append(selectinload(Thread["conversations"]).noload("*"))
        options.append(selectinload(Thread["additional_projects"]))
        async with async_session() as session:
            expressions = (
                keyed(thread_id)
                if isinstance(thread_id, ThreadKey)
                else [Thread["id"] == thread_id]
            )
            if user_id is not None:
                expressions.append(participated_in(user_id))
            thread = await session.one_or_none(
                Thread, expressions=expressions, options=options
            )
            if thread is None:
                return None
        return thread

    async def detail(
        self,
        thread_id: UUID7,
        user_id: UUID7,
        *,
        conversation_id: UUID7 | None = None,
        limit: int = DEFAULT_MESSAGE_PAGE_SIZE,
    ) -> ThreadDetail | None:
        """Read the owner's thread metadata and first ledger pages in one transaction."""
        async with async_session() as session:
            result = await session.execute(
                select(Thread)
                .where(Thread["id"] == thread_id, participated_in(user_id))
                .options(
                    joinedload(Thread["project"]),
                    joinedload(Thread["additional_projects"]),
                    selectinload(Thread["conversations"])
                    .selectinload(Conversation["runs"])
                    .noload(AgentRun["messages"]),
                )
            )
            thread = result.unique().scalar_one_or_none()
            if thread is None:
                return None
            if thread.owner_id is None or thread.owner_id != user_id:
                raise PermissionError("Only the thread owner may control this task")
            conversations = list(await thread.conversations)
            if conversation_id is not None and not any(
                row.id == conversation_id for row in conversations
            ):
                raise ConversationNotFound("no conversation in this thread")
            for conversation in conversations:
                await conversation.runs

            model = await self.conversations.load_messages_page(
                session, thread_id, limit=limit, conversation_id=conversation_id
            )
            if model.has_more:
                usage = await self.conversations.load_usage(
                    session, thread_id, conversation_id=conversation_id
                )
            else:
                usage = sum(
                    (
                        row.usage
                        for row in model.items
                        if isinstance(row, ModelResponse)
                    ),
                    RequestUsage(),
                )
            return ThreadDetail(
                thread=thread,
                conversations=conversations,
                projects=thread.selected_projects,
                batches=await self.deferred_actions.load_for_thread(
                    session, thread_id, include_decisions=True
                ),
                usage=usage,
                model=model,
                unbound=await self.load_messages_page(
                    session, thread_id, limit=limit, unbound=True
                )
                if conversation_id is None
                else None,
            )

    async def archived_in_chat(
        self,
        channel_tentacle_id: str,
        chat_type: ChatType,
        chat_id: str,
        channel_thread_ids: list[str],
    ) -> set[str]:
        """Return the archived platform keys, leaving unregistered keys available."""
        if not channel_thread_ids:
            return set()
        key = func.coalesce(Thread["channel_thread_id"], "")
        async with async_session() as session:
            return set(
                await session.scalars(
                    select(key).where(
                        Thread["channel_tentacle_id"] == channel_tentacle_id,
                        Thread["chat_type"] == chat_type,
                        Thread["chat_id"] == chat_id,
                        Thread["parent_thread_id"].is_(None),
                        Thread["status"] == "archived",
                        key.in_(channel_thread_ids),
                    )
                )
            )

    async def list_thread(
        self,
        criteria: ThreadQuery | None = None,
        *,
        user_id: UUID7 | None = None,
    ) -> Page[Thread]:
        """Page matching threads without their ledgers, optionally scoped to a participant."""
        criteria = criteria or ThreadQuery()
        expressions = criteria.filters
        if user_id is not None:
            expressions = (participated_in(user_id), *expressions)
        limit = criteria.limit
        if criteria.cursor and criteria.cursor.limit is not None:
            limit = min(criteria.cursor.limit, 100)
        bookmark = criteria.bookmark
        orders = with_identity_tiebreak(Thread, criteria.orders(Ordering[Thread]))
        async with async_session() as session:
            rows = await session.list(
                Thread,
                limit=limit + 1,
                offset=criteria.offset if criteria.cursor is None else None,
                options=[
                    selectinload(Thread["conversations"]).noload("*"),
                    selectinload(Thread["additional_projects"]),
                ],
                order_bys=orders,
                expressions=expressions
                if bookmark is None
                else [*expressions, bookmark],
            )
            total = await session.count(Thread, expressions=expressions)
        items = tuple(rows[:limit])
        return Page(
            items=items,
            total=total,
            next_cursor=criteria.next_cursor(
                Cursor[Thread],
                items[-1] if items else None,
                order_bys=orders,
                limit=limit,
            ),
            has_more=len(rows) > len(items),
        )

    async def publish(self, thread: Thread, *events: ThreadEvent) -> None:
        """Publish committed thread events to each eligible user's topic.

        Resolve registered participants once for the supplied events, without a cache,
        matching listing and access checks. Inherited history grants no access.
        Sub-threads are not listed. Token events never call this method.
        """
        if thread.parent_thread_id is not None:
            return
        async with async_session() as session:
            user_ids = await session.scalars(
                select(UserProfile["user_id"])
                .where(
                    UserProfile["user_id"].is_not(None),
                    UserProfile["id"].in_(
                        select(ThreadMessage["sender_id"]).where(
                            ThreadMessage["thread_id"] == thread.id
                        )
                    ),
                )
                .distinct()
            )
        impulses = [Impulse(event) for event in events]
        for user_id in user_ids:
            for impulse in impulses:
                self.nerve.deliver(UserTopic(user_id), impulse)

    def publish_subagent(
        self,
        owner_id: UUID7 | None,
        child: Conversation,
        *,
        invocation_id: str | None = None,
        kind: SubagentActivityKind = "subagent",
        status: SubagentActivityStatus | None = None,
    ) -> None:
        """Only the owner can read conversations. Keep replies on the thread stream."""
        if owner_id is None:
            return
        conversation = SubagentConversation.model_validate(child, from_attributes=True)
        invocation_id = invocation_id or child.subagent_id
        if status is None:
            event = SubagentStartedEvent(
                invocation_id=invocation_id,
                kind=kind,
                name=child.name or child.agent_tentacle_id,
                conversation=conversation,
            )
        else:
            event = SubagentSettledEvent(
                invocation_id=invocation_id, status=status, conversation=conversation
            )
        self.nerve.deliver(UserTopic(owner_id), Impulse(event))

    async def publish_replay_summary(self, address: ChannelAddress) -> None:
        """Emit one coalesced UserTopic update after a quiet historical replay."""
        thread = await self.get(ThreadKey.model_validate(address), with_messages=False)
        if thread is None:
            return
        async with async_session() as session:
            latest_id = await session.scalar(
                select(ThreadMessage["id"])
                .where(ThreadMessage["thread_id"] == thread.id)
                .order_by(
                    ThreadMessage["happened_at"].desc(), ThreadMessage["id"].desc()
                )
                .limit(1)
            )
        events: list[ThreadEvent] = []
        if latest_id is not None:
            events.append(
                ThreadMessageRecordedEvent(
                    thread_id=thread.id,
                    message_id=latest_id,
                    updated_at=thread.updated_at,
                )
            )
        if thread.title is not None:
            events.append(
                ThreadTitleChangedEvent(
                    thread_id=thread.id,
                    title=thread.title,
                    updated_at=thread.updated_at,
                )
            )
        if events:
            await self.publish(thread, *events)

    async def store_messages(
        self,
        messages: list[ThreadMessage],
        thread: Thread,
        *,
        quiet: bool = False,
        historical: bool = False,
    ) -> None:
        """Persist an ordered batch of ledger rows in one transaction.

        The row is touched, not only appended to. `updated_at` fires on an update
        of the thread and writing to its ledger is not one, so a session being
        tailed right now would keep the timestamp it was created with and sink, in
        a listing ordered by it, under threads nothing has ever said a word in.

        When `historical=True`, `updated_at` tracks the transcript's own message
        timestamps rather than wall-clock import time. When `quiet=True`, live
        `UserTopic` notifications are suppressed so a catch-up stream can emit one
        summary refresh at the end instead of flooding the sidebar.

        A thread nobody has named takes its name from this row when a person wrote
        it. The listing carries no messages, so the first thing said is the only
        name a row has until a runtime grabs one of its own (`rename`).
        """
        if not messages:
            return
        for message in messages:
            if (
                message.direction == "inbound"
                and message.kind == "message"
                and self.files.too_many_attachments(message.segments)
            ):
                replace_attachments_with_limit_notice(message.segments)
        async with async_session() as session:
            had_messages = (
                bool(
                    await session.scalar(
                        select(
                            select(ThreadMessage["id"])
                            .where(ThreadMessage["thread_id"] == thread.id)
                            .exists()
                        )
                    )
                )
                if historical
                else True
            )
            session.add_all(messages)
            session.add_all(
                entry for message in messages if (entry := message.search_entry())
            )
            row = await session.get(Thread, thread.id)
            if row is None:
                raise ValueError(f"unknown thread {thread.id}")
            previous_title = row.title
            if historical:
                latest = max(message.happened_at for message in messages)
                row.updated_at = max(row.updated_at, latest) if had_messages else latest
            else:
                row.updated_at = datetime.now(UTC)
            for message in messages:
                if (
                    row.title is None
                    and (
                        row.kind not in {"group", "dm"}
                        or row.parent_thread_id is not None
                    )
                    and message.direction == "inbound"
                    and message.actor_kind == "human"
                ):
                    row.title = thread_title(message.message_text)
            await session.commit()
        if quiet:
            return
        events: list[ThreadEvent] = [
            ThreadMessageRecordedEvent(
                thread_id=thread.id,
                message_id=message.id,
                updated_at=row.updated_at,
            )
            for message in messages
        ]
        if row.title != previous_title:
            events.append(
                ThreadTitleChangedEvent(
                    thread_id=thread.id, title=row.title, updated_at=row.updated_at
                )
            )
        await self.publish(thread, *events)

    async def record_artifact(
        self,
        thread_id: UUID7,
        artifact: Artifact,
        *,
        sender: UserProfile,
        agent_tentacle_id: str,
        happened_at: datetime | None = None,
        quiet: bool = False,
        historical: bool = False,
    ) -> ThreadArtifact:
        """Commit an artifact and its ledger reference together before publication."""
        thread = await self.get(thread_id, with_messages=False)
        if thread is None:
            raise ValueError(f"unknown thread {thread_id}")
        sender = await self.users.ensure_profile(thread.channel_tentacle_id, sender)
        message = ThreadArtifact(
            thread_id=thread.id,
            direction="outbound",
            actor_kind="agent",
            sender_id=sender.id,
            agent_tentacle_id=agent_tentacle_id,
            happened_at=happened_at or datetime.now(UTC),
            artifact_id=artifact.id,
            artifact=Relation(artifact),
        )
        await self.store_messages([message], thread, quiet=quiet, historical=historical)
        return message

    async def record_command_outcome(
        self, receipt_id: uuid.UUID, outcome: CommandOutcome
    ) -> None:
        """Persist an outcome without mutating a caller's receipt snapshot. Under the
        thread's lock, only the outcome and the thread's `updated_at` are written."""
        async with async_session() as session:
            receipt = await session.get(
                ThreadCommand, receipt_id, options=[noload("*")]
            )
            if receipt is None:
                raise ValueError(f"command receipt {receipt_id} does not exist")
            thread = await session.get(Thread, receipt.thread_id, options=[noload("*")])
            if thread is None:
                raise ValueError(f"unknown thread {receipt.thread_id}")
            async with self.lock(thread.key):
                receipt.outcome = outcome
                thread.updated_at = datetime.now(UTC)
                await session.commit()
        await self.publish(
            thread,
            ThreadCommandOutcomeRecordedEvent(
                thread_id=thread.id,
                receipt_id=receipt.id,
                outcome=outcome,
                updated_at=thread.updated_at,
            ),
        )

    @staticmethod
    def render_prompt(
        messages: list[ThreadMessage], *, recap: str = "", ceiling: int = 0
    ) -> str:
        """Render the ledger in input order. A recap alone never makes a request."""
        text = "\n\n".join(
            part
            for message in messages
            if (part := message.render_prompt(ceiling=ceiling))
        )
        if not text or not recap:
            return text
        context = tagged("chat_recap", f"{RECAP_HEADER}\n\n{recap}")
        return f"{context}\n\n{text}"

    async def prepare_prompt(
        self,
        prompt: str | None,
        attachment_ids: list[uuid.UUID],
        *,
        invocation: Invocation,
    ) -> str | list[UserContent] | None:
        """Materialize attachments for agent tools and also deliver images inline."""
        if prompt is None or not attachment_ids:
            return prompt
        ids = dict.fromkeys(attachment_ids)
        if len(ids) > self.files.config.max_files_per_message:
            return prompt
        attachments = invocation.workspace.storage.attachments
        if attachments is None:
            raise ValueError("Attachment delivery requires an attachments volume")
        root = invocation.habitat.path(attachments)

        async def prepare(file_id: uuid.UUID) -> list[UserContent]:
            materialized = await self.files.materialize(file_id, invocation=invocation)
            stored = materialized.file
            path = root / materialized.relative_path
            parts: list[UserContent] = [
                f"Attachment {stored.name} ({stored.media_type}): {path}"
            ]
            if stored.media_type.startswith("image/"):
                data = await self.files.read(file_id, owner_id=invocation.owner_id)
                parts.append(
                    BinaryContent(
                        data=data,
                        media_type=stored.media_type,
                        identifier=str(stored.id),
                    )
                )
            return parts

        try:
            async with TaskGroup() as group:
                tasks = [group.create_task(prepare(file_id)) for file_id in ids]
        except ExceptionGroup as group_error:
            if len(group_error.exceptions) > 1 and not all(
                isinstance(error, RunInterrupted) for error in group_error.exceptions
            ):
                raise
            raise group_error.exceptions[0] from None
        content: list[UserContent] = [prompt]
        for task in tasks:
            content.extend(task.result())
        return content

    async def record_inbounds(
        self,
        events: list[MessageEvent],
        *,
        actor_kind: ChannelActorKind = "human",
        agent_tentacle_id: str | None = None,
        happened_at: datetime | None = None,
        quiet: bool = False,
        historical: bool = False,
    ) -> list[ThreadMessage]:
        """Record one ledger's input batch, returning one row per event in input order.

        Existing deliveries and repeated IDs within the batch reuse their row.
        New rows receive IDs in input order and commit together before publication.
        Events without a platform message ID always create new rows.

        Each event's sender is replaced with its registered profile. An explicit
        happened_at overrides event timestamps; otherwise each event keeps its own
        timestamp, or the current time when none was supplied. Recording is
        idempotent for named messages; callers must separately prevent duplicate runs.
        """
        if not events:
            return []
        keys = [
            ThreadKey(
                channel_tentacle_id=event.tentacle_id,
                chat_type=event.chat_type,
                chat_id=event.chat_id,
                channel_thread_id=event.channel_thread_id,
            )
            for event in events
        ]
        if any(key != keys[0] for key in keys[1:]):
            raise ValueError("An inbound batch must belong to one thread")
        async with TaskGroup() as tasks:
            profiles = [
                tasks.create_task(
                    self.users.ensure_profile(
                        event.tentacle_id,
                        event.sender,
                        channel_user_id=event.user_id,
                    )
                )
                for event in events
            ]
        for event, profile in zip(events, profiles, strict=True):
            event.sender = profile.result()
        thread = await self.ensure(
            keys[0],
            owner_id=events[0].sender.user_id if events[0].chat_type == "dm" else None,
        )
        ids = [event.message_id for event in events if event.message_id]
        recorded: dict[str, ThreadMessage] = {}
        # Allocate IDs under the same lock as the commit so the thread cursor
        # cannot advance past an earlier message that is still being written.
        async with self.lock(keys[0]):
            if ids:
                async with async_session() as session:
                    rows = await session.list(
                        ThreadMessage,
                        limit=None,
                        expressions=[
                            ThreadMessage["thread_id"] == thread.id,
                            ThreadMessage["platform_message_id"].in_(ids),
                            ThreadMessage["direction"] == "inbound",
                        ],
                    )
                recorded = {
                    row.platform_message_id: row
                    for row in rows
                    if row.platform_message_id is not None
                }
            messages: list[ThreadMessage] = []
            pending: list[ThreadMessage] = []
            for event in events:
                if self.files.too_many_attachments(event.segments):
                    replace_attachments_with_limit_notice(event.segments)
                existing = recorded.get(event.message_id)
                if existing is not None:
                    messages.append(existing)
                    continue
                message = ThreadMessage(
                    thread_id=thread.id,
                    platform_message_id=event.message_id or None,
                    reply_id=event.reply_id,
                    happened_at=happened_at
                    or (
                        datetime.fromtimestamp(event.timestamp, UTC)
                        if event.timestamp > 0
                        else datetime.now(UTC)
                    ),
                    direction="inbound",
                    actor_kind=actor_kind,
                    user_id=event.user_id,
                    agent_tentacle_id=agent_tentacle_id,
                    sender_id=event.sender.id,
                    segments=event.segments,
                    message_text=message_text_from_segments(event.segments),
                    raw=event.raw,
                )
                messages.append(message)
                pending.append(message)
                if event.message_id:
                    recorded[event.message_id] = message
            await self.store_messages(
                pending, thread, quiet=quiet, historical=historical
            )
        return messages

    async def record_outbound(
        self,
        thread_or_address: Thread | ChannelAddress | ThreadKey,
        *,
        agent_tentacle_id: str,
        segments: list[MessageSegment],
        platform_message_id: str | None = None,
        reply_id: str = "",
        happened_at: datetime | None = None,
        sender: UserProfile,
        owner_id: UUID7 | None = None,
        actor_kind: ChannelActorKind = "agent",
        message_text: str | None = None,
        raw: str = "",
        quiet: bool = False,
        historical: bool = False,
    ) -> ThreadMessage:
        """Write the agent's reply to the thread's ledger.
        Pass `happened_at` only when something knows better than this moment — a
        transcript replay does; an agent answering now does not.
        """
        if isinstance(thread_or_address, Thread):
            thread = thread_or_address
        else:
            thread = await self.ensure(
                thread_or_address,
                owner_id=owner_id if thread_or_address.chat_type == "dm" else None,
            )
        sender = await self.users.ensure_profile(thread.channel_tentacle_id, sender)
        message = ThreadMessage(
            thread_id=thread.id,
            platform_message_id=platform_message_id,
            reply_id=reply_id,
            happened_at=happened_at or datetime.now(UTC),
            direction="outbound",
            actor_kind=actor_kind,
            user_id="",
            agent_tentacle_id=agent_tentacle_id,
            sender_id=sender.id,
            segments=segments,
            message_text=message_text or message_text_from_segments(segments),
            raw=raw,
        )
        await self.store_messages([message], thread, quiet=quiet, historical=historical)
        return message

    async def attachment_source(self, message_id: UUID7, index: int) -> HabitatFileData:
        """Read a live reference from the outbound ledger, without opening its storage."""
        async with async_session() as session:
            message = await session.get(ThreadMessage, message_id)
            if (
                message is not None
                and message.direction == "outbound"
                and 0 <= index < len(message.segments)
            ):
                segment = message.segments[index]
                if isinstance(segment, FileSegment) and isinstance(
                    segment.data, HabitatFileData
                ):
                    return segment.data
        raise FileNotFoundError("Attachment not found")

    async def mark_presented(
        self, message_id: UUID7, platform_message_id: str | None
    ) -> None:
        """Name the platform message a ledger row was rendered as, once the
        channel that rendered it knows; a rendering with no id leaves it be."""
        if platform_message_id is None:
            return
        async with async_session() as session:
            stored = await session.one_or_none(
                ThreadMessage, expressions=[ThreadMessage["id"] == message_id]
            )
            if stored is None:
                raise ValueError(f"thread message {message_id} does not exist")
            stored.platform_message_id = platform_message_id
            await session.commit()

    async def redate_message(
        self, message: ThreadMessage, happened_at: datetime
    ) -> ThreadMessage:
        """Overrule a ledger row's clock after the fact: a transcript replay knows
        when a message really happened, while a row the live hooks wrote was stamped
        at receipt — a beat later than the transcript line, which is enough to sort a
        run's work above the prompt that caused it. Under the thread's lock, only the
        row's `happened_at` is written."""
        if message.happened_at == happened_at:
            return message
        async with async_session() as session:
            thread = await session.get(Thread, message.thread_id, options=[noload("*")])
            if thread is None:
                raise ValueError(f"unknown thread {message.thread_id}")
            async with self.lock(thread.key):
                stored = await session.get(
                    ThreadMessage, message.id, options=[noload("*")]
                )
                if stored is None:
                    raise ValueError(f"thread message {message.id} does not exist")
                stored.happened_at = happened_at
                await session.commit()
        message.happened_at = happened_at
        return message

    async def pending_prompt_messages(
        self,
        thread: Thread,
        active_agent_id: str,
        *,
        trigger_message_id: UUID7 | None = None,
        trigger_only: bool = False,
    ) -> list[ThreadMessage]:
        """Read through the opening trigger or, for a nudge, the stored target."""
        thread_id = thread.parent_thread_id or thread.id
        async with async_session() as session:
            expressions = [
                in_ledger(thread_id),
                ThreadMessage["kind"] == "message",
                or_(
                    ThreadMessage["actor_kind"] != "agent",
                    ThreadMessage["agent_tentacle_id"] != active_agent_id,
                    ThreadMessage["agent_tentacle_id"].is_(None),
                ),
            ]
            if trigger_only:
                # Earlier main-chat messages belong to the bounded recap, not
                # an unbounded backlog of instructions for this new task.
                if trigger_message_id is None:
                    raise ValueError("A trigger-only read requires a trigger message")
                expressions.append(ThreadMessage["id"] == trigger_message_id)
            else:
                cursor = ThreadCursor["thread_id"] == thread_id
                position = (
                    select(ThreadCursor["position"]).where(cursor).scalar_subquery()
                )
                target = (
                    trigger_message_id
                    or select(ThreadCursor["target"]).where(cursor).scalar_subquery()
                )
                # NIL sorts before every UUID7 and keeps the lower bound indexable.
                expressions.append(ThreadMessage["id"] > func.coalesce(position, NIL))
                expressions.append(ThreadMessage["id"] <= target)
            rows = await session.list(
                ThreadMessage,
                limit=None,
                order_bys=[ThreadMessage["id"]],
                options=[
                    joinedload(ThreadMessage["sender"]).joinedload(UserProfile["user"]),
                    noload(ThreadMessage["model_messages"]),
                ],
                expressions=expressions,
            )
        return list(rows)

    async def advance_cursor(
        self,
        thread: Thread,
        *,
        position: UUID7 | None = None,
        target: UUID7 | None = None,
    ) -> None:
        """Advance each mark independently, even when writes arrive out of order."""
        if position is None and target is None:
            raise ValueError("A cursor advance requires a position or target")
        thread_id = thread.parent_thread_id or thread.id
        async with self.lock(thread.key), async_session() as session:
            cursor = await session.get(ThreadCursor, thread_id)
            if cursor is None:
                cursor = ThreadCursor(thread_id=thread_id)
                session.add(cursor)
            if position is not None and (
                cursor.position is None or position > cursor.position
            ):
                cursor.position = position
            if target is not None and (cursor.target is None or target > cursor.target):
                cursor.target = target
            await session.commit()

    async def fork(
        self,
        agent: AgentTentacle[Any, Any],
        source: Conversation,
        destination: ThreadKey,
        *,
        sender: UserProfile,
        workspaces: WorkspaceManager,
        conversations: ConversationManager,
        invocations: InvocationManager,
        prepared: ResolvedPreferences,
    ) -> Thread:
        """Fork owned native or driven history onto an independent surface.

        Native imports use `fork_transcript`. Driven forks use Ink and
        copy the history, settings and project workspace, retaining the source
        session. The caller opens the destination and holds the runtime's turn
        guard while forking a driven conversation.
        """
        owner_id = sender.user_id
        if owner_id is None:
            raise ValueError("A fork requires a registered owner")
        preferences = prepared.agents[agent.id]
        if isinstance(preferences, str):
            raise ValueError(preferences)
        source = await conversations.get(source.id)
        if source.agent_tentacle_id != agent.id or source.subagent_id:
            raise ValueError("Only a root conversation of this runtime can be forked")
        source_thread = await self.get(source.thread_id, with_messages=False)
        if source_thread is None:
            raise FileNotFoundError("No conversation")
        driven = source_thread.kind != "native_thread"
        if driven and not agent.supports_session_fork:
            raise NotImplementedError(
                f"Agent {agent.id!r} does not support session forking"
            )
        surface = await self.get(
            source_thread.parent_thread_id or source_thread.id,
            with_messages=False,
            user_id=owner_id,
        )
        if surface is None:
            raise FileNotFoundError("No conversation")
        if not driven:
            if source.transcript_file_id is None:
                raise ValueError("The session transcript has not been uploaded yet")
            await self.files.get(source.transcript_file_id, owner_id=owner_id)
        selected = await workspaces.projects_for(source_thread, owner_id)
        project = selected[0] if selected else None
        if (
            not driven
            and project is not None
            and not await anyio.Path(project.root).is_dir()
        ):
            project = None
            selected = []
        thread = await self.ensure(
            destination,
            project=project,
            owner_id=owner_id,
            additional_projects=selected[1:],
        )
        if thread.owner_id is None or thread.owner_id != owner_id:
            raise PermissionError("Only the thread owner may control this task")
        if thread.id == source_thread.id:
            raise ValueError("A fork requires an independent destination thread")
        target = await conversations.ensure(thread.id, agent_tentacle_id=agent.id)
        async with invocations.invoke(
            agent,
            thread=thread,
            conversation=target,
            owner_id=owner_id,
            preferences=preferences,
            catalog=prepared.catalogs[agent.id],
        ) as invocation:
            if driven:
                external_id = await agent.fork_session(source, invocation)
                if source.external_id is not None and external_id in (
                    None,
                    source.external_id,
                ):
                    raise ValueError(
                        "The runtime did not create an independent session."
                    )
                await conversations.fork(source, target, external_id=external_id)
                await self.record_handoff(
                    thread,
                    to_agent_tentacle_id=agent.id,
                    to_model=source.model,
                    source_conversation_id=source.id,
                    target_conversation_id=target.id,
                )
            else:
                if not isinstance(agent, TranscriptTrait):
                    raise NotImplementedError(
                        f"Agent {agent.id!r} does not support conversation forking"
                    )
                await agent.fork_transcript(source, invocation)
        return await self.record_fork(
            source,
            thread,
            sender=sender,
            title=self.fork_title(source, source_thread),
        )

    @staticmethod
    async def validate_fork(
        agent: AgentTentacle[Any, Any],
        source: Conversation,
        *,
        sender: UserProfile,
        catalog: ModelCatalog,
    ) -> None:
        """Refuse unusable native history before a destination is created,
        including a session last run on a model this agent does not serve."""
        if sender.user_id is None:
            raise ValueError("A native fork requires a registered owner")
        if not isinstance(agent, TranscriptTrait):
            raise NotImplementedError(
                f"Agent {agent.id!r} does not support conversation forking"
            )
        _, completed = await agent.read_fork_transcript(source, owner_id=sender.user_id)
        model = completed.model_name
        if model is not None and catalog.resolve(model) is None:
            raise ValueError(
                f"This session last ran {model!r}, which {agent.id!r} does not offer "
                "with the selected provider."
            )

    async def record_fork(
        self,
        source: Conversation,
        target: Thread,
        *,
        sender: UserProfile,
        title: str | None,
    ) -> Thread:
        """Publish a user-attributed system notice after a successful fork. It names
        the source by `title`, the source's own name that the fork starts with, or by
        the source's id when it goes by nothing."""
        profile = await self.users.ensure_profile(target.channel_tentacle_id, sender)
        async with async_session() as session:
            thread = await session.get(
                Thread,
                target.id,
                options=[
                    selectinload(Thread["conversations"]).noload("*"),
                    selectinload(Thread["additional_projects"]),
                ],
            )
            if thread is None:
                raise ValueError(f"unknown thread {target.id}")
            address = thread.key.address(profile.channel_user_id)
            text = (
                f'Forked from "{title}".\n\n'
                if title is not None
                else f"Forked from conversation {source.id}.\n\n"
            )
            if thread.project_id is None:
                text += (
                    "This fork has no server project. The source working directory "
                    "and its files were not transferred.\n\n"
                )
            text += f"Current channel address:\n{address}."
            notice = ThreadMessage(
                thread_id=thread.id,
                direction="inbound",
                actor_kind="system",
                user_id=profile.channel_user_id,
                sender_id=profile.id,
                segments=[TextSegment(data={"text": text})],
                message_text=text,
            )
            session.add(notice)
            if entry := notice.search_entry():
                session.add(entry)
            previous_title = thread.title
            thread.title = title
            thread.updated_at = notice.happened_at
            await thread.handoffs
            await session.commit()
        events: list[ThreadEvent] = [
            ThreadMessageRecordedEvent(
                thread_id=thread.id,
                message_id=notice.id,
                updated_at=thread.updated_at,
            )
        ]
        if title != previous_title:
            events.append(
                ThreadTitleChangedEvent(
                    thread_id=thread.id, title=title, updated_at=thread.updated_at
                )
            )
        await self.publish(thread, *events)
        return thread

    async def record_handoff(
        self,
        thread_or_address: Thread | ChannelAddress | ThreadKey,
        *,
        to_agent_tentacle_id: str,
        source_agent_tentacle_id: str | None = None,
        to_model: AgentRouteModelName | None = None,
        reason: str = "",
        hint: str = "",
        brief: str = "",
        source_conversation_id: UUID7 | None = None,
        target_conversation_id: UUID7 | None = None,
        source_run_id: str | None = None,
        source_model_message_id: UUID7 | None = None,
    ) -> Handoff:
        if isinstance(thread_or_address, Thread):
            thread = thread_or_address
        else:
            thread = await self.ensure(thread_or_address)
        handoff = Handoff(
            thread_id=thread.id,
            source_agent_tentacle_id=source_agent_tentacle_id,
            to_agent_tentacle_id=to_agent_tentacle_id,
            to_model=to_model,
            reason=reason,
            hint=hint,
            brief=brief,
            source_conversation_id=source_conversation_id,
            target_conversation_id=target_conversation_id,
            source_run_id=source_run_id,
            source_model_message_id=source_model_message_id,
        )
        async with async_session() as session:
            if target_conversation_id is not None or to_model is not None:
                target = await session.one_or_none(
                    Conversation,
                    expressions=[Conversation["id"] == target_conversation_id]
                    if target_conversation_id is not None
                    else [
                        Conversation["thread_id"] == thread.id,
                        Conversation["agent_tentacle_id"] == to_agent_tentacle_id,
                        Conversation["subagent_id"] == "",
                    ],
                    options=[noload("*")],
                )
                if target is not None:
                    target.model = to_model
                    handoff.target_conversation_id = target.id
            session.add(handoff)
            await session.commit()
        thread.handoffs.append(handoff)
        if conversation := thread.active_conversation:
            conversation.model = to_model
        await self.publish(
            thread,
            ThreadHandoffRecordedEvent(thread_id=thread.id, handoff=handoff),
        )
        return handoff

    async def record_kick(
        self, thread: Thread, *, woke_at: AwareDatetime, outcome: KickOutcome
    ) -> Kick:
        """File a kick that just fell asleep on `thread`, timed from `woke_at`."""
        kick = Kick(thread_id=thread.id, woke_at=woke_at, outcome=outcome)
        async with async_session() as session:
            session.add(kick)
            await session.commit()
        return kick

    async def chat_message(self, profile: UserProfile, handle: str) -> ThreadMessage:
        """The chat message `handle` names within this person's history — the threads
        they have spoken in, on this account or any the registry links to it. A row
        id, or the `#msg:<id>` handle shown beside it: the platform's own id, which
        is what a brief written from the other side of a handoff has to cite."""
        if handle.startswith("#msg:"):
            named = ThreadMessage["platform_message_id"] == handle.removeprefix("#msg:")
        else:
            named = ThreadMessage["id"] == uuid.UUID(handle)
        senders = [
            profile.id,
            *(linked.id for linked in await self.users.linked_profiles(profile)),
        ]
        async with async_session() as session:
            rows = await session.list(
                ThreadMessage,
                limit=2,
                options=[noload(ThreadMessage["model_messages"])],
                expressions=[named, in_history_of(senders)],
            )
        if not rows:
            raise ValueError(f"no message {handle} in this person's history")
        if len(rows) > 1:
            raise ValueError(f"{handle} names more than one message; use a row id")
        return rows[0]

    async def find_message(
        self,
        thread_id: UUID7,
        platform_message_id: str,
        direction: ThreadMessageDirection | None,
    ) -> ThreadMessage | None:
        """The row delivered to the thread for one platform message — a turn's
        prompt, or the reply that answered it. Oldest wins, as scanning the ordered
        ledger did. A row the thread shows from a ledger a fork froze into it was
        delivered elsewhere, so it is never this one.

        Both halves of the key are indexed. The hooks and tailers ask this per turn,
        on a ledger with no ceiling, so the row has to be found by the index rather
        than by reading the room's whole tenure to match one id in Python.
        """
        async with async_session() as session:
            rows = await session.list(
                ThreadMessage,
                limit=1,
                order_bys=[ThreadMessage["happened_at"], ThreadMessage["id"]],
                # The model ledger hangs off the row and no caller here reads it;
                # `related_model_messages` is how someone asks.
                options=[noload(ThreadMessage["model_messages"])],
                expressions=[
                    ThreadMessage["thread_id"] == thread_id,
                    ThreadMessage["platform_message_id"] == platform_message_id,
                    *([ThreadMessage["direction"] == direction] if direction else []),
                ],
            )
        return rows[0] if rows else None

    async def is_task_entry(self, message_id: UUID7) -> bool:
        """Whether quoting this public message addresses a task's agent."""
        async with async_session() as session:
            return bool(
                await session.scalar(
                    select(
                        select(Thread["id"])
                        .where(Thread["entry_message_id"] == message_id)
                        .exists()
                    )
                )
            )

    async def quoted_task(
        self, surface: Thread, message_id: str, user_id: UUID7
    ) -> Thread | None:
        """Resolve an owner's quoted task within the group where it was published.

        A quote can name its original request, a platform thread's opener, or an
        answer bound to a run. Run ownership identifies the original task, never
        a fork that inherited that run. A different caller receives no task and
        may use only the public quoted message as context for fresh work.
        """
        quoted = select(ThreadMessage["id"]).where(
            ThreadMessage["thread_id"] == surface.id,
            ThreadMessage["platform_message_id"] == message_id,
            ThreadMessage["kind"] == "message",
        )
        candidates = union(
            select(Thread["id"]).where(Thread["entry_message_id"].in_(quoted)),
            select(Thread["id"]).where(
                Thread["channel_tentacle_id"] == surface.channel_tentacle_id,
                Thread["chat_id"] == surface.chat_id,
                Thread["chat_type"] == "thread",
                Thread["channel_thread_id"] == message_id,
                quoted.exists(),
            ),
            # Resolve bound run IDs first; otherwise starts at every root conversation.
            select(
                select(Conversation["thread_id"])
                .where(
                    Conversation["id"] == AgentRun["conversation_id"],
                    Conversation["subagent_id"] == "",
                )
                .scalar_subquery()
            )
            .select_from(AgentRun)
            .where(
                AgentRun["id"].in_(
                    select(MessageBinding["run_id"]).where(
                        MessageBinding["thread_message_id"].in_(quoted),
                        MessageBinding["kind"] == "assistant_reply",
                    )
                )
            ),
        ).subquery()
        # Filter the bounded candidates before loading threads, avoiding a scan of the chat index.
        authorized = select(candidates.c.id).where(
            select(Thread["id"])
            .where(
                Thread["id"] == candidates.c.id,
                Thread["owner_id"] == user_id,
                Thread["channel_tentacle_id"] == surface.channel_tentacle_id,
                Thread["chat_id"] == surface.chat_id,
                Thread["id"] != surface.id,
            )
            .correlate(candidates)
            .exists()
        )
        async with async_session() as session:
            return await session.one_or_none(
                Thread,
                expressions=[Thread["id"].in_(authorized)],
                options=[selectinload(Thread["project"])],
            )

    async def record_native_prompt(
        self,
        address: ChannelAddress,
        *,
        message_id: str,
        text: str | TextContent,
        sender: UserProfile,
        timestamp: datetime,
        actor_kind: ChannelActorKind = "human",
        attachments: list[InlineAttachment[bytes]] | None = None,
        quiet: bool = False,
    ) -> ThreadMessage:
        """Record a transcript input once, before the run commits.

        The native message identity survives reconnects. The caller holds its
        session lock across this lookup and write; the row grants the stream's
        owner access to a new thread while its model history is still folding.
        """
        thread = await self.ensure(ThreadKey.model_validate(address), native=True)
        inbound = await self.find_message(thread.id, message_id, "inbound")
        if inbound is not None:
            if inbound.happened_at != timestamp:
                await self.redate_message(inbound, timestamp)
            return inbound

        body = text.content if isinstance(text, TextContent) else text
        annotations = (
            MessageAnnotations.model_validate(text.metadata["annotations"])
            if isinstance(text, TextContent)
            else None
        )
        attachments = attachments or []
        if len(attachments) > self.files.config.max_files_per_message:
            annotations = annotations or MessageAnnotations.from_channel(
                address.channel_tentacle_id, body
            )
            annotations.reference(
                f"{len(attachments)} attachments",
                "Unimported attachment",
                note="Attachment count limit exceeded.",
            )
            attachments = []
        stored = await self.files.store_native_attachments(
            attachments, owner_id=sender.user_id
        )

        segments: list[MessageSegment] = []
        match annotations:
            case MessageAnnotations():
                segments.extend(
                    QuoteSegment(data=quote) for quote in annotations.quotes
                )
                annotations.quotes = []
                segments.append(
                    TextSegment(data={"text": body, "annotations": annotations})
                )
            case None if body or not stored:
                segments.append(TextSegment(data={"text": body}))
        segments.extend(
            FileSegment(data=StoredFileData(file_id=file.id)) for file in stored
        )
        [inbound] = await self.record_inbounds(
            [
                MessageEvent(
                    tentacle_id=address.channel_tentacle_id,
                    message_id=message_id,
                    chat_id=address.chat_id,
                    chat_type=address.chat_type,
                    user_id=sender.channel_user_id,
                    sender=sender,
                    segments=segments,
                )
            ],
            actor_kind=actor_kind,
            agent_tentacle_id=address.channel_tentacle_id
            if actor_kind == "agent"
            else None,
            happened_at=timestamp,
            quiet=quiet,
            historical=True,
        )
        return inbound

    async def native_app_matches(
        self,
        agent_id: str,
        owner_id: UUID7,
        run: ExternalAgentRun,
        captures: dict[UUID7, str],
    ) -> list[tuple[UUID7, UUID7, datetime]]:
        """Find each unlinked capture's artifact ID, response ID and response time."""
        statement = select(
            McpAppArtifact["id"],
            func.json_extract(McpAppArtifact["invocation"], "$.native_call"),
        ).where(
            McpAppArtifact["id"].in_(list(captures)),
            McpAppArtifact["owner_id"] == owner_id,
            ~select(ThreadArtifact["id"])
            .where(ThreadArtifact["artifact_id"] == McpAppArtifact["id"])
            .exists(),
        )
        async with async_session() as session:
            apps = (await session.execute(statement)).tuples().all()
        if not apps:
            return []

        # Later responses win repeated IDs. A nested call can share its enclosing item.
        calls: dict[str, ModelResponse] = {}
        items: dict[str, ModelResponse] = {}
        for message in run.messages:
            if not isinstance(message, ModelResponse):
                continue
            for part in message.parts:
                if not isinstance(part, BaseToolCallPart):
                    continue
                calls[part.tool_call_id] = message
                if part.id is not None:
                    items[part.id] = message

        matches: list[tuple[UUID7, UUID7, datetime]] = []
        for artifact_id, native_call in apps:
            if native_call is None:
                continue
            call = NativeAppCall.model_validate_json(native_call)
            if (
                call.call_id != captures[artifact_id]
                or call.agent_id != agent_id
                or call.session_id not in (None, run.native_session_id)
                or call.run_id not in (None, run.native_turn_id or run.id)
            ):
                continue
            response = calls.get(call.call_id)
            if response is None and call.item_id is not None:
                response = items.get(call.item_id)
            if response is not None:
                matches.append((artifact_id, response.id, response.timestamp))
        return sorted(matches, key=lambda row: (row[1], row[0]))

    async def bind_native_apps(
        self,
        address: ChannelAddress,
        run: ExternalAgentRun,
        sender: UserProfile,
        captures: dict[UUID7, str],
    ) -> list[ThreadArtifact]:
        """Link proxy captures only to matching calls in the authenticated turn."""
        if not captures or sender.user_id is None:
            return []
        key = ThreadKey.model_validate(address)
        async with async_session() as session, TaskGroup() as tasks:
            lookup = tasks.create_task(
                session.one_or_none(
                    Thread,
                    expressions=[
                        *keyed(key),
                        Thread["kind"] == "native_thread",
                        Thread["owner_id"] == sender.user_id,
                    ],
                    options=[noload("*")],
                )
            )
            matches = tasks.create_task(
                self.native_app_matches(
                    key.channel_tentacle_id, sender.user_id, run, captures
                )
            )
        thread = lookup.result()
        rows = matches.result()
        if thread is None or not rows:
            return []
        profile = await self.users.ensure_profile(thread.channel_tentacle_id, sender)
        entries = [
            ThreadArtifact(
                thread_id=thread.id,
                artifact_id=artifact_id,
                happened_at=timestamp,
                direction="outbound",
                actor_kind="agent",
                sender_id=profile.id,
                agent_tentacle_id=address.channel_tentacle_id,
            )
            for artifact_id, _, timestamp in rows
        ]
        await self.store_messages([*entries], thread)
        async with async_session() as session:
            for entry, (_, message_id, _) in zip(entries, rows, strict=True):
                session.add(
                    MessageBinding(
                        thread_message_id=entry.id,
                        model_message_id=message_id,
                        kind="assistant_reply",
                        run_id=run.id,
                        tool_call_id=captures[entry.artifact_id],
                    )
                )
            await session.commit()
        return entries

    async def bind_native_run(
        self,
        address: ChannelAddress,
        run: ExternalAgentRun,
        *,
        prompts: dict[UUID7, UUID7],
        answer: str,
        sender: UserProfile,
        quiet: bool = False,
    ) -> UUID7 | None:
        """Bind transcript prompts and the final reply after the run commits.

        Each prompt maps its ledger id to its committed model message id. The caller holds the session lock and publishes `run_ended`
        only after this returns, so a reader can immediately reload the ledger.
        """
        for prompt_id, message_id in prompts.items():
            await self.bind_messages(
                [prompt_id],
                message_id,
                kind="request_source",
                run_id=run.id,
            )
        if not answer:
            return None
        thread = await self.ensure(ThreadKey.model_validate(address), native=True)
        outbound = await self.find_message(thread.id, run.id, "outbound")
        answered = next(
            (
                message
                for message in reversed(run.messages)
                if isinstance(message, ModelResponse)
            ),
            None,
        )
        if outbound is None:
            segment = MarkdownSegment(data={"text": answer})
            annotations = (
                next(
                    (
                        part.provider_details["annotations"]
                        for part in answered.parts
                        if isinstance(part, TextPart)
                        and part.content == answer
                        and part.provider_details
                        and "annotations" in part.provider_details
                    ),
                    None,
                )
                if answered is not None
                else None
            )
            if annotations is not None:
                segment.data["annotations"] = MessageAnnotations.model_validate(
                    annotations
                )
            outbound = await self.record_outbound(
                thread,
                agent_tentacle_id=address.channel_tentacle_id,
                segments=[segment],
                sender=sender,
                platform_message_id=run.id,
                happened_at=answered.timestamp if answered is not None else None,
                quiet=quiet,
                historical=True,
            )
        elif (
            answered is not None
            and answered.timestamp is not None
            and outbound.happened_at != answered.timestamp
        ):
            await self.redate_message(outbound, answered.timestamp)
        await self.bind_assistant_replies([outbound.id], run_id=run.id)
        return outbound.id

    async def bind_messages(
        self,
        thread_message_ids: list[UUID7],
        model_message_id: UUID7,
        *,
        kind: MessageBindingKind,
        run_id: str,
        tool_call_id: str | None = None,
    ) -> list[MessageBinding]:
        bindings: list[MessageBinding] = []
        async with async_session() as session:
            for position, thread_message_id in enumerate(thread_message_ids):
                binding = MessageBinding(
                    thread_message_id=thread_message_id,
                    model_message_id=model_message_id,
                    kind=kind,
                    run_id=run_id,
                    tool_call_id=tool_call_id,
                    position=position,
                )
                session.add(binding)
                bindings.append(binding)
            await session.commit()
        return bindings

    async def bind_prompt_sources(
        self,
        source_message_ids: Sequence[UUID7] | None,
        *,
        run_id: str,
        messages: list[ModelRequest | ModelResponse] | None,
    ) -> None:
        """Link the opening messages to the run's first persisted user request."""
        if not source_message_ids:
            return
        if messages is None:
            raise RuntimeError("prompt-source bindings require a persisted run")
        request = next(
            (
                message
                for message in messages
                if isinstance(message, ModelRequest) and message.role == "user"
            ),
            None,
        )
        if request is None:
            raise RuntimeError(
                "prompt-source bindings require a persisted user ModelRequest"
            )
        await self.bind_messages(
            list(source_message_ids), request.id, kind="request_source", run_id=run_id
        )

    async def bind_assistant_replies(
        self,
        thread_message_ids: list[UUID7],
        *,
        run_id: str,
    ) -> list[MessageBinding]:
        if not thread_message_ids:
            return []
        async with async_session() as session:
            responses = await session.list(
                ModelResponse,
                limit=None,
                order_bys=[ModelResponse["id"]],
                expressions=[
                    ModelResponse["run_id"] == run_id,
                    ModelResponse["role"] == "assistant",
                ],
            )
        assistant_replies = [
            response
            for response in responses
            if response.message_text
            or any(isinstance(part, FilePart) for part in response.parts)
        ]
        if not assistant_replies:
            return []
        if len(assistant_replies) == len(thread_message_ids):
            bindings: list[MessageBinding] = []
            async with async_session() as session:
                for thread_message_id, response in zip(
                    thread_message_ids, assistant_replies, strict=True
                ):
                    binding = MessageBinding(
                        thread_message_id=thread_message_id,
                        model_message_id=response.id,
                        kind="assistant_reply",
                        run_id=run_id,
                        position=0,
                    )
                    session.add(binding)
                    bindings.append(binding)
                await session.commit()
            return bindings
        return await self.bind_messages(
            thread_message_ids,
            assistant_replies[-1].id,
            kind="assistant_reply",
            run_id=run_id,
        )

    async def search_timeline(
        self,
        thread_id: UUID7,
        query: str,
        *,
        conversation_id: UUID7 | None = None,
        before: UUID7 | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> Page[MessageSearchHit]:
        """Search the same human prompts and spoken replies as the timeline.

        A bound prompt uses its chat text, a delivered reply its model text.
        The English FTS index misses model-only rows and literal substrings.
        """
        runs = own_runs(thread_id, conversation_id)
        binding = (
            select(MessageBinding["model_message_id"])
            .where(
                MessageBinding["thread_message_id"] == ThreadMessage["id"],
                MessageBinding["run_id"].in_(runs),
            )
            .order_by(MessageBinding["model_message_id"])
            .limit(1)
            .scalar_subquery()
        )
        inbound = ThreadMessage["direction"] == "inbound"
        chat = select(
            ThreadMessage["id"].label("id"),
            binding.label("model_id"),
            case(
                (and_(inbound, ThreadMessage["actor_kind"] == "human"), "user"),
                else_="assistant",
            ).label("role"),
            ThreadMessage["message_text"].label("body"),
        ).where(
            in_ledger(thread_id),
            ThreadMessage["actor_kind"] != "system",
            ThreadMessage["kind"] != "artifact",
            ThreadMessage["message_text"].icontains(query, autoescape=True),
            or_(inbound, binding.is_(None))
            if conversation_id is None
            else and_(inbound, binding.is_not(None)),
        )
        model = select(
            ModelMessage["id"].label("id"),
            ModelMessage["id"].label("model_id"),
            ModelMessage["role"].label("role"),
            ModelMessage["message_text"].label("body"),
        ).where(
            ModelMessage["run_id"].in_(runs),
            ModelMessage["message_text"].icontains(query, autoescape=True),
            or_(
                ModelMessage["role"] == "assistant",
                ~ModelMessage["thread_messages"].any(inbound),
            ),
        )
        hits = union_all(chat, model).subquery()
        statement = select(hits, func.count().over())
        if before is not None:
            statement = statement.where(
                or_(hits.c.id < before, hits.c.model_id < before)
            )
        async with async_session() as session:
            rows = (
                await session.execute(
                    statement.order_by(hits.c.id.desc()).limit(limit).offset(offset)
                )
            ).all()
        items: list[MessageSearchHit] = []
        total = rows[0][-1] if rows else 0
        pattern = re.compile(f"({re.escape(query)})", re.IGNORECASE)
        for uid, model_id, role, body, _ in rows:
            left, match, right = pattern.split(body, maxsplit=1)
            items.append(
                MessageSearchHit(
                    id=uid,
                    model_id=model_id,
                    role=role,
                    excerpt=("…" if len(left) > 32 else "")
                    + left[-32:]
                    + match
                    + right[:56]
                    + ("…" if len(right) > 56 else ""),
                )
            )
        end = offset + len(items)
        return Page(
            items=tuple(items), total=total, has_more=end < total, next_cursor=str(end)
        )

    async def search_chat_messages(
        self,
        profile: UserProfile,
        query: str,
        *,
        actor_kind: ChannelActorKind | None = None,
        limit: int = 10,
    ) -> list[ThreadMessage]:
        """The messages matching every Chinese or English keyword across this person's
        history — the threads they have spoken in, on this account or any the registry
        links to it. Best lexical match first, newest first when scores tie. A
        visitor's history is one account's."""
        match_query = history_match_query(query)
        senders = [
            profile.id,
            *(linked.id for linked in await self.users.linked_profiles(profile)),
        ]
        expressions = [
            ThreadMessageFTS["message_text"].match(match_query),
            in_history_of(senders),
        ]
        # FTS5 ignores separators between Han tokens. Verify each phrase before LIMIT.
        for han, characters in groupby(query, is_zh_char):
            if han and len(phrase := "".join(characters)) > 1:
                expressions.append(ThreadMessage["message_text"].contains(phrase))
        if actor_kind is not None:
            expressions.append(ThreadMessage["actor_kind"] == actor_kind)
        async with async_session() as session:
            statement = (
                select(ThreadMessage)
                .join(
                    ThreadMessageFTS,
                    ThreadMessage["id"] == ThreadMessageFTS["message_id"],
                )
                .where(*expressions)
                .options(noload(ThreadMessage["model_messages"]))
                .order_by(
                    ThreadMessageFTS["rank"],
                    ThreadMessage["happened_at"].desc(),
                    ThreadMessage["id"].desc(),
                )
                .limit(limit)
            )
            rows = (await session.execute(statement)).scalars().all()
        return list(rows)

    async def chat_messages_before(
        self,
        thread_id: UUID7,
        anchor_id: UUID7,
        *,
        limit: int = 5,
        actor_kind: ChannelActorKind | None = None,
    ) -> list[ThreadMessage]:
        """The rows standing before `anchor_id` in the thread, oldest last of them
        first. Neighbours in the conversation, which is what the ledger's order means —
        so the anchor is compared on the same key the rows are sorted by."""
        async with async_session() as session:
            anchor_time = await session.scalar(
                select(ThreadMessage["happened_at"]).where(
                    ThreadMessage["id"] == anchor_id
                )
            )
            if anchor_time is None:
                raise ValueError(f"thread message {anchor_id} does not exist")
            rows = await session.list(
                ThreadMessage,
                limit=limit,
                options=[noload(ThreadMessage["model_messages"])],
                order_bys=[
                    ThreadMessage["happened_at"].desc(),
                    ThreadMessage["id"].desc(),
                ],
                expressions=[
                    in_ledger(thread_id),
                    *(
                        [ThreadMessage["actor_kind"] == actor_kind]
                        if actor_kind
                        else []
                    ),
                    or_(
                        ThreadMessage["happened_at"] < anchor_time,
                        and_(
                            ThreadMessage["happened_at"] == anchor_time,
                            ThreadMessage["id"] < anchor_id,
                        ),
                    ),
                ],
            )
        return list(reversed(rows))

    async def chat_messages_after(
        self,
        thread_id: UUID7,
        anchor_id: UUID7,
        *,
        limit: int = 5,
    ) -> list[ThreadMessage]:
        """The rows standing after `anchor_id` in the thread, oldest first — the mirror
        of `chat_messages_before`, and anchored on the same key."""
        async with async_session() as session:
            anchor_time = await session.scalar(
                select(ThreadMessage["happened_at"]).where(
                    ThreadMessage["id"] == anchor_id
                )
            )
            if anchor_time is None:
                raise ValueError(f"thread message {anchor_id} does not exist")
            rows = await session.list(
                ThreadMessage,
                limit=limit,
                options=[noload(ThreadMessage["model_messages"])],
                order_bys=[ThreadMessage["happened_at"], ThreadMessage["id"]],
                expressions=[
                    in_ledger(thread_id),
                    or_(
                        ThreadMessage["happened_at"] > anchor_time,
                        and_(
                            ThreadMessage["happened_at"] == anchor_time,
                            ThreadMessage["id"] > anchor_id,
                        ),
                    ),
                ],
            )
        return list(rows)

    async def messages_page(
        self,
        thread_id: UUID7,
        cursor: str | None = None,
        *,
        unbound: bool = False,
        limit: int | None = DEFAULT_MESSAGE_PAGE_SIZE,
        query: PagedCriteria[ThreadMessage] | None = None,
    ) -> Page[ThreadMessage]:
        """The rows the thread shows — its own ledger's, and a forked parent's up to
        the cut — a page at a time, newest first by default, continued from an Arcanus
        `cursor`. Ids are uuid7 and a ledger is appended to, so id order is the
        order rows were written in.

        `unbound` keeps to the rows no model message of the thread's own
        conversations was built from or answered with: a fork or teleport notice,
        or a chat room's talk, whose work runs in sub-threads. Everything else is
        read through those model messages, which carry the rows bound to them.
        """
        async with async_session() as session:
            return await self.load_messages_page(
                session, thread_id, cursor, unbound=unbound, limit=limit, query=query
            )

    async def load_messages_page(
        self,
        session: AsyncSession,
        thread_id: UUID7,
        cursor: str | None = None,
        *,
        unbound: bool = False,
        limit: int | None,
        query: PagedCriteria[ThreadMessage] | None = None,
    ) -> Page[ThreadMessage]:
        scope: list[Expression[bool] | ColumnElement[bool]]
        scope = [in_ledger(thread_id)]
        if unbound:
            scope.append(
                ~ThreadMessage["model_messages"].any(
                    ModelMessage["run_id"].in_(own_runs(thread_id))
                )
            )
        if query is None:
            query = PagedCriteria[ThreadMessage].model_validate({"cursor": cursor})
        scope.extend(query.filters)
        bookmark = query.bookmark
        orders = query.orders(Ordering[ThreadMessage])
        rows = await session.list(
            ThreadMessage,
            limit=None if limit is None else limit + 1,
            offset=query.offset if query.cursor is None else None,
            order_bys=orders,
            options=[
                noload(ThreadMessage["model_messages"]),
                joinedload(ThreadMessage["sender"]).noload(UserProfile["user"]),
            ],
            expressions=scope if bookmark is None else [*scope, bookmark],
        )
        total = (
            len(rows)
            if query.cursor is None
            and not query.offset
            and (limit is None or len(rows) <= limit)
            else await session.count(ThreadMessage, expressions=scope)
        )
        items = tuple(rows[:limit])
        return Page(
            items=items,
            total=total,
            next_cursor=query.next_cursor(
                Cursor[ThreadMessage],
                items[-1] if items else None,
                order_bys=orders,
                limit=limit,
            ),
            has_more=len(rows) > len(items),
        )

    async def related_model_messages(
        self,
        thread_message_id: UUID7,
    ) -> list[ModelRequest | ModelResponse]:
        async with async_session() as session:
            message = await session.get(
                ThreadMessage,
                thread_message_id,
                options=[selectinload(ThreadMessage["model_messages"])],
            )
            if message is None:
                return []
            await message.model_messages
        return list(message.model_messages)
