"""The agent tentacle base: pydantic-ai-style run entrypoints, subagent runs, and
the session bookkeeping every runtime shares."""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import (
    AsyncExitStack,
    aclosing,
    asynccontextmanager,
    suppress,
)
from functools import cached_property
from io import BytesIO
from pathlib import Path, PurePosixPath
from types import MappingProxyType, TracebackType
from typing import TYPE_CHECKING, ClassVar, Self, Unpack, overload

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from octomate_protocol.stream import TranscriptKept, TranscriptOffsets
from opentelemetry import trace
from pydantic import UUID7
from pydantic_ai import (
    AgentCapability,
    AgentModelSettings,
    AgentNativeTool,
    AgentRunResult,
    AgentSpec,
    ToolDenied,
    UsageLimits,
)
from pydantic_ai._utils import now_utc
from pydantic_ai.agent.abstract import (
    AgentInstructions,
    AgentMetadata,
    EventStreamHandler,
    RunOutputDataT,
)
from pydantic_ai.messages import UserContent
from pydantic_ai.models import KnownModelName, Model
from pydantic_ai.output import OutputSpec
from pydantic_ai.tools import DeferredToolResults
from pydantic_ai.toolsets import AbstractToolset
from starlette.datastructures import Headers
from yarl import URL

from octomate.config.agents import AgentConfig, AgentRouteModelName
from octomate.config.habitat import HabitatMode
from octomate.database import async_session
from octomate.events import RunErrorEvent
from octomate.fibers import MemoryFiber
from octomate.habitat import Habitat, HabitatError
from octomate.managers.conversation import ConversationNotFound
from octomate.managers.files import FileOffsetConflict
from octomate.managers.habitat import HabitatManager
from octomate.managers.invocation import Interruption, Invocation, RunInterrupted
from octomate.nerve import AgentTopic, ChannelTopic, Impulse, Nerves, ThreadTopic
from octomate.schemas.agent import AgentInfo
from octomate.schemas.auth import ApiKey, RuntimeApiKey
from octomate.schemas.commands import (
    CommandCatalog,
    CommandContext,
    CommandDescriptor,
    CommandError,
    CommandIntent,
    CommandOutcome,
    CommandOutcomeEvent,
)
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.mcp import NativeAppCall
from octomate.schemas.model import ModelMeta
from octomate.schemas.project import Project
from octomate.schemas.runs import ExternalAgentRun
from octomate.schemas.thread import Thread, ThreadKey
from octomate.schemas.triage import AgentRoute
from octomate.schemas.user import AgentPreferences, UserProfile
from octomate.signals import (
    AsleepSignal,
    AwakeSignal,
    CommandSignal,
    ContinueSignal,
    DeferredActionBatchResponse,
    DrivenAwakeSignal,
    DrivenGatewaySignal,
    NativeAwakeSignal,
    NativeGatewaySignal,
    Signal,
    StillAwake,
    SummonSignal,
)
from octomate.tentacles.base import Tentacle
from octomate.tentacles.stream import ReactEventStream, ReactStreamEvent
from octomate.types.json import JsonObject
from octomate.types.permissions import PermissionMode
from octomate.utils import complete_on_cancel

if TYPE_CHECKING:
    from octomate.base import Managers, Octomate
    from octomate.managers.artifacts import ArtifactManager
    from octomate.managers.auth import AuthManager
    from octomate.managers.commands import CommandManager
    from octomate.managers.conversation import ConversationManager
    from octomate.managers.deferred import DeferredActionManager
    from octomate.managers.files import FileManager
    from octomate.managers.gateway import GatewayManager
    from octomate.managers.invocation import InvocationManager
    from octomate.managers.mcp import McpManager
    from octomate.managers.oauth import OAuthManager
    from octomate.managers.project import ProjectManager
    from octomate.managers.skills import SkillManager
    from octomate.managers.thread import ThreadManager
    from octomate.managers.user import UserManager
    from octomate.managers.volumes import VolumeManager
    from octomate.managers.workspaces import WorkspaceManager
    from octomate.mcp.base import KnownBearers
    from octomate.providers import ProviderRegistry
    from octomate.reflex.state import ReflexGraphResult
    from octomate.tentacles.channel import ChannelOutput
    from octomate.tentacles.deferred import DeferredSuspender

type AgentSpecInput = JsonObject | AgentSpec


class AgentInk:
    """Runtime session operations, independent of conversation persistence."""

    supports_session_fork: ClassVar[bool] = True  # Independent history forks.

    async def fork_session(
        self,
        session_id: str | None,
        *,
        cwd: Path | PurePosixPath,
        habitat: Habitat,
        home: Path | PurePosixPath | None = None,
        env: dict[str, str] | None = None,
    ) -> str | None:
        """Octomate-owned history needs no external session copy."""
        if not self.supports_session_fork:
            raise NotImplementedError("This runtime does not support session forking")
        if session_id is not None:
            raise ValueError("This agent cannot have an external session id")
        return None

    async def relocate_session(
        self,
        session_id: str | None,
        *,
        cwd: Path | PurePosixPath,
        habitat: Habitat,
    ) -> None:
        """Move workspace-indexed history; runtimes with global IDs need no move."""


# The tentacle's output type is whatever its builder's agent produces (a deferring
# agent includes DeferredToolRequests in it); run-level output_type overrides are
# generic over RunOutputDataT, mirroring pydantic-ai's own run signatures.
class AgentTentacle[AgentOutputT, AgentDepsT](Tentacle, ABC):
    """Base class for Octomate agents wrapping pydantic-ai run entrypoints."""

    habitable: ClassVar[tuple[HabitatMode, ...]] = ("native",)
    requires_os_sandbox: ClassVar[bool] = False  # Nested sandbox when hosted.
    requires_publishing: ClassVar[bool] = False  # Hosted control port.
    # Whether the agent keeps a live in-process run that can park on a human
    # deferral (approval/question) and resume by delivering the response to its
    # waiter, instead of resuming durably through the triage graph. In-process
    # agents populate `pending` (batch id -> waiter); the rest never touch it.
    in_process: ClassVar[bool] = False
    # Browser-loadable brand mark, replaceable by the deployment's agent config.
    default_icon_url: ClassVar[URL | None] = None

    resources: AsyncExitStack  # Closed after the receiver and active reflexes.
    signals: MemoryFiber[Signal] | None = None
    sensing_task: asyncio.Task[None] | None = None
    closing: bool = False
    reflexes: dict[
        ThreadKey, dict[asyncio.Task[ReflexGraphResult | None], Interruption]
    ]  # Owned execution tasks and their stop controls.

    ink: AgentInk  # Runtime operations, including a no-op adapter for Octomate history.
    nerves: Nerves
    commands: CommandManager
    providers: ProviderRegistry
    invocations: InvocationManager
    habitats: dict[str, HabitatManager]
    projects: ProjectManager
    threads: ThreadManager
    files: FileManager
    conversations: ConversationManager
    deferred_actions: DeferredActionManager
    workspaces: WorkspaceManager
    volumes: VolumeManager
    users: UserManager
    auth: AuthManager | None
    oauth: OAuthManager
    bearers: KnownBearers
    mcp: McpManager
    gateway: GatewayManager
    skills: SkillManager
    artifacts: ArtifactManager
    config: AgentConfig

    # Capability blurb the triage agent reads when routing to a reception agent.
    # Subclasses refine this default; overridable at init.
    description: str = "General-purpose agent for handling user requests."

    # Model metadata supplied by the runtime.
    model_meta: Mapping[AgentRouteModelName, ModelMeta] = MappingProxyType({})

    pendings: dict[UUID7, asyncio.Future[DeferredActionBatchResponse]]

    permission_modes: tuple[PermissionMode, ...] = ()
    default_permission_mode: str | None

    models: dict[AgentRouteModelName, Model | str]

    def __init__(
        self,
        id: str,
        octomate: Octomate,
        *,
        config: AgentConfig,
        **managers: Unpack[Managers],
    ) -> None:
        super().__init__(id=id, octomate=octomate)
        self.resources = AsyncExitStack()
        self.reflexes = {}
        self.nerves = managers["nerves"]
        self.commands = managers["commands"]
        self.providers = managers["providers"]
        self.invocations = managers["invocations"]
        self.habitats = managers["habitats"]
        self.projects = managers["projects"]
        self.threads = managers["threads"]
        self.files = managers["files"]
        self.conversations = managers["conversations"]
        self.deferred_actions = managers["deferred_actions"]
        self.workspaces = managers["workspaces"]
        self.volumes = managers["volumes"]
        self.users = managers["users"]
        self.auth = managers["auth"]
        self.oauth = managers["oauth"]
        self.bearers = managers["bearers"]
        self.mcp = managers["mcp"]
        self.gateway = managers["gateway"]
        self.skills = managers["skills"]
        self.artifacts = managers["artifacts"]
        self.config = config
        self.default_permission_mode = config.permission_mode
        if self.permission_modes:
            self.check_permission_mode(self.default_permission_mode)

    def routers(self) -> tuple[APIRouter, ...]:
        return self.hook_router, self.transcript_router

    async def authorize_native_session(
        self, session_id: str, sender: UserProfile, *, cwd: str = ""
    ) -> None:
        """Authorize native hooks and streams before they alter session state."""
        if sender.user_id is None:
            raise HTTPException(403, "Native sessions require a registered owner")
        project = (
            await self.projects.resolve(sender.user_id, Path(cwd)) if cwd else None
        )
        try:
            await self.threads.ensure(
                ThreadKey(
                    channel_tentacle_id=self.id,
                    chat_type="thread",
                    chat_id=session_id,
                ),
                project=project,
                native=True,
                owner_id=sender.user_id,
            )
        except PermissionError:
            raise HTTPException(403, "Native session belongs to another user") from None

    @cached_property
    def hook_router(self) -> APIRouter:
        """Harness-specific hook routes; empty for agents without hook endpoints."""
        return APIRouter(tags=[self.id])

    @cached_property
    def transcript_router(self) -> APIRouter:
        """Transcript transfers bound to this agent's conversations and storage."""
        # Hook dependencies import the application, which imports this base class.
        from octomate.tentacles.hooks import verify_hook_key

        router = APIRouter(prefix=f"/hooks/{self.id}/transcripts", tags=[self.id])

        async def active_conversation(
            conversation_id: UUID7,
            # FastAPI binds these router-local dependencies when registering the routes.
            key: ApiKey = Depends(verify_hook_key),  # noqa: B008
        ) -> Conversation:
            if not any(
                manager.residenced(key.user_id, conversation_id)
                for manager in self.habitats.values()
            ):
                raise HTTPException(
                    404, "No active habitat invocation on that conversation"
                )
            conversation = await self.conversations.get(
                conversation_id, with_runs=False
            )
            if conversation.agent_tentacle_id != self.id:
                raise HTTPException(404, "Conversation belongs to another agent")
            return conversation

        @router.get("/{conversation_id}", response_class=Response)
        async def download_transcript(
            conversation_id: UUID7,
            key: ApiKey = Depends(verify_hook_key),  # noqa: B008
        ) -> Response:
            """Serve the authenticated owner's retained JSONL for this conversation."""
            try:
                conversation = await self.conversations.get(
                    conversation_id, with_runs=False
                )
                if (
                    conversation.agent_tentacle_id != self.id
                    or conversation.transcript_file_id is None
                ):
                    raise HTTPException(404, "No such transcript")
                data = await self.files.read(
                    conversation.transcript_file_id, owner_id=key.user_id
                )
            except (ConversationNotFound, FileNotFoundError):
                raise HTTPException(404, "No such transcript") from None
            return Response(data, media_type="application/jsonl")

        @router.post("/{conversation_id}/offsets")
        async def transcript_offsets(
            subagent_ids: list[str],
            conversation: Conversation = Depends(active_conversation),  # noqa: B008
            key: ApiKey = Depends(verify_hook_key),  # noqa: B008
        ) -> TranscriptOffsets:
            """Where each of the conversation's transcripts resumes. A subagent named
            for the first time gets its conversation here, and starts at zero."""
            offsets = await self.conversations.transcript_offsets(
                conversation, owner_id=key.user_id, provider=self.files.provider
            )
            async with asyncio.TaskGroup() as tasks:
                children = {
                    name: tasks.create_task(
                        self.conversations.ensure(
                            conversation.thread_id,
                            agent_tentacle_id=self.id,
                            subagent_id=name,
                            parent_conversation_id=conversation.id,
                            with_runs=False,
                        )
                    )
                    for name in set(subagent_ids).difference(offsets.subagents.values())
                }
            for name, child in children.items():
                offsets.subagents[child.result().id] = name
                offsets.offsets[child.result().id] = 0
            return offsets

        @router.post(
            "/{conversation_id}",
            response_model=TranscriptKept,
            responses={409: {"model": TranscriptKept}},
        )
        async def upload_transcript(
            offset: int,
            transcript_id: UUID7,
            request: Request,
            conversation: Conversation = Depends(active_conversation),  # noqa: B008
            key: ApiKey = Depends(verify_hook_key),  # noqa: B008
        ) -> TranscriptKept | JSONResponse:
            """Append complete transcript lines for the owner's active habitat invocation.

            `transcript_id` names the conversation whose file this is: the invocation's
            own, or one of its subagents'. The bytes must continue from `offset`, and
            the harness's transcript contents are stored unchanged.
            """
            if transcript_id != conversation.id:
                children = await self.conversations.subagents(conversation.id)
                child = next(
                    (
                        child
                        for child in children
                        if child.id == transcript_id
                        and child.agent_tentacle_id == self.id
                    ),
                    None,
                )
                if child is None:
                    raise HTTPException(404, "No such subagent transcript")
                conversation = child
            data = await request.body()
            if not data.endswith(b"\n"):
                raise HTTPException(422, "A transcript upload ends at a line break")
            try:
                stored = await self.conversations.store_transcript(
                    UploadFile(
                        BytesIO(data),
                        filename=f"{conversation.external_id or conversation.id}.jsonl",
                        headers=Headers({"content-type": "application/jsonl"}),
                    ),
                    offset,
                    conversation=conversation,
                    owner_id=key.user_id,
                )
            except FileOffsetConflict as error:
                return JSONResponse(
                    TranscriptKept(size=error.size).model_dump(), status_code=409
                )
            return TranscriptKept(size=stored.size)

        return router

    async def runtime_api_key(self, user_id: UUID7 | None) -> RuntimeApiKey | None:
        """Acquire the user's persisted credential shared by this agent's replicas."""
        auth = self.auth
        if user_id is None or auth is None:
            return None
        return await auth.runtime_api_key(
            user_id, agent_id=self.id, scopes=["hooks", "mcp"]
        )

    async def revoke_runtime_keys(self) -> None:
        """Explicitly revoke this agent's persisted credentials across all cores."""
        auth = self.auth
        if auth is None:
            return
        async with async_session() as session:
            keys = await session.list(
                RuntimeApiKey,
                expressions=[RuntimeApiKey["runtime_agent_id"] == self.id],
                limit=None,
            )
        for key in keys:
            await auth.revoke_api_key(key.user_id, key.id)

    @property
    def icon_url(self) -> URL | None:
        if self.config.icon_url is not None:
            return URL(self.config.icon_url, encoded=True)
        return self.default_icon_url

    @property
    def info(self) -> AgentInfo:
        icon_url = self.icon_url
        return AgentInfo(
            id=self.id,
            icon_url=str(icon_url) if icon_url is not None else None,
            description=self.description,
            gateway=self.config.gateway,
            default_model=self.default_model,
            permission_modes=self.permission_modes,
            default_permission_mode=self.default_permission_mode,
            routes=self.routes,
            driven_sessions=sum(self.driven_sessions.values()),
            native_sessions=sum(self.native_sessions.values()),
        )

    @cached_property
    def driven_sessions(self) -> Counter[str]:
        """Live runs holding each external runtime session on this agent."""
        return Counter()

    @cached_property
    def native_sessions(self) -> Counter[str]:
        """Accepted native transcript streams currently attached to this agent."""
        return Counter()

    @cached_property
    def run_tasks(self) -> set[asyncio.Task[None]]:
        """Collectors registered by agent harnesses that opt into `observe_run`.

        Created on first access. Participating harnesses drain these tasks
        during shutdown; other harnesses do not need this registry.
        """
        return set()

    async def observe_run(
        self, events: AsyncGenerator[ReactStreamEvent[RunOutputDataT], None]
    ) -> AsyncGenerator[ReactStreamEvent[RunOutputDataT], None]:
        """Collect a run to completion even when its observer closes or cancels.

        Agent harnesses opt in by wrapping their event generators with this
        method and draining `run_tasks` during shutdown. Inheriting it alone
        does not change a harness's lifecycle.

        Joining before leaving keeps the caller's gateway and other enclosing
        resources available to the agent until its final notifications are recorded.
        """
        send, receive = anyio.create_memory_object_stream[
            ReactStreamEvent[RunOutputDataT]
        ](100)
        errors: list[Exception | asyncio.CancelledError] = []

        async def collect() -> None:
            try:
                async with aclosing(events):
                    async for event in events:
                        try:
                            await send.send(event)
                        except anyio.BrokenResourceError:
                            # Only the observer is gone; keep ingesting the run.
                            pass
            except (Exception, asyncio.CancelledError) as error:
                errors.append(error)
            finally:
                send.close()

        task = asyncio.create_task(collect())
        self.run_tasks.add(task)
        try:
            async with receive:
                async for event in receive:
                    yield event
            if errors:
                raise errors.pop()
        finally:
            receive.close()
            try:
                await complete_on_cancel(task)
            finally:
                self.run_tasks.discard(task)
                for error in errors:
                    logging.getLogger(type(self).__module__).error(
                        "Agent %s run failed after observer detached",
                        self.id,
                        exc_info=error,
                    )

    @cached_property
    def routes(self) -> list[AgentRoute]:
        """Every served model, using discovered or configured routing metadata."""
        return self.build_routes()

    @asynccontextmanager
    async def driving(
        self, session_id: str, *, native: bool = False
    ) -> AsyncGenerator[None]:
        """Count a driven runtime session or an accepted native stream.

        Driven runs hold the count through cleanup, including interruption or
        cancellation. Native streams hold it from their accepted handshake
        through stream cleanup.
        """
        sessions = self.native_sessions if native else self.driven_sessions
        sessions[session_id] += 1
        try:
            yield
        finally:
            sessions[session_id] -= 1
            if sessions[session_id] == 0:
                del sessions[session_id]

    def build_routes(self) -> list[AgentRoute]:
        return [
            AgentRoute(
                agent_id=self.id,
                model=model,
                meta=self.model_meta.get(model)
                or ModelMeta(self.description, efforts=()),
            )
            for model in self.models
        ]

    async def __aenter__(self) -> Self:
        """Enter after the subclass has prepared its models and metadata."""
        self.closing = False
        self.routes = self.build_routes()
        signals = MemoryFiber[Signal]()
        self.resources.enter_context(
            self.nerves.signals.accept(AgentTopic(self.id), signals)
        )

        async def cancel_reflexes() -> None:
            self.closing = True
            tasks = [task for running in self.reflexes.values() for task in running]
            for task in tasks:
                task.cancel(
                    f"Stopping active reflexes because agent {self.id} is shutting down"
                )
            await asyncio.gather(*tasks, return_exceptions=True)

        self.resources.push_async_callback(cancel_reflexes)
        self.signals = signals
        self.sensing_task = asyncio.create_task(self.sensing(signals))

        def sensed(task: asyncio.Task[None]) -> None:
            signals.close()
            if not task.cancelled() and (error := task.exception()) is not None:
                logging.getLogger(type(self).__module__).error(
                    "Agent %s signal receiver failed", self.id, exc_info=error
                )

        self.sensing_task.add_done_callback(sensed)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        try:
            if self.signals is not None:
                self.signals.close_send()
            if self.sensing_task is not None:
                await self.sensing_task
        finally:
            self.signals = None
            self.sensing_task = None
            self.routes = []
            await self.resources.__aexit__(exc_type, exc_value, traceback)

    @cached_property
    def default_model(self) -> str | None:
        """Configured first model, replaced by discovery with the harness's default."""
        return next(iter(self.models), None)

    def resolve_model(
        self, model: AgentRouteModelName | None = None
    ) -> AgentRouteModelName | None:
        """Preserve an omitted model; resolve exact or unambiguous model names."""
        if model is None:
            return None
        if not self.models:
            raise ValueError(f"agent {self.id!r} has no available model catalog")
        served = self.served_model(model)
        if served is not None:
            return served

        raise ValueError(
            f"agent {self.id!r} does not serve model {model!r} with an unambiguous provider"
        )

    def served_model(self, name: str) -> str | None:
        """The catalog entry a stored model name means: the entry itself, or, for
        a name saved without its provider, the one entry it can be. None when this
        agent serves no such model."""
        if name in self.models:
            return name
        if name and ":" not in name:
            matches = [key for key in self.models if key.partition(":")[2] == name]
            if len(matches) == 1:
                return matches[0]
        return None

    def check_permission_mode(
        self, mode: str | None, *, catalog: tuple[PermissionMode, ...] | None = None
    ) -> None:
        """Validate a selection against the active or incoming catalog."""
        modes = self.permission_modes if catalog is None else catalog
        if mode is not None and not any(option.value == mode for option in modes):
            raise ValueError(f"{mode!r} is not one of {self.id}'s modes")

    def check_effort(self, model: AgentRouteModelName | None, effort: str) -> None:
        """Reject a level the route for `model` does not support."""
        model = self.resolve_model(model or self.default_model)
        if model is None:
            raise ValueError(
                "The runtime's model is unknown; select a model to set effort"
            )
        meta = self.model_meta.get(model)
        efforts = meta.efforts if meta is not None else ()
        if effort not in efforts:
            raise ValueError(
                f"{self.id} ({model}) does not take effort {effort!r}; it supports "
                f"{'/'.join(efforts) or 'none'}"
            )

    def check_conversation(
        self, conversation: Conversation, *, thread_id: UUID7 | None = None
    ) -> None:
        """Require this agent's context, and the selected thread when resolving an ID."""
        if conversation.agent_tentacle_id != self.id or (
            thread_id is not None and conversation.thread_id != thread_id
        ):
            raise ValueError(
                f"conversation {conversation.id} does not belong to "
                f"({self.id!r}, {thread_id})"
            )

    async def resolve_conversation(
        self,
        thread_id: UUID7,
        *,
        conversation_address: ChannelAddress,
        conversation_id: UUID7 | None = None,
    ) -> Conversation:
        """Resolve this invocation's context before preparing or running it.

        By default, use this agent's conversation in the thread. An explicit
        id may select a child context, but must belong to the same thread and
        agent. Runs and messages remain unloaded. An agent driving an attached
        external session overrides this method to resolve and validate that
        attachment instead. The caller authorizes access before invoking it.
        """
        if conversation_id is None:
            return await self.conversations.ensure(
                thread_id, agent_tentacle_id=self.id, with_runs=False
            )
        conversation = await self.conversations.get(conversation_id, with_runs=False)
        self.check_conversation(conversation, thread_id=thread_id)
        return conversation

    async def resolve_effort(
        self,
        conversation: Conversation | None,
        *,
        model: AgentRouteModelName | None,
        effort: str | None = None,
        preferences: AgentPreferences | None = None,
    ) -> str | None:
        """Prefer an explicit effort, then the conversation's, then the user's per-model default.

        With no explicit model, use the conversation's last reported model, then
        the harness's catalog default for a conversation that has not run yet.
        """
        if effort is None and conversation is not None:
            effort = conversation.effort
        defaults = preferences.get("efforts") if preferences else None
        if effort is None and not defaults:
            return None
        if model is None and conversation is not None:
            model = await self.conversations.latest_model(conversation.id)
        effective_model = model or self.default_model
        if effort is not None:
            self.check_effort(effective_model, effort)
            return effort
        if defaults and effective_model:
            return defaults.get(self.served_model(effective_model) or effective_model)
        return None

    async def set_permission_mode(
        self,
        conversation: Conversation,
        mode: str | None,
        *,
        default: str | None = None,
    ) -> Conversation:
        """Validate and save a selection, updating a live runtime when supported.

        None restores the configured default. Native update failures propagate
        before the selection is saved. Runtimes without live updates read the
        saved selection on their next run; existing approvals remain separate.
        """
        if conversation.agent_tentacle_id != self.id:
            raise ValueError("conversation belongs to another agent")
        effective = (
            mode if mode is not None else default or self.default_permission_mode
        )
        if effective is not None:
            self.check_permission_mode(effective)
            await self.apply_permission_mode(conversation, effective)
        updated = await self.conversations.set_permission_mode(conversation, mode)
        self.commands.invalidate(agent_id=self.id, conversation_id=conversation.id)
        return updated

    async def apply_permission_mode(
        self, conversation: Conversation, mode: str
    ) -> None:
        """Update an active native runtime when it supports permission changes.

        The default leaves in-flight work alone. Codex applies both permission
        axes at the next turn start; Inkling reads storage at each deferral.
        """

    async def discover_models(self) -> None:
        """Refresh models and metadata once the harness connection is ready.

        Harnesses call this during entry and install results with set_model_catalog.
        Agents with config-supplied catalogs keep their existing models and metadata.
        """

    async def discover_commands(
        self,
        context: CommandContext,
        *,
        refresh: bool = False,
        prefix: str = "",
    ) -> CommandCatalog:
        """Read this agent's cached catalog for an already authorized context.

        Callers resolve and authorize context before every lookup, including cache
        hits. Prefix matching filters a copy by command name; it does not imply
        argument-value completion. Runtime adapters implement `probe_commands`.
        """
        catalog = await self.commands.discover(self, context, refresh=refresh)
        catalog.descriptors = {
            descriptor
            for descriptor in catalog.descriptors
            if descriptor.name.casefold().startswith(prefix.casefold())
        }
        return catalog

    async def probe_commands(self, context: CommandContext) -> CommandCatalog:
        """Read runtime entries in the supplied user/session/workspace context.

        Discovery must not send a model prompt or create a visible turn. If a
        runtime needs a session before it can discover entries, report unavailable
        and explain that prerequisite; do not silently create one. Adapters with
        no discovery API retain this explicit unsupported result.
        """
        return CommandCatalog(
            context=context,
            status="unsupported",
            message=f"{self.id} does not expose command discovery.",
        )

    async def sensing(self, signals: MemoryFiber[Signal]) -> None:
        """Receive signals, apply controls and live answers, and start reflexes."""
        async for signal in signals:
            await self.sense(signal)

    async def sense(
        self,
        signal: Signal,
        *,
        source: AsyncGenerator[ReactStreamEvent[str], None] | None = None,
    ) -> None:
        """Dispatch one signal. An uploader waits for its turn before reading on."""
        match signal:
            case AsleepSignal(thread=ThreadKey() as thread):
                for control in list(self.reflexes.get(thread, {}).values()):
                    await control.request()
                return
            case AsleepSignal(invocation_id=invocation_id):
                if invocation_id is not None:
                    await self.invocations.interrupt(self.id, invocation_id)
                return
            case DeferredActionBatchResponse():
                batch = await self.deferred_actions.get_batch(signal.batch_id)
                origin = batch.source_address
                if batch.response_mode != "resume":
                    pending = self.pendings.get(batch.id)
                    if pending is None:
                        thread = ThreadKey.model_validate(origin)
                        span = trace.get_current_span().get_span_context()
                        impulse = Impulse(
                            RunErrorEvent(
                                message="This live request is no longer awaiting a response",
                                trace_id=format(span.trace_id, "032x"),
                            ),
                            origin,
                            origin=thread,
                        )
                        self.nerves.events.deliver(
                            ChannelTopic(origin.channel_tentacle_id), impulse
                        )
                        self.nerves.events.deliver(ThreadTopic(thread), impulse)
                    elif not pending.done():
                        pending.set_result(signal)
                    return
            case DrivenAwakeSignal():
                origin = signal.destination or signal.address
            case NativeAwakeSignal():
                origin = signal.address
            case CommandSignal():
                origin = signal.context.address
            case SummonSignal():
                origin = signal.destination
            case ContinueSignal():
                origin = signal.origin
            case NativeGatewaySignal() | DrivenGatewaySignal():
                origin = signal.source
            case _:
                raise ValueError("Unsupported awake signal")
        if origin is None:
            raise ValueError("A reflex requires its original surface")
        thread = origin.key
        control = Interruption()
        task = asyncio.create_task(
            self.reflex(signal, origin=origin, interruption=control, source=source)
        )
        self.reflexes.setdefault(thread, {})[task] = control
        task.add_done_callback(self.relax)
        if source is not None:
            try:
                await task
            except asyncio.CancelledError:
                uploader = asyncio.current_task()
                if not self.closing or (uploader and uploader.cancelling()):
                    raise

    async def reflex(
        self,
        signal: AwakeSignal,
        *,
        origin: ChannelAddress,
        interruption: Interruption,
        source: AsyncGenerator[ReactStreamEvent[ChannelOutput], None] | None = None,
    ) -> ReflexGraphResult | None:
        """Execute the driven or native entry under this agent's thread ownership."""
        # Graph nodes depend on AgentTentacle; load them after this class exists.
        from octomate.reflex.graph import Awake, run_reflex
        from octomate.reflex.state import ActiveReflex, ReflexDeps, ReflexState

        host = self.octomate
        thread = origin.key
        continuation = isinstance(signal, ContinueSignal) and signal.woke_at is not None
        if not continuation and thread in host.active_reflexes:
            if isinstance(signal, NativeAwakeSignal) or (
                isinstance(signal, DrivenAwakeSignal) and signal.destination is not None
            ):
                raise StillAwake()
            if isinstance(signal, CommandSignal):
                refusal = CommandError(status="busy", message=str(StillAwake()))
                async with self.nerves.events.publish(origin) as events:
                    await events.send(
                        Impulse(
                            CommandOutcomeEvent(
                                outcome=refusal, request_id=signal.request_id
                            ),
                            origin,
                        )
                    )
                return refusal
        source_address = signal.source_address if continuation else origin
        if isinstance(signal, DrivenAwakeSignal):
            source_address = signal.address
            profile = signal.messages[-1].sender
        elif isinstance(signal, CommandSignal):
            context = signal.context
            profile = UserProfile(
                channel_tentacle_id=context.address.channel_tentacle_id,
                channel_user_id=context.address.user_id,
                user_id=context.user_id,
            )
        elif isinstance(
            signal,
            SummonSignal
            | ContinueSignal
            | NativeAwakeSignal
            | NativeGatewaySignal
            | DrivenGatewaySignal,
        ):
            profile = signal.user_profile
        elif isinstance(signal, DeferredActionBatchResponse):
            batch = await self.deferred_actions.get_batch(signal.batch_id)
            profile = await self.users.profile(
                batch.source_address.channel_tentacle_id, batch.source_address.user_id
            )
            if profile is None:
                raise ValueError(
                    "The deferred run's original caller profile is missing"
                )
        else:
            raise ValueError("Unsupported awake signal")
        if isinstance(signal, DeferredActionBatchResponse | NativeGatewaySignal):
            while active := host.active_reflexes.get(thread):
                await asyncio.shield(active.asleep)
        async with self.nerves.events.publish(source_address, retain=True) as impulses:
            state = ReflexState(user_profile=profile, interruption=interruption)
            deps = ReflexDeps(
                workspaces=self.workspaces,
                tentacles=host.tentacles,
                conversation_manager=self.conversations,
                thread_manager=self.threads,
                action_manager=self.deferred_actions,
                users=self.users,
                invocations=self.invocations,
                gateway=self.gateway,
                impulses=impulses,
                executor=self.id,
                origin=origin,
                source=source,
            )
            if not continuation and (active := host.active_reflexes.get(thread)):
                state.thread = await Awake(signal).admit(deps, state, active=active)
                if state.thread is None or thread in host.active_reflexes:
                    return None
            if not continuation:
                host.active_reflexes[thread] = ActiveReflex(
                    now_utc(), self.id, owner_id=profile.user_id
                )
            return await run_reflex(signal, origin=origin, state=state, deps=deps)

    def relax(self, task: asyncio.Task[ReflexGraphResult | None]) -> None:
        for thread, running in list(self.reflexes.items()):
            running.pop(task, None)
            if not running:
                del self.reflexes[thread]
        if not task.cancelled() and (error := task.exception()) is not None:
            logging.getLogger(type(self).__module__).error(
                "Agent %s reflex failed", self.id, exc_info=error
            )

    def needs_invocation(self, descriptor: CommandDescriptor) -> bool:
        """Whether this command runs in a workspace and habitat.

        A direct control can still need them; streamed output is not the test.
        The default unsupported adapter needs none.
        """
        return False

    async def execute_command(
        self,
        context: CommandContext,
        intent: CommandIntent,
        *,
        invocation: Invocation | None,
        deferred_suspender: DeferredSuspender | None = None,
        capabilities: Sequence[AgentCapability[AgentDepsT]] | None = None,
    ) -> AsyncGenerator[CommandOutcome | ReactStreamEvent[AgentOutputT], None]:
        """Invoke a revalidated runtime entry without passing through chat triage.

        Direct controls yield one CommandOutcome without invoking `run`. Entries
        that run the agent yield the same events as `run_stream_events`, ending
        with an AgentRunResultEvent. Consuming this generator drives one native
        command. The caller owns the prepared invocation, closes this generator
        before releasing its resources, and holds the conversation's active-turn
        guard through cleanup. Invocation is None for commands that require no
        workspace or habitat. Forward the suspender
        and capabilities for agent runs; direct controls do not consume them.

        Resolve the opaque command id using this tentacle's current catalog.
        Execution behavior belongs to the command, not a fixed descriptor tag:
        a command may return a control result or run the agent depending on input.
        If its descriptor permits execution without a conversation, it must yield
        only a direct outcome in that context, without creating a session or run.

        Preserve command arguments verbatim. Never turn an unsupported or
        unknown command into a normal model prompt. Authorization, current
        catalog validation and delivery deduplication belong to the host caller;
        these adapter hooks do not establish any of them.
        """
        yield CommandError(
            status="unsupported",
            message=f"{self.id} does not support explicit command execution.",
        )

    def set_model_catalog(
        self,
        models: dict[str, Model | str],
        model_meta: dict[str, ModelMeta],
        *,
        default: str | None,
    ) -> None:
        self.models = models
        self.model_meta = model_meta
        self.default_model = default
        self.routes = self.build_routes()

    def set_permission_catalog(
        self, modes: tuple[PermissionMode, ...], default: str | None = None
    ) -> None:
        """Install the harness modes and prefer an explicit operator default."""
        selected = self.config.permission_mode or default
        self.check_permission_mode(selected, catalog=modes)
        self.permission_modes = modes
        self.default_permission_mode = selected

    async def user_capabilities(
        self,
        profile: UserProfile,
    ) -> list[AgentCapability[AgentDepsT]]:
        """Build capabilities whose credentials belong to this run's user."""
        return []

    def extract_mcp_app_call_identity(self, meta: JsonObject) -> NativeAppCall | None:
        """Identify a native MCP App call when the harness supplies a stable identity."""
        return None

    def resumed_prompt(self, results: DeferredToolResults) -> str:
        """What a resumed run opens with, for a runtime that takes no tool result
        back: what the graph resolved the deferral with, spoken as its next prompt
        — the sentence of a deferral the graph performed itself, or a person's
        answers and verdicts on a batch they came back to."""
        spoken: list[str] = []
        for value in results.calls.values():
            spoken.append(
                "\n".join(str(one) for one in value)
                if isinstance(value, list)
                else str(value)
            )
        for verdict in results.approvals.values():
            if isinstance(verdict, ToolDenied):
                spoken.append(f"Denied: {verdict.message}")
            else:
                spoken.append("Approved." if verdict else "Denied.")
        return "\n\n".join(spoken)

    async def fork(
        self,
        source: Conversation,
        destination: ThreadKey,
        *,
        sender: UserProfile,
        preferences: AgentPreferences,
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
        source = await self.conversations.get(source.id)
        if source.agent_tentacle_id != self.id or source.subagent_id:
            raise ValueError("Only a root conversation of this runtime can be forked")
        threads = self.threads
        source_thread = await threads.get(source.thread_id, with_messages=False)
        if source_thread is None:
            raise FileNotFoundError("No conversation")
        driven = source_thread.kind != "native_thread"
        if driven and not self.supports_session_fork:
            raise NotImplementedError(
                f"Agent {self.id!r} does not support session forking"
            )
        surface = await threads.get(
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
        selected = await self.workspaces.projects_for(source_thread, owner_id)
        project = selected[0] if selected else None
        if (
            not driven
            and project is not None
            and not await anyio.Path(project.root).is_dir()
        ):
            project = None
            selected = []
        thread = await threads.ensure(
            destination,
            project=project,
            owner_id=owner_id,
            additional_projects=selected[1:],
        )
        if thread.owner_id is None or thread.owner_id != owner_id:
            raise PermissionError("Only the thread owner may control this task")
        if thread.id == source_thread.id:
            raise ValueError("A fork requires an independent destination thread")
        target = await self.conversations.ensure(thread.id, agent_tentacle_id=self.id)
        if driven:
            async with self.invocations.invoke(
                self,
                thread=thread,
                conversation=target,
                owner_id=owner_id,
                preferences=preferences,
            ) as invocation:
                external_id = await self.fork_session(source.external_id, invocation)
            if source.external_id is not None and (
                external_id is None or external_id == source.external_id
            ):
                raise ValueError("The runtime did not create an independent session.")
            await self.conversations.fork(source, target, external_id=external_id)
            await threads.record_handoff(
                thread,
                to_agent_tentacle_id=self.id,
                to_model=source.model,
                source_conversation_id=source.id,
                target_conversation_id=target.id,
            )
        else:
            workspace = await self.workspaces.resolve(
                thread.id, project, owner_id, additional_projects=selected[1:]
            )
            await self.fork_transcript(
                source,
                target,
                owner_id=owner_id,
                cwd=workspace.path,
                preferences=preferences,
            )
        return await threads.record_fork(
            source,
            thread,
            sender=sender,
            title=threads.fork_title(source, source_thread),
        )

    async def validate_fork(self, source: Conversation, *, sender: UserProfile) -> None:
        """Refuse unusable native history before a destination is created,
        including a session last run on a model this agent does not serve."""
        if sender.user_id is None:
            raise ValueError("A native fork requires a registered owner")
        _, completed = await self.read_fork_transcript(source, owner_id=sender.user_id)
        model = completed.model_name
        if model is not None and self.served_model(model) is None:
            raise ValueError(
                f"This session last ran {model!r}, which {self.id!r} does not offer "
                "here; the server's runtime needs updating to continue it."
            )

    async def read_fork_transcript(
        self, source: Conversation, *, owner_id: UUID7
    ) -> tuple[bytes, ExternalAgentRun]:
        """An owner's uploaded native history up to its latest whole turn, and that
        turn — what a fork of it carries."""
        raise NotImplementedError(
            f"Agent {self.id!r} does not support conversation forking"
        )

    async def fork_session(
        self, session_id: str | None, invocation: Invocation
    ) -> str | None:
        """Fork the runtime session using the destination invocation's resources."""
        return await self.ink.fork_session(
            session_id,
            cwd=invocation.cwd,
            habitat=invocation.habitat,
            home=invocation.home,
            env=invocation.environment,
        )

    async def fork_transcript(
        self,
        source: Conversation,
        target: Conversation,
        *,
        owner_id: UUID7,
        cwd: Path,
        preferences: AgentPreferences,
    ) -> Conversation:
        """Import an owner's native history into the empty `target`, as a session
        this runtime resumes in `cwd`."""
        raise NotImplementedError(
            f"Agent {self.id!r} does not support conversation forking"
        )

    @property
    def supports_session_fork(self) -> bool:
        """Whether this harness implements independent runtime session creation."""
        return self.ink.supports_session_fork

    async def run_project(self, thread_id: UUID7, owner_id: UUID7) -> Project | None:
        """The project a run in this thread is in, or None when it is in none.

        The thread is where a project is bound, and every conversation belongs to
        one, so this is the whole of "which project is this run in" — asked of the
        thread each run rather than copied onto the conversation. Reading the
        thread is what this adds; judging what it names is the registry's, and is
        `ProjectManager.of`.
        """
        thread = await self.threads.get(thread_id)
        if thread is None:
            raise ValueError(f"unknown thread {thread_id}")
        return await self.projects.get(owner_id, thread=thread)

    @overload
    async def run(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: None = None,
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[AgentDepsT] = None,
        deps: AgentDepsT | None = None,
        model_settings: AgentModelSettings[AgentDepsT] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[AgentDepsT] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[AgentDepsT]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[AgentDepsT]] | None = None,
        event_stream_handler: EventStreamHandler[AgentDepsT] | None = None,
        capabilities: Sequence[AgentCapability[AgentDepsT]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> AgentRunResult[AgentOutputT]: ...

    @overload
    async def run(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: OutputSpec[RunOutputDataT],
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[AgentDepsT] = None,
        deps: AgentDepsT | None = None,
        model_settings: AgentModelSettings[AgentDepsT] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[AgentDepsT] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[AgentDepsT]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[AgentDepsT]] | None = None,
        event_stream_handler: EventStreamHandler[AgentDepsT] | None = None,
        capabilities: Sequence[AgentCapability[AgentDepsT]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> AgentRunResult[RunOutputDataT]: ...

    @abstractmethod
    async def run(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: OutputSpec[RunOutputDataT] | None = None,
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[AgentDepsT] = None,
        deps: AgentDepsT | None = None,
        model_settings: AgentModelSettings[AgentDepsT] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[AgentDepsT] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[AgentDepsT]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[AgentDepsT]] | None = None,
        event_stream_handler: EventStreamHandler[AgentDepsT] | None = None,
        capabilities: Sequence[AgentCapability[AgentDepsT]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> AgentRunResult[AgentOutputT | RunOutputDataT]:
        """Run the agent for an Octomate conversation."""

    async def subagent_run(
        self: AgentTentacle[AgentOutputT, None],
        user_prompt: str,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        run_name: str | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        instructions: str | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
    ) -> AgentRunResult[AgentOutputT]:
        """Run as a subagent: the subagent contract in one place, apart from
        `run()`'s general surface.

        A subagent run receives the conversation its spawner resolved and the
        parent owner, both carried by its prepared invocation. It is fully
        non-interactive — every human interaction declines at once. What
        `capabilities` mounts is the runtime's to decide: inkling adds the
        spawner's set to its own, Claude resolves its registered gateway session,
        and codex ignores it. Cancelling the spawner explicitly interrupts this
        child, rather than merely detaching its observer, and drains its cleanup.
        """
        running = asyncio.create_task(
            self.run(
                user_prompt,
                conversation_address=conversation_address,
                invocation=invocation,
                interactive=False,
                run_name=run_name,
                model=model,
                effort=effort,
                instructions=instructions,
                capabilities=capabilities,
            )
        )
        try:
            return await asyncio.shield(running)
        except asyncio.CancelledError:

            async def stop() -> None:
                try:
                    await invocation.interruption.request()
                finally:
                    running.cancel()
                    with suppress(asyncio.CancelledError, RunInterrupted):
                        await running

            try:
                await complete_on_cancel(stop())
            except Exception as error:
                raise HabitatError(
                    "Child interruption failed; termination is unconfirmed"
                ) from error
            raise

    async def steer(
        self, invocation: Invocation, prompt: str | list[UserContent]
    ) -> bool:
        """Return whether this invocation's running turn accepted the prompt."""
        return False

    @overload
    def run_stream_events(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: None = None,
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[AgentDepsT] = None,
        deps: AgentDepsT | None = None,
        model_settings: AgentModelSettings[AgentDepsT] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[AgentDepsT] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[AgentDepsT]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[AgentDepsT]] | None = None,
        capabilities: Sequence[AgentCapability[AgentDepsT]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> ReactEventStream[AgentOutputT]: ...

    @overload
    def run_stream_events(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: OutputSpec[RunOutputDataT],
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[AgentDepsT] = None,
        deps: AgentDepsT | None = None,
        model_settings: AgentModelSettings[AgentDepsT] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[AgentDepsT] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[AgentDepsT]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[AgentDepsT]] | None = None,
        capabilities: Sequence[AgentCapability[AgentDepsT]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> ReactEventStream[RunOutputDataT]: ...

    @abstractmethod
    def run_stream_events(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: OutputSpec[RunOutputDataT] | None = None,
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[AgentDepsT] = None,
        deps: AgentDepsT | None = None,
        model_settings: AgentModelSettings[AgentDepsT] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[AgentDepsT] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[AgentDepsT]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[AgentDepsT]] | None = None,
        capabilities: Sequence[AgentCapability[AgentDepsT]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> ReactEventStream[AgentOutputT | RunOutputDataT]:
        """Stream raw agent events for an Octomate conversation."""
