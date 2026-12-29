"""Canonical in-memory manager fakes, plus the real rows a test needs on disk.

`FakeConversationManager` keeps per-address message lists so graph tests run
without a database; `FakeActionManager` records batch lifecycle calls and
returns scriptable batches. Tests of the *real* managers use the actual
classes with the `in_memory_engine` fixture instead — and `a_thread` gives
them the parent row SQLite's foreign keys require.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, patch

import opendal
from arcanus import Relation
from pydantic import UUID7, TypeAdapter
from pydantic_ai import Conversation as PydanticConversation
from pydantic_ai._conversation_marks import mark_stored
from pydantic_ai.messages import ModelMessage
from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import OctomateConfig
from octomate.config.agents import AgentRouteModelName
from octomate.config.habitat import NativeHabitatConfig
from octomate.config.providers import ProvidersConfig
from octomate.database import async_session
from octomate.events import ActionBatchEvent
from octomate.managers.conversation import ConversationManager
from octomate.managers.deferred import DeferredActionManager
from octomate.managers.files import FileManager
from octomate.managers.gateway import OctomateSession
from octomate.managers.habitat import HabitatManager
from octomate.managers.invocation import InvocationManager
from octomate.managers.project import ProjectManager
from octomate.managers.storages import HostStorageManager
from octomate.managers.thread import ThreadManager, message_text_from_segments
from octomate.managers.user import UserManager
from octomate.managers.volumes import VolumeManager
from octomate.managers.workspaces import WorkspaceManager
from octomate.nerve import Nerve
from octomate.providers import ProviderRegistry
from octomate.schemas.conversation import (
    ChannelAddress,
    Conversation,
    ConversationKey,
)
from octomate.schemas.deferred import (
    DeferredActionBatch,
    DeferredApproval,
    DeferredQuestion,
)
from octomate.schemas.events import MessageEvent
from octomate.schemas.messages import ModelRequest, ModelResponse
from octomate.schemas.project import Project
from octomate.schemas.runs import AgentRun
from octomate.schemas.segments import MessageSegment
from octomate.schemas.thread import (
    ChannelActorKind,
    Handoff,
    MessageBinding,
    Thread,
    ThreadCursor,
    ThreadKey,
    ThreadMessage,
)
from octomate.schemas.triage import ResponseTargetMode, SummonDecision
from octomate.schemas.user import User, UserPreferences, UserProfile
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.storage import HostDirectory
from octomate.signals import DeferredActionBatchResponse
from octomate.types.deferred import DeferredBatchStatus, DeferredResponseMode
from octomate.types.permissions import AgentPermissionMode
from octomate.types.volumes import VolumeUsage

history_adapter = TypeAdapter(list[ModelRequest | ModelResponse])


def an_invocation_manager(
    users: UserManager, workspaces: WorkspaceManager
) -> InvocationManager:
    return InvocationManager(
        users=users,
        conversations=FakeConversationManager(),
        habitats=HabitatManager(
            config={"native": NativeHabitatConfig()},
            nerve=Nerve(),
            workspaces=workspaces,
            volumes=workspaces.volumes,
        ),
        providers=ProviderRegistry(ProvidersConfig()),
    )


def a_habitat_manager(workspaces: WorkspaceManager) -> HabitatManager:
    """A native habitat manager preparing runs in `workspaces`."""
    return HabitatManager(
        config={"native": NativeHabitatConfig()},
        nerve=Nerve(),
        workspaces=workspaces,
        volumes=workspaces.volumes,
    )


def a_workspace_manager(
    *,
    projects: ProjectManager | None = None,
    volumes: VolumeManager | None = None,
    root: Path | None = None,
) -> WorkspaceManager:
    """Compose real test services sharing one volume registry and storage manager.

    `root` places a registry made here; one passed in keeps its own.
    """
    if volumes is None:
        volumes = VolumeManager(
            host_storage=HostStorageManager(root=root)
            if root is not None
            else HostStorageManager()
        )
    return WorkspaceManager(
        projects=projects if projects is not None else ProjectManager(volumes=volumes),
        volumes=volumes,
    )


def a_conversation_manager() -> ConversationManager:
    """Give standalone conversation tests their own in-memory file store."""
    return ConversationManager(
        files=FileManager(storage=opendal.AsyncOperator("memory"))
    )


def host_with_conversations(
    conversations: ConversationManager, *, config: OctomateConfig | None = None
) -> Octomate:
    """Use the test's conversation manager throughout host construction."""
    with (
        patch("octomate.base.FileManager", return_value=conversations.files),
        patch("octomate.base.ConversationManager", return_value=conversations),
    ):
        return Octomate(config=config or OctomateConfig())


def a_thread_manager(
    *,
    users: UserManager,
    nerve: Nerve,
    files: FileManager | None = None,
    projects: ProjectManager | None = None,
) -> ThreadManager:
    """Compose a real thread manager with its project registry for ledger tests."""
    if files is None:
        files = FileManager()
    return ThreadManager(
        users=users,
        files=files,
        projects=projects if projects is not None else a_workspace_manager().projects,
        conversations=ConversationManager(files=files),
        deferred_actions=DeferredActionManager(nerve=nerve),
        nerve=nerve,
    )


PROJECT_OWNER_ID = uuid7()


def a_project(
    root: Path,
    *,
    name: str | None = None,
    owner_id: UUID7 = PROJECT_OWNER_ID,
    enabled: bool = True,
) -> Project:
    """An owned project volume, without creating files."""
    volume = Volume(
        owner_id=owner_id, storage=HostDirectory(root.expanduser().absolute())
    )
    return Project(
        owner_id=owner_id,
        volume_id=volume.id,
        volume=Relation(volume),
        name=root.name if name is None else name,
        enabled=enabled,
    )


async def a_registry(*projects: Project) -> ProjectManager:
    """Persist the supplied projects and return their manager."""
    if projects:
        async with async_session() as session:
            if (
                any(project.owner_id == PROJECT_OWNER_ID for project in projects)
                and await session.get(User, PROJECT_OWNER_ID) is None
            ):
                session.add(User(id=PROJECT_OWNER_ID, username="project-owner"))
                await session.flush()
            for project in projects:
                session.add(project)
            await session.commit()
    return ProjectManager(volumes=VolumeManager(host_storage=HostStorageManager()))


async def a_loaded_thread(
    manager: ThreadManager, address_or_key: ChannelAddress | ThreadKey
) -> Thread:
    """The thread this key names, carrying its chat ledger.

    `ensure` does not load one — a room's ledger has no ceiling — so a test that
    asserts on the rows it wrote asks for them, through the reader that says it
    wants the whole thing.
    """
    thread = await manager.ensure(address_or_key)
    loaded = await manager.get(thread.id)
    assert loaded is not None
    return loaded


async def the_sub_thread(chat_room: Thread) -> Thread:
    """The one sub-thread a chat room's single kick opened.

    A kick in a dm or a group chat answers in a thread of its own, so a test that
    wants the conversation the run happened in asks here rather than at the chat
    room, which holds only what everyone saw.
    """
    async with async_session() as session:
        rows = await session.list(
            Thread, expressions=[Thread["parent_thread_id"] == chat_room.id]
        )
    assert len(rows) == 1, f"expected one sub-thread of {chat_room.id}, got {len(rows)}"
    return rows[0]


THREAD_OWNER_ID = uuid7()


async def a_thread(chat_id: str = "chat") -> UUID7:
    """A persisted `threads` row to hang conversations off, idempotent per
    `chat_id`. A conversation's `thread_id` is a real foreign key, so a bare
    `uuid7()` names a parent that does not exist."""
    async with async_session() as session:
        if await session.get(User, THREAD_OWNER_ID) is None:
            session.add(User(id=THREAD_OWNER_ID, username="thread-owner"))
            await session.commit()
    thread = await a_thread_manager(
        files=FileManager(), nerve=Nerve(), users=UserManager()
    ).ensure(
        ThreadKey(channel_tentacle_id="test", chat_type="dm", chat_id=chat_id),
        owner_id=THREAD_OWNER_ID,
    )
    return thread.id


def fixed_session(
    session: OctomateSession,
) -> Callable[[], Awaitable[OctomateSession]]:
    """The resolver an MCP server mounted in-process for one turn closes over:
    every call of it is this session's."""

    async def resolve() -> OctomateSession:
        return session

    return resolve


@dataclass
class FakeConversation(PydanticConversation):
    """In-memory context for graph tests without database persistence."""

    id: UUID7 = field(default_factory=uuid7)
    messages: list[ModelMessage] = field(default_factory=list)
    name: str | None = None
    external_id: str | None = None
    transcript_file_id: UUID7 | None = None
    thread_id: UUID7 | None = None
    subagent_id: str = ""
    parent_conversation_id: UUID7 | None = None
    agent_tentacle_id: str = ""
    runs: list[AgentRun] = field(default_factory=list)
    model: AgentRouteModelName | None = None
    permission_mode: AgentPermissionMode | None = None
    effort: str | None = None
    allowed_tools: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.conversation_id = str(self.id)

    @property
    def key(self) -> ConversationKey:
        assert self.thread_id is not None
        return ConversationKey(self.thread_id, self.agent_tentacle_id, self.subagent_id)


@dataclass
class FakeConversationManager(ConversationManager):
    files: FileManager = field(default_factory=FileManager, kw_only=True)
    fork: AsyncMock = field(default_factory=lambda: AsyncMock(return_value=None))
    store: dict[tuple[UUID7, str | None, str], FakeConversation] = field(
        default_factory=dict
    )
    ensured: list[tuple[UUID7, str | None]] = field(default_factory=list)
    runs: list[tuple[FakeConversation, str, list[ModelMessage]]] = field(
        default_factory=list
    )
    parent_links: list[tuple[str, str | None, str | None]] = field(default_factory=list)

    async def latest_model(self, conversation_id: UUID7) -> str | None:
        conversation = await self.get(conversation_id)
        return next(
            (
                run.model_name
                for run in reversed(conversation.runs[:])
                if run.model_name
            ),
            None,
        )

    async def latest_context_window(self, conversation_id: UUID7) -> int | None:
        conversation = await self.get(conversation_id)
        return conversation.runs[-1].context_window if conversation.runs else None

    async def latest_cwd(self, conversation_id: UUID7) -> Path | None:
        conversation = await self.get(conversation_id)
        return conversation.runs[-1].cwd if conversation.runs else None

    async def ensure(
        self,
        thread_id: UUID7,
        *,
        agent_tentacle_id: str | None = None,
        subagent_id: str = "",
        model: AgentRouteModelName | None = None,
        name: str | None = None,
        parent_conversation_id: UUID7 | None = None,
        with_runs: bool = True,
        with_run_messages: bool = True,
        native: bool = False,
    ) -> Conversation:
        self.ensured.append((thread_id, agent_tentacle_id))
        store_key = (thread_id, agent_tentacle_id, subagent_id)
        conversation = self.store.get(store_key)
        if conversation is None:
            conversation = FakeConversation(
                thread_id=thread_id,
                subagent_id=subagent_id,
                model=model,
                parent_conversation_id=parent_conversation_id,
                agent_tentacle_id=agent_tentacle_id or "",
            )
            self.store[store_key] = conversation
        if name and not conversation.name:
            conversation.name = name.strip() or None
        if not conversation.agent_tentacle_id:
            conversation.agent_tentacle_id = agent_tentacle_id or ""
        if conversation.thread_id is None:
            conversation.thread_id = thread_id
        return cast(Conversation, conversation)

    async def get(
        self,
        conversation_id: UUID7,
        *,
        with_runs: bool = True,
        with_messages: bool = False,
    ) -> Conversation:
        for conversation in self.store.values():
            if conversation.id == conversation_id:
                return cast(Conversation, conversation)
        raise ValueError(f"unknown conversation {conversation_id}")

    async def history(
        self, conversation_id: UUID7, *, limit: int | None = None
    ) -> list[ModelRequest | ModelResponse]:
        messages = (await self.get(conversation_id)).messages
        selected = messages if limit is None else messages[-limit:] if limit else []
        return history_adapter.validate_python([vars(message) for message in selected])

    async def has_history(self, conversation_id: UUID7) -> bool:
        return bool((await self.get(conversation_id)).messages)

    async def set_external_id(
        self,
        conversation: Conversation,
        external_id: str,
    ) -> None:
        for key, stored in self.store.items():
            if stored.id == conversation.id:
                self.store[key] = replace(
                    stored,
                    external_id=external_id,
                    transcript_file_id=(
                        stored.transcript_file_id
                        if stored.external_id == external_id
                        else None
                    ),
                )
                return
        raise ValueError(f"unknown conversation {conversation.id}")

    async def link_parent_run(
        self,
        run_id: str,
        *,
        parent_run_id: str | None,
        parent_tool_call_id: str | None,
    ) -> None:
        self.parent_links.append((run_id, parent_run_id, parent_tool_call_id))

    async def subagents(
        self, parent_conversation_id: UUID7, *, with_run_messages: bool = True
    ) -> list[Conversation]:
        return [
            cast(Conversation, conversation)
            for conversation in self.store.values()
            if conversation.parent_conversation_id == parent_conversation_id
            and conversation.subagent_id
        ]

    async def thread_id(self, conversation_id: UUID7) -> UUID7 | None:
        for conversation in self.store.values():
            if conversation.id == conversation_id:
                return conversation.thread_id
        return None

    async def record_agent_run(
        self,
        conversation: Conversation,
        run_id: str,
        messages: Sequence[ModelMessage],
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
        fake = cast(FakeConversation, conversation)
        self.runs.append((fake, f"{name}:{run_id}", list(messages)))
        fake.runs.append(
            AgentRun(
                id=run_id,
                conversation_id=fake.id,
                name=name,
                cwd=cwd,
                model_name=model_name,
                context_window=context_window,
                context_used=context_used,
                permission_mode=permission_mode,
                native_session_id=external_id,
                native_turn_id=native_turn_id,
                parent_run_id=parent_run_id,
                parent_tool_call_id=parent_tool_call_id,
            )
        )
        fake.messages.extend(messages)
        if external_id is not None:
            fake.external_id = external_id
        return None

    async def record_conversation(
        self, conversation: PydanticConversation
    ) -> list[ModelRequest | ModelResponse]:
        fake = next(
            item
            for item in self.store.values()
            if str(item.id) == conversation.conversation_id
        )
        pending = conversation.messages[len(fake.messages) :]
        rows: list[ModelRequest | ModelResponse] = []
        if pending:
            run_id = pending[0].run_id
            assert run_id is not None
            await self.record_agent_run(await self.get(fake.id), run_id, pending)
            rows = fake.runs[-1].messages.bless([vars(message) for message in pending])
        fake.usage = conversation.usage
        fake.deferred_tool_requests = conversation.deferred_tool_requests
        fake.revision = conversation.revision = str(uuid7())
        mark_stored(fake, fake.messages)
        mark_stored(conversation, conversation.messages)
        return rows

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
        for index, (conversation, label, messages) in enumerate(self.runs):
            if label.endswith(f":{run_id}"):
                self.runs[index] = (conversation, f"{name}:{run_id}", messages)
                run = next(run for run in conversation.runs if run.id == run_id)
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
                return
        raise ValueError(f"unknown run {run_id}")

    async def grant_session_tool(
        self,
        conversation: Conversation,
        tool_name: str,
    ) -> None:
        fake = cast(FakeConversation, conversation)
        if tool_name not in fake.allowed_tools:
            fake.allowed_tools.append(tool_name)

    async def drop_trailing_deferral(
        self,
        conversation: Conversation,
    ) -> None:
        return None


class FakeUserManager(UserManager):
    """In-memory profile store, keyed like the real lookup, so graph tests
    resolve channel identities without a database."""

    def __init__(self) -> None:
        super().__init__()
        self.profiles: dict[tuple[str, str], UserProfile] = {}

    async def saved_preferences(self, user_id: UUID7 | None) -> UserPreferences:
        return {}

    async def profile(
        self, channel_tentacle_id: str, channel_user_id: str
    ) -> UserProfile | None:
        return self.profiles.get((channel_tentacle_id, channel_user_id))

    async def linked_profiles(self, profile: UserProfile) -> list[UserProfile]:
        return [
            linked
            for linked in self.profiles.values()
            if profile.user_id is not None
            and linked.user_id == profile.user_id
            and linked.channel_tentacle_id != profile.channel_tentacle_id
        ]


@dataclass
class FakeThreadManager(ThreadManager):
    files: FileManager = field(default_factory=FileManager)
    users: UserManager = field(default_factory=FakeUserManager)
    nerve: Nerve = field(default_factory=Nerve)
    projects: ProjectManager = field(
        default_factory=lambda: a_workspace_manager().projects
    )
    threads_by_key: dict[ThreadKey, Thread] = field(default_factory=dict)
    cursors: dict[UUID7, ThreadCursor] = field(default_factory=dict)
    # Kept apart from `threads_by_key`: a sub-thread shares its chat room's key,
    # and nothing ever looks one up by address.
    sub_threads: list[Thread] = field(default_factory=list)
    handoffs: list[Handoff] = field(default_factory=list)
    outbounds: list[ThreadMessage] = field(default_factory=list)
    assistant_reply_bindings: list[tuple[list[UUID7], str]] = field(
        default_factory=list
    )

    def __post_init__(self) -> None:
        self.conversations = ConversationManager(files=self.files)
        self.deferred_actions = DeferredActionManager(nerve=self.nerve)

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
        if additional_projects or worktree or new:
            raise NotImplementedError(
                "FakeThreadManager does not create explicit project selections, worktrees or fresh tasks"
            )
        key = (
            ThreadKey.model_validate(address_or_key)
            if isinstance(address_or_key, ChannelAddress)
            else address_or_key
        )
        thread = self.threads_by_key.get(key)
        if thread is None:
            thread = Thread(
                id=uuid7(),
                channel_tentacle_id=key.channel_tentacle_id,
                chat_type=key.chat_type,
                chat_id=key.chat_id,
                channel_thread_id=key.channel_thread_id,
                kind="native_thread" if native else key.chat_type,
                # As the real manager does: a thread being created takes the
                # project, one that already exists keeps what it started with.
                entry_message_id=entry_message_id,
                project_id=project.id if project is not None else None,
                project=Relation(project),
            )
            self.threads_by_key[key] = thread
        if thread.owner_id is None:
            thread.owner_id = owner_id
        if title is not None:
            thread.title = title
        return thread

    async def open_sub_thread(
        self,
        parent: Thread,
        *,
        owner_id: UUID7 | None = None,
        entry_message_id: UUID7 | None = None,
    ) -> Thread:
        key = parent.key
        thread = Thread(
            id=uuid7(),
            channel_tentacle_id=key.channel_tentacle_id,
            chat_type=key.chat_type,
            chat_id=key.chat_id,
            channel_thread_id=key.channel_thread_id,
            kind=key.chat_type,
            parent_thread_id=parent.id,
            entry_message_id=entry_message_id,
            owner_id=owner_id,
            project=Relation(None),
        )
        self.sub_threads.append(thread)
        return thread

    async def get(
        self,
        thread_id: UUID7 | ThreadKey,
        *,
        with_messages: bool = True,
        user_id: UUID7 | None = None,
    ) -> Thread | None:
        if user_id is not None:
            raise NotImplementedError(
                "FakeThreadManager does not query ledger participation"
            )
        if isinstance(thread_id, ThreadKey):
            return self.threads_by_key.get(thread_id)
        return next(
            (
                one
                for one in (*self.threads_by_key.values(), *self.sub_threads)
                if one.id == thread_id
            ),
            None,
        )

    async def rename(self, thread: Thread, title: str | None) -> Thread:
        if title is not None:
            thread.title = title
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
            id=uuid7(),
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
        thread.handoffs.append(handoff)
        self.handoffs.append(handoff)
        return handoff

    async def record_inbounds(
        self,
        events: list[MessageEvent],
        *,
        actor_kind: ChannelActorKind = "human",
        agent_tentacle_id: str | None = None,
        happened_at: datetime | None = None,
    ) -> list[ThreadMessage]:
        result: list[ThreadMessage] = []
        for event in events:
            thread = await self.ensure(
                ThreadKey(
                    channel_tentacle_id=event.tentacle_id,
                    chat_type=event.chat_type,
                    chat_id=event.chat_id,
                    channel_thread_id=event.channel_thread_id,
                ),
                owner_id=event.sender.user_id if event.chat_type == "dm" else None,
            )
            messages: list[ThreadMessage] = list(thread.messages)
            existing = next(
                (
                    message
                    for message in messages
                    if event.message_id
                    and message.platform_message_id == event.message_id
                    and message.direction == "inbound"
                ),
                None,
            )
            if existing is not None:
                result.append(existing)
                continue
            message = ThreadMessage(
                thread_id=thread.id,
                platform_message_id=event.message_id or None,
                reply_id=event.reply_id,
                direction="inbound",
                actor_kind=actor_kind,
                agent_tentacle_id=agent_tentacle_id,
                user_id=event.user_id,
                sender_id=event.sender.id,
                sender=Relation(event.sender),
                segments=event.segments,
                raw=event.raw,
                message_text=message_text_from_segments(event.segments),
                happened_at=happened_at or datetime.now(UTC),
            )
            thread.messages.extend([message])
            result.append(message)
        return result

    async def pending_prompt_messages(
        self,
        thread: Thread,
        active_agent_id: str,
        *,
        trigger_message_id: UUID7 | None = None,
        trigger_only: bool = False,
    ) -> list[ThreadMessage]:
        fresh = await self.ensure(thread.key)
        cursor = self.cursors.get(fresh.id)
        if trigger_only and trigger_message_id is None:
            raise ValueError("A trigger-only read requires a trigger message")
        if trigger_message_id is None:
            if cursor is None or cursor.target is None:
                return []
            trigger_message_id = cursor.target
        position = cursor.position if cursor is not None else None
        return [
            message
            for message in fresh.messages
            if message.kind == "message"
            and message.id <= trigger_message_id
            and (not trigger_only or message.id == trigger_message_id)
            and (trigger_only or position is None or message.id > position)
            and (
                message.actor_kind != "agent"
                or message.agent_tentacle_id != active_agent_id
            )
        ]

    async def advance_cursor(
        self,
        thread: Thread,
        *,
        position: UUID7 | None = None,
        target: UUID7 | None = None,
    ) -> None:
        if position is None and target is None:
            raise ValueError("A cursor advance requires a position or target")
        thread_id = thread.parent_thread_id or thread.id
        cursor = self.cursors.setdefault(thread_id, ThreadCursor(thread_id=thread_id))
        if position is not None and (
            cursor.position is None or position > cursor.position
        ):
            cursor.position = position
        if target is not None and (cursor.target is None or target > cursor.target):
            cursor.target = target

    async def chat_messages_before(
        self,
        thread_id: UUID7,
        anchor_id: UUID7,
        *,
        limit: int = 5,
        actor_kind: ChannelActorKind | None = None,
    ) -> list[ThreadMessage]:
        thread = await self.get(thread_id)
        if thread is None:
            raise ValueError("Unknown thread")
        messages: list[ThreadMessage] = [
            message
            for message in thread.messages
            if message.id < anchor_id
            and (actor_kind is None or message.actor_kind == actor_kind)
        ]
        return messages[-limit:] if limit else []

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
    ) -> ThreadMessage:
        if isinstance(thread_or_address, Thread):
            thread = thread_or_address
        else:
            thread = await self.ensure(
                thread_or_address,
                owner_id=owner_id if thread_or_address.chat_type == "dm" else None,
            )
        message = ThreadMessage(
            id=uuid7(),
            thread_id=thread.id,
            platform_message_id=platform_message_id,
            reply_id=reply_id,
            # As the real manager does: a row is never undated, because the ledger
            # orders on this.
            happened_at=happened_at or datetime.now(UTC),
            direction="outbound",
            actor_kind=actor_kind,
            user_id="",
            agent_tentacle_id=agent_tentacle_id,
            # In-memory fake: a synthetic row id plus the value pre-loaded into
            # the relation, so readers see the profile without a database.
            sender_id=uuid7(),
            sender=Relation(sender),
            segments=segments,
            message_text=message_text or message_text_from_segments(segments),
            raw=raw,
        )
        # Arcanus's union collection treats a single model as an iterable.
        thread.messages.extend([message])
        self.outbounds.append(message)
        return message

    async def mark_presented(
        self, message_id: UUID7, platform_message_id: str | None
    ) -> None:
        if platform_message_id is None:
            return
        message = next((one for one in self.outbounds if one.id == message_id), None)
        if message is None:
            raise ValueError(f"thread message {message_id} does not exist")
        message.platform_message_id = platform_message_id

    async def bind_assistant_replies(
        self,
        thread_message_ids: list[UUID7],
        *,
        run_id: str,
    ) -> list[MessageBinding]:
        self.assistant_reply_bindings.append((list(thread_message_ids), run_id))
        return []


@dataclass
class CreateBatchCall:
    conversation: Conversation
    agent_tentacle_id: str
    run_name: str | None
    source_address: ChannelAddress
    target_address: ChannelAddress
    target_mode: ResponseTargetMode
    decision: SummonDecision | None
    requests: DeferredToolRequests
    response_mode: DeferredResponseMode
    batch_id: UUID7


# Where a batch built outside `create_batch` was asked, and is answered.
BATCH_ADDRESS = ChannelAddress(
    channel_tentacle_id="im", chat_type="dm", chat_id="alice", user_id="alice"
)


@dataclass
class FakePresentedBatch:
    """What `create_batch` hands back: the persisted actions to present."""

    id: UUID7 = field(default_factory=uuid7)
    source_address: ChannelAddress = BATCH_ADDRESS
    target_address: ChannelAddress = BATCH_ADDRESS
    questions: list[DeferredQuestion] = field(default_factory=list)
    approvals: list[DeferredApproval] = field(default_factory=list)
    response_mode: DeferredResponseMode = "resume"
    agent_tentacle_id: str = "inkling"


@dataclass
class FakeDeferredBatch:
    """What `resolve_batch`/`get_batch` hand back: a resumable batch."""

    source_address: ChannelAddress
    target_address: ChannelAddress
    requests: DeferredToolRequests
    deferred_results: DeferredToolResults
    # The conversation the suspended run was in — which names the thread it ran
    # in, and so the sub-thread a chat room's kick opened.
    conversation_id: UUID7 = field(default_factory=uuid7)
    id: UUID7 = field(default_factory=uuid7)
    agent_tentacle_id: str = "inkling"
    run_name: str | None = "react"
    target_mode: ResponseTargetMode = "main"
    decision: SummonDecision | None = None
    status: DeferredBatchStatus = "resolved"
    response_mode: DeferredResponseMode = "resume"
    completed: bool = True

    def build_results(self) -> DeferredToolResults:
        return self.deferred_results


@dataclass
class FakeActionManager:
    batch: FakeDeferredBatch | None = None
    presented_batch: FakePresentedBatch | None = None
    create_calls: list[CreateBatchCall] = field(default_factory=list)
    presented: list[tuple[UUID7, str | None]] = field(default_factory=list)
    marked: list[tuple[UUID7, DeferredBatchStatus, bool]] = field(default_factory=list)

    async def create_batch(
        self,
        *,
        conversation: Conversation,
        agent_tentacle_id: str,
        run_name: str | None,
        source_address: ChannelAddress,
        target_address: ChannelAddress,
        target_mode: ResponseTargetMode,
        decision: SummonDecision | None,
        requests: DeferredToolRequests,
        response_mode: DeferredResponseMode,
        batch_id: UUID7 | None = None,
    ) -> FakePresentedBatch:
        batch = self.presented_batch or FakePresentedBatch()
        batch.response_mode = response_mode
        batch.agent_tentacle_id = agent_tentacle_id
        batch.source_address = source_address
        batch.target_address = target_address
        if batch_id is not None:
            batch.id = batch_id
        self.create_calls.append(
            CreateBatchCall(
                conversation=conversation,
                agent_tentacle_id=agent_tentacle_id,
                run_name=run_name,
                source_address=source_address,
                target_address=target_address,
                target_mode=target_mode,
                decision=decision,
                requests=requests,
                response_mode=response_mode,
                batch_id=batch.id,
            )
        )
        return batch

    async def mark_action_presented(
        self,
        action_id: UUID7,
        platform_message_id: str | None,
    ) -> None:
        self.presented.append((action_id, platform_message_id))

    async def resolve_batch(
        self,
        awake: DeferredActionBatchResponse,
    ) -> FakeDeferredBatch:
        if self.batch is None:
            raise ValueError(f"unknown deferred action batch {awake.batch_id}")
        return self.batch

    async def get_batch(self, batch_id: UUID7) -> FakeDeferredBatch:
        if self.batch is None:
            raise ValueError(f"unknown deferred action batch {batch_id}")
        return self.batch

    async def mark_batch(
        self,
        batch_id: UUID7,
        status: DeferredBatchStatus,
        *,
        completed: bool = False,
    ) -> None:
        self.marked.append((batch_id, status, completed))


class FakeVolumeManager(VolumeManager):
    """Volume records for graph tests without database persistence."""

    def __init__(self, root: Path | None = None) -> None:
        super().__init__(
            host_storage=HostStorageManager(root=root)
            if root is not None
            else HostStorageManager()
        )
        self.store: dict[tuple[UUID7, UUID7], Volume] = {}
        self.slots: dict[tuple[UUID7, VolumeUsage], Volume] = {}

    async def slot(self, owner_id: UUID7, usage: VolumeUsage) -> Volume:
        if (owner_id, usage) not in self.slots:
            self.slots[owner_id, usage] = Volume(
                storage=self.host_storage.get(self.host_storage.slot(owner_id, usage)),
                usage=usage,
                owner_id=owner_id,
            )
        return self.slots[owner_id, usage]

    async def tree(self, owner_id: UUID7, thread_id: UUID7) -> Volume:
        key = (owner_id, thread_id)
        if key not in self.store:
            volume_id = uuid7()
            self.store[key] = Volume(
                id=volume_id,
                storage=self.host_storage.get(
                    self.host_storage.volumes_dir
                    / str(owner_id)
                    / "tree"
                    / str(volume_id)
                ),
                usage="tree",
                owner_id=owner_id,
                thread_id=thread_id,
                ephemeral=True,
            )
        return self.store[key]


class RecordingWorkspaceManager(WorkspaceManager):
    """A workspace manager using in-memory volume records for graph tests."""

    def __init__(self) -> None:
        volumes = FakeVolumeManager()
        super().__init__(projects=ProjectManager(volumes=volumes), volumes=volumes)


@dataclass
class RecordingSuspender:
    """A `DeferredSuspender` that keeps what it was handed and presents nothing. A
    live run that pauses on it gets the event of `batch` for the run's stream."""

    batch: FakePresentedBatch = field(default_factory=FakePresentedBatch)
    # The agent whose run pauses here, as the graph's suspender records it.
    agent_tentacle_id: str = "inkling"
    suspended: list[DeferredToolRequests] = field(default_factory=list)
    paused: list[DeferredToolRequests] = field(default_factory=list)
    # Set once a live run has paused, so a test can answer it.
    put_up: asyncio.Event = field(default_factory=asyncio.Event)

    async def suspend(self, requests: DeferredToolRequests) -> ActionBatchEvent | None:
        self.suspended.append(requests)
        return None

    async def pause(
        self, requests: DeferredToolRequests, *, batch_id: UUID7
    ) -> ActionBatchEvent:
        self.paused.append(requests)
        self.batch.id = batch_id
        self.batch.response_mode = "live"
        self.batch.agent_tentacle_id = self.agent_tentacle_id
        self.put_up.set()
        return ActionBatchEvent.from_batch(cast(DeferredActionBatch, self.batch))

    async def request(self, requests: DeferredToolRequests) -> ActionBatchEvent:
        raise AssertionError("this suspender expects blocking requests")
