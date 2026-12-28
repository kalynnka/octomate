"""The agent tentacle base: pydantic-ai-style run entrypoints, subagent runs, and
the session bookkeeping every runtime shares."""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import AsyncGenerator, Sequence
from contextlib import (
    AsyncExitStack,
    aclosing,
    asynccontextmanager,
    suppress,
)
from functools import cached_property
from pathlib import Path, PurePosixPath
from types import TracebackType
from typing import TYPE_CHECKING, ClassVar, Self, Unpack, overload

import anyio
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
from pydantic_ai.agent.abstract import (
    AgentInstructions,
    AgentMetadata,
    EventStreamHandler,
    RunOutputDataT,
)
from pydantic_ai.messages import UserContent
from pydantic_ai.models import Model
from pydantic_ai.output import OutputSpec
from pydantic_ai.tools import DeferredToolResults
from pydantic_ai.toolsets import AbstractToolset
from yarl import URL

from octomate.config.agents import AgentConfig, AgentRouteModelName
from octomate.config.habitat import HabitatMode
from octomate.database import async_session
from octomate.habitat import Habitat, HabitatError
from octomate.managers.habitat import HabitatManager
from octomate.managers.invocation import Invocation, RunInterrupted
from octomate.nerve import Nerves
from octomate.schemas.agent import AgentInfo
from octomate.schemas.auth import RuntimeApiKey
from octomate.schemas.commands import (
    CommandCatalog,
    CommandContext,
    CommandDescriptor,
    CommandError,
    CommandIntent,
    CommandOutcome,
)
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.triage import AgentRoute
from octomate.schemas.user import UserProfile
from octomate.tentacles.agent.siphon import AgentSiphon
from octomate.tentacles.agent.traits import NativeTrait
from octomate.tentacles.base import Tentacle
from octomate.tentacles.stream import ReactEventStream, ReactStreamEvent
from octomate.types.json import JsonObject
from octomate.types.model import ModelCatalog
from octomate.types.permissions import PermissionMode
from octomate.utils import complete_on_cancel

if TYPE_CHECKING:
    from fastapi import APIRouter

    from octomate.base import Managers, Octomate
    from octomate.config.providers import ProviderConfig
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
    from octomate.signals import DeferredActionBatchResponse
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
    # Browser-loadable brand mark, replaceable by the deployment's agent config.
    default_icon_url: ClassVar[URL | None] = None

    resources: AsyncExitStack  # Closed after the siphon and active reflexes.
    siphon: AgentSiphon  # Inbound nerve consumer and reflex supervisor.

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

    pendings: dict[UUID7, asyncio.Future[DeferredActionBatchResponse]]

    permission_modes: tuple[PermissionMode, ...] = ()
    default_permission_mode: str | None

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
        self.siphon = AgentSiphon(self)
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

    @property
    def closing(self) -> bool:
        """Whether this agent's siphon is shutting down active reflexes."""
        return self.siphon.closing

    def routers(self) -> tuple[APIRouter, ...]:
        if isinstance(self, NativeTrait):
            return self.native_routers()
        return ()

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

    def info(self, catalog: ModelCatalog) -> AgentInfo:
        icon_url = self.icon_url
        return AgentInfo(
            id=self.id,
            icon_url=str(icon_url) if icon_url is not None else None,
            description=self.description,
            gateway=self.config.gateway,
            default_model=None if self.closing else catalog.default_model,
            permission_modes=self.permission_modes,
            default_permission_mode=self.default_permission_mode,
            routes=self.routes(catalog),
            driven_sessions=sum(self.driven_sessions.values()),
            native_sessions=sum(self.native_sessions.values())
            if isinstance(self, NativeTrait)
            else 0,
        )

    @cached_property
    def driven_sessions(self) -> Counter[str]:
        """Live runs holding each external runtime session on this agent."""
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

    def runtime_model(self, name: AgentRouteModelName) -> Model | str:
        """Translate a resolved route into the model argument accepted by this SDK."""
        return name

    @property
    def catalog(self) -> ModelCatalog:
        return self.providers.models(self.id)

    def routes(self, catalog: ModelCatalog) -> list[AgentRoute]:
        if self.closing:
            return []
        return [
            AgentRoute(agent_id=self.id, model=name, meta=meta)
            for name, meta in catalog.models.items()
        ]

    @asynccontextmanager
    async def driving(self, session_id: str) -> AsyncGenerator[None]:
        """Count a driven runtime session through cleanup, interruption, or cancel."""
        self.driven_sessions[session_id] += 1
        try:
            yield
        finally:
            self.driven_sessions[session_id] -= 1
            if self.driven_sessions[session_id] == 0:
                del self.driven_sessions[session_id]

    async def __aenter__(self) -> Self:
        """Enter after the subclass has prepared its models and metadata."""
        await self.resources.enter_async_context(self.siphon)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        await self.resources.__aexit__(exc_type, exc_value, traceback)

    def check_provider(self, name: str, mode: HabitatMode) -> ProviderConfig:
        provider = self.providers.resolve(name, configured_only=True)
        self.config.validate_provider(provider, mode)
        return provider

    def check_permission_mode(
        self, mode: str | None, *, catalog: tuple[PermissionMode, ...] | None = None
    ) -> None:
        """Validate a selection against the active or incoming catalog."""
        modes = self.permission_modes if catalog is None else catalog
        if mode is not None and not any(option.value == mode for option in modes):
            raise ValueError(f"{mode!r} is not one of {self.id}'s modes")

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

        Harnesses register their discoveries with the provider registry during entry.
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

    async def fork_session(
        self, source: Conversation, invocation: Invocation
    ) -> str | None:
        """Fork the runtime session using the destination invocation's resources."""
        return await self.ink.fork_session(
            source.external_id,
            cwd=invocation.cwd,
            habitat=invocation.habitat,
            home=invocation.home,
            env=invocation.environment,
        )

    @property
    def supports_session_fork(self) -> bool:
        """Whether this harness implements independent runtime session creation."""
        return self.ink.supports_session_fork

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
