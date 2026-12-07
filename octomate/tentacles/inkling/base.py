"""The Inkling agent tentacle.

A pydantic-ai `Agent` run through Octomate's react loop, with the capabilities it
mounts per run and the deferral chain that decides who answers its approvals and
questions.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, nullcontext
from dataclasses import dataclass, field, replace
from glob import escape
from os.path import commonpath
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, ClassVar, Self, get_args, overload

from httpx2 import URL
from opentelemetry.trace import get_tracer
from pydantic import UUID7, TypeAdapter
from pydantic_ai import (
    AgentCapability,
    AgentModelSettings,
    AgentNativeTool,
    AgentRunResult,
    AgentRunResultEvent,
    CancellationToken,
    UsageLimits,
)
from pydantic_ai.agent import EventStreamHandler
from pydantic_ai.agent.abstract import (
    AgentInstructions,
    AgentMetadata,
    RunOutputDataT,
)
from pydantic_ai.capabilities import Capability, Toolset
from pydantic_ai.conversation import ConversationTypeAdapter
from pydantic_ai.exceptions import RunCancelled
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.messages import ModelRequest, UserContent, UserPromptPart
from pydantic_ai.models import KnownModelName, Model
from pydantic_ai.output import OutputSpec
from pydantic_ai.settings import ModelSettings, ThinkingEffort, merge_model_settings
from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults
from pydantic_ai.toolsets import AbstractToolset, ApprovalRequiredToolset
from pydantic_ai.workspaces import LocalWorkspaceBackend
from pydantic_ai_harness.compaction import compact_now
from pydantic_ai_harness.file_system import FileSystem
from pydantic_ai_harness.memory import Memory
from pydantic_ai_harness.repo_context import RepoContext
from pydantic_ai_harness.shell import LLM_API_KEY_ENV_PATTERNS, Shell
from pydantic_ai_harness.step_persistence.conversations import conversation_text
from rich.style import Style

from octomate.config.agents import AgentRouteModelName, InklingConfig
from octomate.events import RunReadyEvent
from octomate.habitat import ManagedHabitat, WorkspaceHabitat
from octomate.managers.conversation import ConversationManager, ConversationStore
from octomate.managers.habitat import Invocation, RunInterrupted
from octomate.mcp.gateway import CONVERSATION_HEADER
from octomate.mcp.server import OCTOMATE_MCP_PATH
from octomate.schemas.commands import (
    CommandCatalog,
    CommandContext,
    CommandDescriptor,
    CommandError,
    CommandIntent,
    CommandOutcome,
    CommandResult,
)
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.model import ModelMeta
from octomate.schemas.segments import MessageSegment, TextSegment
from octomate.schemas.user import UserProfile
from octomate.telemetry import inkling_logfire
from octomate.tentacles.agent import (
    AgentInk,
    AgentSpecInput,
    AgentTentacle,
)
from octomate.tentacles.deferred import DeferredSuspender
from octomate.tentacles.inkling.agent import Agent
from octomate.tentacles.inkling.capabilities import UserScopedCapability
from octomate.tentacles.inkling.capabilities.compaction import SummarizingCompaction
from octomate.tentacles.inkling.deferred import (
    DeclineResolver,
    DeferredResolver,
    PostureResolver,
)
from octomate.tentacles.inkling.ink import InklingUploads
from octomate.tentacles.inkling.mcp import OctomateTools
from octomate.tentacles.inkling.memory import HabitatMemoryStore
from octomate.tentacles.inkling.naming import generate_name
from octomate.tentacles.inkling.prompts import SYSTEM_PROMPT
from octomate.tentacles.inkling.react import (
    ReactDeps,
    ReactState,
    ResumeTurn,
    StartTurn,
    iter_react_graph_events,
)
from octomate.tentacles.inkling.workspace import (
    HabitatWorkspace,
    HabitatWorkspaceBackend,
)
from octomate.tentacles.stream import ReactEventStream, ReactStreamEvent
from octomate.types.permissions import InklingPermissionMode, PermissionMode

if TYPE_CHECKING:
    from octomate.base import Octomate
    from octomate.managers.auth import AuthManager
    from octomate.managers.habitat import HabitatManager
    from octomate.managers.mcp import McpManager

logger = logging.getLogger(__name__)

# Startup MCP warming is best-effort; cap it so a stuck MCP server (one that
# connects but never answers `initialize`/`tools/list`) degrades to warming on
# demand instead of hanging the host's startup.
MCP_WARM_TIMEOUT = 20.0

type InklingOutput = str | list[MessageSegment] | DeferredToolRequests

thinking_effort_adapter = TypeAdapter(ThinkingEffort)


@dataclass(frozen=True)
class InklingDeferrals:
    """Which deferrals Inkling answers itself, decided again at each one.

    The react loop asks this per deferral rather than once per run, so a posture
    switched while the run is going is what the next round runs under — the round
    after the switch, not the run after it. Only the two things fixed for the whole
    run are held here; the posture is read off the conversation each time.

    The chain reads in the order it answers. The posture speaks first and only for
    approvals and questions; a run with no human closes with a catch-all, because it
    has no suspender either and a batch left part-answered would end the run holding
    requests nobody is coming for. An empty chain sends the batch to a human, which
    is what `default` means.
    """

    # Whether anyone is there to ask. A commissioned accomplice has nobody, which is
    # what puts the catch-all on the end rather than what silences the posture.
    interactive: bool
    # The agent's configured default, which decides for a conversation that declares
    # nothing — a NULL column says "nothing was said here", not "no posture".
    configured: InklingPermissionMode
    # What `default` falls back on — the tentacle's injected resolver, normally None,
    # which is the deferral reaching a human through the suspender.
    fallback: DeferredResolver | None

    def __call__(self, conversation: Conversation) -> list[DeferredResolver]:
        chain: list[DeferredResolver] = []
        match conversation.permission_mode or self.configured:
            case "dontAsk":
                # Claude's own reading of the word, which this vocabulary is: deny
                # what would have needed asking, and leave the agent to decide.
                chain.append(
                    PostureResolver(
                        approve=False,
                        message="Not asked, and not approved: the user has said they "
                        "do not want questions or approval prompts in this "
                        "conversation. Nothing was put to them and nothing will be — "
                        "decide this yourself, and say in your report what you "
                        "assumed and why.",
                    )
                )
            case "bypassPermissions":
                chain.append(
                    PostureResolver(
                        approve=True,
                        message="Not asked: the user has said they do not want "
                        "questions in this conversation, and approvals go through "
                        "without one. Nothing was put to them and nothing will be — "
                        "decide this yourself, and say in your report what you "
                        "assumed and why.",
                    )
                )
            case _ if self.fallback is not None:
                chain.append(self.fallback)
        if not self.interactive:
            chain.append(DeclineResolver())
        return chain


@dataclass
class InklingTentacle(AgentTentacle[InklingOutput, None]):
    """Inkling agent wrapper with pydantic-ai-style run entrypoints."""

    brand_color: ClassVar[Style | None] = Style(color="#C29145", bold=True)
    config: InklingConfig | None = None  # ty: ignore[incompatible-mutable-override]

    ink: AgentInk = field(init=False)
    agent: Agent[None, InklingOutput] = field(init=False)
    mcp: McpManager = field(init=False)
    # Held on the tentacle, not baked into the Agent: every run decides what to
    # mount — an accomplice run gets none of them.
    capabilities: list[AgentCapability[None]] = field(init=False)
    # The mounted capabilities that serve a run through a per-user copy instead of
    # themselves; held apart from `capabilities` so a run never mounts the unbound
    # original beside the copy.
    user_scoped_capabilities: list[UserScopedCapability[None]] = field(init=False)
    conversation_manager: ConversationManager = field(init=False)
    deferred_resolver: DeferredResolver | None = None
    # The posture a conversation that declares none of its own runs under.
    permission_mode: InklingPermissionMode = "default"
    request_limit: int = 256
    # Separate auxiliary model; None follows the model chosen for the turn.
    naming_model: Model | str | None = None

    permission_modes: tuple[PermissionMode, ...] = tuple(
        PermissionMode(value=mode, name=mode)
        for mode in get_args(InklingPermissionMode)
    )

    def resolve_model(
        self, model: AgentRouteModelName | None = None
    ) -> AgentRouteModelName | None:
        """Use the configured default when no model is selected."""
        if not self.models:
            raise ValueError(f"agent {self.id!r} has no available model catalog")
        return self.default_model if model is None else super().resolve_model(model)

    @property
    def default_permission_mode(self) -> str | None:
        return self.permission_mode

    async def probe_commands(self, context: CommandContext) -> CommandCatalog:
        return CommandCatalog(
            context=context,
            status="ready",
            descriptors={
                CommandDescriptor(
                    id="builtin:compact",
                    name="compact",
                    description="Summarize older context while retaining recent messages.",
                    argument_hint="[focus]",
                    accepts_attachments=False,
                    unavailable_reason=None
                    if any(
                        isinstance(cap, SummarizingCompaction)
                        for cap in self.capabilities
                    )
                    else "Summarizing compaction is not configured for this agent.",
                )
            },
        )

    async def execute_command(
        self,
        context: CommandContext,
        intent: CommandIntent,
        *,
        invocation: Invocation | None,
        deferred_suspender: DeferredSuspender | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
    ) -> AsyncGenerator[CommandOutcome | ReactStreamEvent[InklingOutput], None]:
        if intent.command_id != "builtin:compact":
            yield CommandError(status="unknown", message="Unknown Inkling command.")
            return
        if intent.attachments:
            yield CommandError(
                status="unsupported", message="/compact does not accept attachments."
            )
            return
        if context.conversation is None:
            yield CommandError(
                status="unavailable",
                message="/compact requires an existing conversation.",
            )
            return
        if (
            context.agent_id != self.id
            or context.conversation.agent_tentacle_id != self.id
        ):
            raise ValueError("command context does not belong to this agent")
        strategy = next(
            (
                cap
                for cap in self.capabilities
                if isinstance(cap, SummarizingCompaction)
            ),
            None,
        )
        if strategy is None:
            yield CommandError(
                status="unavailable",
                message="Summarizing compaction is not configured for this agent.",
            )
            return
        selected = self.resolve_model(context.model)
        if selected is None:
            raise ValueError("Compaction requires a model")
        loaded = await self.conversations.get(
            context.conversation.id, with_runs=False, with_messages=True
        )
        # The summary agent consumes message values, not ORM relationships.
        conversation = ConversationTypeAdapter.validate_python(
            {**vars(loaded), "messages": [vars(message) for message in loaded.messages]}
        )
        compacted = await compact_now(
            strategy,
            conversation.messages,
            model=self.models[selected],
            focus=intent.arguments or None,
            usage=conversation.usage,
            conversation_id=conversation.conversation_id,
            tracer=get_tracer("octomate.inkling"),
            tokenizer=strategy.tokenizer,
        )
        changed = compacted != conversation.messages
        if changed:
            await ConversationStore(self.conversations).record_compaction(
                conversation, after=compacted, trigger="manual"
            )
        yield CommandResult(
            segments=[
                TextSegment(
                    data={
                        "text": "Conversation context compacted."
                        if changed
                        else "No context compaction was needed."
                    }
                )
            ]
        )

    description: str = (
        "General assistant for conversation, questions, writing, analysis, and "
        "coordinating multi-step work."
    )

    _exit_stack: AsyncExitStack = field(init=False)
    toolsets: list[AbstractToolset[None]] = field(init=False)
    # Background MCP/agent warming, spawned by `__aenter__`; `__aexit__` settles it.
    warm_task: asyncio.Task[None] | None = field(init=False)

    def __init__(
        self,
        id: str,
        octomate: Octomate,
        *,
        auth: AuthManager | None,
        habitats: HabitatManager,
        agent: Agent[None, InklingOutput] | None = None,
        models: Mapping[AgentRouteModelName, Model | str] | None = None,
        naming_model: Model | str | None = None,
        name: str = "octomate-inkling",
        toolsets: Sequence[AbstractToolset[None]] | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
        system_prompt: str = SYSTEM_PROMPT,
        conversation_manager: ConversationManager | None = None,
        deferred_resolver: DeferredResolver | None = None,
        description: str | None = None,
        permission_mode: InklingPermissionMode = "default",
        request_limit: int = 256,
        gateway: bool = True,
        config: InklingConfig | None = None,
    ) -> None:
        super().__init__(
            id=id,
            octomate=octomate,
            nerves=octomate.nerves,
            commands=octomate.commands,
            projects=octomate.projects,
            threads=octomate.threads,
            files=octomate.files,
            auth=auth,
            habitats=habitats,
        )
        self.ink = AgentInk()
        self.config = config
        self.mcp = octomate.mcp
        self.workspaces = octomate.workspaces
        self.permission_mode = permission_mode
        self.request_limit = request_limit
        self.gateway = gateway
        self.models = dict(models or {})
        self.naming_model = naming_model
        self.capabilities = [
            capability
            for capability in (capabilities or [])
            if not isinstance(capability, UserScopedCapability)
        ]
        self.user_scoped_capabilities = [
            capability
            for capability in (capabilities or [])
            if isinstance(capability, UserScopedCapability)
        ]
        if agent is None:
            default_model = next(iter(self.models.values()), None)
            if default_model is None:
                raise ValueError("InklingTentacle requires at least one model")
            agent = Agent(
                default_model,
                deps_type=type(None),
                name=name,
                output_type=[str, list[MessageSegment], DeferredToolRequests],
                toolsets=list(toolsets or []),
                system_prompt=system_prompt,
            )
        self.agent = agent
        # Default to the project-level manager so every agent conversation shares
        # one source of truth with the thread ledger and the rest of Octomate; an
        # explicit manager still wins.
        self.conversation_manager = conversation_manager or octomate.conversations
        self.conversations = self.conversation_manager
        self.deferred_resolver = deferred_resolver
        self.description = description or self.description
        self.model_meta = {
            name: ModelMeta.from_model(model)
            for name, model in self.models.items()
            if isinstance(model, Model)
        }
        self._exit_stack = AsyncExitStack()
        self.toolsets = list(toolsets or [])
        self.warm_task = None

    async def user_capabilities(
        self,
        profile: UserProfile,
    ) -> list[AgentCapability[None]]:
        # Concurrently: binding an integration can cold-build the user's MCP
        # session (connect + tools/list), so the cost is the slowest server
        # rather than the sum of them.
        bound = await asyncio.gather(
            *(
                capability.for_profile(profile)
                for capability in self.user_scoped_capabilities
            )
        )
        return [capability for capability in bound if capability is not None]

    def workspace_capabilities(
        self, invocation: Invocation
    ) -> list[AgentCapability[None]]:
        """Allow project edits and read-only access to this thread's attachments."""
        roots = [str(invocation.cwd), *map(str, invocation.additional_dirs)]
        environments = invocation.workspace.environments
        attachments = (
            invocation.habitat.path(environments)
            / "attachments"
            / str(invocation.thread_id)
            if environments is not None and invocation.owner_id is not None
            else None
        )
        if attachments is not None:
            roots.append(str(attachments))
        root = Path(commonpath(roots))
        patterns = (
            [
                pattern
                for path in roots
                for pattern in (
                    escape(str(Path(path).relative_to(root))),
                    escape(str(Path(path).relative_to(root))) + "/**",
                )
            ]
            if len(roots) > 1 and str(root) not in roots
            else []
        )
        filesystem = FileSystem[None](root_dir=root, allowed_patterns=patterns)
        if attachments is not None:
            relative = escape(str(attachments.relative_to(root)))
            filesystem.read_only_patterns = [
                *filesystem.read_only_patterns,
                relative,
                relative + "/**",
            ]
        return [
            HabitatWorkspace[None](invocation),
            *(
                [
                    Capability[None](
                        id="dependency-environments",
                        instructions=invocation.habitat.environment_instruction,
                    )
                ]
                if invocation.habitat.mounts["environments"] is not None
                else []
            ),
            *(
                [
                    Capability[None](
                        id="workspace-projects", instructions=invocation.project_context
                    )
                ]
                if invocation.additional_dirs
                else []
            ),
            RepoContext[None](expose_inventory_tool=True),
            Toolset(ApprovalRequiredToolset(wrapped=filesystem.get_toolset())),
            Toolset(
                ApprovalRequiredToolset(
                    wrapped=Shell[None](
                        # A repo's own `AGENTS.md` reaches this agent as instructions,
                        # and now those instructions have a shell. The provider keys
                        # this process runs on are not the project's to spend.
                        denied_env_patterns=LLM_API_KEY_ENV_PATTERNS,
                    ).get_toolset()
                )
            ),
        ]

    async def __aenter__(self) -> Self:
        # A capability holding warm resources of its own (the per-user GitHub MCP
        # sessions) opens for the tentacle's lifetime, so the copies serving individual
        # runs find them warm.
        for capability in (*self.capabilities, *self.user_scoped_capabilities):
            if isinstance(capability, AbstractAsyncContextManager):
                await self._exit_stack.enter_async_context(capability)
        # Warming runs behind the tentacle, not in front of it: entering returns
        # immediately, so the host never waits on an MCP server and the agent takes
        # messages from its first moment — a run that lands before warming finishes
        # enters the cold toolsets inside its own run (reference-counted) and pays
        # the listing latency once.
        self.warm_task = asyncio.create_task(self.warm())
        return await super().__aenter__()

    async def warm(self) -> None:
        # Warm the operator MCP toolsets, all concurrently — cost is the slowest
        # server, not the sum. Opening the session and priming `tools/list` (the
        # first run would otherwise block on a multi-second listing) keeps a warm
        # reference for the tentacle's lifetime; the agent enter below reuses it
        # (reference-counted). Each server's own connect budget rides on its toolset
        # as `init_timeout`; this bound only keeps one stuck server warming forever.
        servers: list[MCPToolset[None]] = []

        def collect(candidate: AbstractToolset[None]) -> None:
            if isinstance(candidate, MCPToolset):
                servers.append(candidate)

        async def warm_toolset(
            toolset: AbstractToolset[None], servers: list[MCPToolset[None]]
        ) -> None:
            try:
                with inkling_logfire.span(
                    "inkling.warm_mcp_tools",
                    mcp_servers=[server.id for server in servers],
                ):
                    await asyncio.wait_for(
                        self._exit_stack.enter_async_context(toolset),
                        timeout=MCP_WARM_TIMEOUT,
                    )
                    await asyncio.wait_for(
                        asyncio.gather(
                            *(server.list_tools() for server in servers),
                            return_exceptions=True,
                        ),
                        timeout=MCP_WARM_TIMEOUT,
                    )
            except Exception:
                logger.warning(
                    "Agent %s: failed to warm MCP server(s) %s at startup; "
                    "runs will reconnect on demand",
                    self.id,
                    [server.id for server in servers],
                    exc_info=True,
                )

        warmable: list[tuple[AbstractToolset[None], list[MCPToolset[None]]]] = []
        for toolset in self.toolsets:
            servers.clear()
            toolset.apply(collect)
            if servers:
                warmable.append((toolset, list(servers)))
        await asyncio.gather(
            *(warm_toolset(toolset, servers) for toolset, servers in warmable)
        )
        # Enter the wrapped agent once for the tentacle's lifetime so any toolset it
        # holds that was not warmed above (e.g. one passed directly rather than via
        # `toolsets=`) opens too and the agent stays warm; already-open servers
        # refcount instantly.
        try:
            await asyncio.wait_for(
                self._exit_stack.enter_async_context(self.agent),
                timeout=MCP_WARM_TIMEOUT,
            )
        except Exception:
            logger.warning(
                "Agent %s: failed to warm agent session at startup "
                "(a stuck MCP server times out here); runs will reconnect on demand",
                self.id,
                exc_info=True,
            )

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        try:
            await super().__aexit__(exc_type, exc_value, traceback)
        finally:
            # Settle warming before the stack unwinds: an exit racing a half-opened
            # toolset would close sessions the warm task is still entering.
            if self.warm_task is not None:
                self.warm_task.cancel()
                try:
                    await self.warm_task
                except asyncio.CancelledError:
                    pass
                self.warm_task = None
            await self._exit_stack.aclose()

    async def resolve_conversation(
        self,
        thread_id: UUID7,
        *,
        conversation_address: ChannelAddress,
        conversation_id: UUID7 | None = None,
    ) -> Conversation:
        """Load the effective context Inkling passes to Pydantic AI."""
        if conversation_id is None:
            owner = await self.conversations.ensure(
                thread_id, agent_tentacle_id=self.id, with_runs=False
            )
            conversation_id = owner.id
        conversation = await self.conversations.get(
            conversation_id, with_runs=False, with_messages=True
        )
        self.check_conversation(conversation, thread_id=thread_id)
        return conversation

    @overload
    async def run(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_address: ChannelAddress | None = None,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: None = None,
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[None] = None,
        deps: None = None,
        model_settings: AgentModelSettings[None] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[None] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[None]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[None]] | None = None,
        event_stream_handler: EventStreamHandler[None] | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> AgentRunResult[InklingOutput]: ...

    @overload
    async def run(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_address: ChannelAddress | None = None,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: OutputSpec[RunOutputDataT],
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[None] = None,
        deps: None = None,
        model_settings: AgentModelSettings[None] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[None] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[None]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[None]] | None = None,
        event_stream_handler: EventStreamHandler[None] | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> AgentRunResult[RunOutputDataT]: ...

    async def run(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_address: ChannelAddress | None = None,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: OutputSpec[RunOutputDataT] | None = None,
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[None] = None,
        deps: None = None,
        model_settings: AgentModelSettings[None] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[None] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[None]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[None]] | None = None,
        event_stream_handler: EventStreamHandler[None] | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> AgentRunResult[InklingOutput | RunOutputDataT]:
        result: AgentRunResult[InklingOutput | RunOutputDataT] | None = None
        async for event in self.iter_graph_events(
            user_prompt=user_prompt,
            conversation_address=conversation_address,
            invocation=invocation,
            source_thread_address=source_thread_address,
            source_thread_message_ids=source_thread_message_ids,
            run_name=run_name,
            output_type=output_type,
            deferred_tool_results=deferred_tool_results,
            deferred_suspender=deferred_suspender,
            model=model,
            effort=effort,
            interactive=interactive,
            instructions=instructions,
            deps=deps,
            model_settings=model_settings,
            usage_limits=usage_limits,
            metadata=metadata,
            output_retries=output_retries,
            infer_name=infer_name,
            toolsets=toolsets,
            builtin_tools=builtin_tools,
            # The tentacle's own capabilities ride every plain run; only
            # `subagent_run` mounts a caller-chosen set instead.
            capabilities=[*self.capabilities, *(capabilities or [])],
            spec=spec,
        ):
            if isinstance(event, AgentRunResultEvent):
                result = event.result
        if result is None:
            raise RuntimeError("react graph completed without an AgentRunResult")
        return result  # ty: ignore[unsound-return]

    async def subagent_run(
        self,
        user_prompt: str,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        run_name: str | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        instructions: str | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
    ) -> AgentRunResult[InklingOutput]:
        """The subagent contract, inkling-shaped: on top of the base policy
        (addressed conversation, non-interactive), the run mounts the tentacle's
        own capabilities and whatever its spawner adds — the same set a plain run
        gets. An accomplice calls the same tools and answers over the same
        ledgers, so what bounds one bounds the other; `interactive=False` is what
        makes the human-facing ones (ask, approvals) decline in-process rather
        than park a batch nothing resumes."""
        result: AgentRunResult[InklingOutput] | None = None
        async for event in self.iter_graph_events(
            user_prompt=user_prompt,
            conversation_address=conversation_address,
            invocation=invocation,
            interactive=False,
            run_name=run_name,
            model=model,
            effort=effort,
            instructions=instructions,
            capabilities=[*self.capabilities, *(capabilities or [])],
        ):
            if isinstance(event, AgentRunResultEvent):
                result = event.result
        if result is None:
            raise RuntimeError("react graph completed without an AgentRunResult")
        return result  # ty: ignore[unsound-return]

    @overload
    def run_stream_events(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_address: ChannelAddress | None = None,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: None = None,
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[None] = None,
        deps: None = None,
        model_settings: AgentModelSettings[None] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[None] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[None]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[None]] | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> ReactEventStream[InklingOutput]: ...

    @overload
    def run_stream_events(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_address: ChannelAddress | None = None,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: OutputSpec[RunOutputDataT],
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[None] = None,
        deps: None = None,
        model_settings: AgentModelSettings[None] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[None] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[None]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[None]] | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> ReactEventStream[RunOutputDataT]: ...

    def run_stream_events(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_address: ChannelAddress | None = None,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: OutputSpec[RunOutputDataT] | None = None,
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[None] = None,
        deps: None = None,
        model_settings: AgentModelSettings[None] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[None] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[None]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[None]] | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> ReactEventStream[InklingOutput | RunOutputDataT]:
        return ReactEventStream(
            self.iter_graph_events(
                user_prompt=user_prompt,
                conversation_address=conversation_address,
                invocation=invocation,
                source_thread_address=source_thread_address,
                source_thread_message_ids=source_thread_message_ids,
                run_name=run_name,
                output_type=output_type,
                deferred_tool_results=deferred_tool_results,
                deferred_suspender=deferred_suspender,
                model=model,
                effort=effort,
                interactive=interactive,
                instructions=instructions,
                deps=deps,
                model_settings=model_settings,
                usage_limits=usage_limits,
                metadata=metadata,
                output_retries=output_retries,
                infer_name=infer_name,
                toolsets=toolsets,
                builtin_tools=builtin_tools,
                capabilities=[*self.capabilities, *(capabilities or [])],
                spec=spec,
            )
        )

    @overload
    def iter_graph_events(
        self,
        *,
        user_prompt: str | Sequence[UserContent] | None,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_address: ChannelAddress | None = None,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: None = None,
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[None] = None,
        deps: None = None,
        model_settings: AgentModelSettings[None] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[None] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[None]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[None]] | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> AsyncGenerator[ReactStreamEvent[InklingOutput], None]: ...

    @overload
    def iter_graph_events(
        self,
        *,
        user_prompt: str | Sequence[UserContent] | None,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_address: ChannelAddress | None = None,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: OutputSpec[RunOutputDataT] | None,
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[None] = None,
        deps: None = None,
        model_settings: AgentModelSettings[None] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[None] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[None]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[None]] | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> AsyncGenerator[ReactStreamEvent[InklingOutput | RunOutputDataT], None]: ...

    async def iter_graph_events(
        self,
        *,
        user_prompt: str | Sequence[UserContent] | None,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_address: ChannelAddress | None = None,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: OutputSpec[RunOutputDataT] | None = None,
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[None] = None,
        deps: None = None,
        model_settings: AgentModelSettings[None] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[None] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[None]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[None]] | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> AsyncGenerator[
        ReactStreamEvent[InklingOutput | RunOutputDataT],
        None,
    ]:
        conversation = invocation.conversation
        self.check_conversation(conversation, thread_id=invocation.thread_id)
        resolved_run_name = run_name or "react"
        # Inkling exposes Pydantic AI's unified scale; the adapter translates it
        # to native effort settings or token budgets for the selected model.
        if effort is not None:
            if callable(model_settings):
                raise ValueError(
                    "effort cannot be combined with callable model_settings"
                )
            model_settings = merge_model_settings(
                model_settings,
                ModelSettings(thinking=thinking_effort_adapter.validate_python(effort)),
            )
        react_output_type: OutputSpec[InklingOutput | RunOutputDataT] = (
            [str, list[MessageSegment], DeferredToolRequests]
            if output_type is None
            else output_type
        )

        capabilities = [*(capabilities or []), InklingUploads()]
        home = invocation.workspace.home
        if home is None and isinstance(invocation.habitat, ManagedHabitat):
            raise ValueError("Managed memory requires a home volume")
        if home is not None:
            capabilities.append(
                Memory(
                    HabitatMemoryStore(
                        str(invocation.habitat.path(home) / ".inkling/memory"),
                        HabitatWorkspaceBackend(invocation)
                        if isinstance(invocation.habitat, ManagedHabitat)
                        else LocalWorkspaceBackend(
                            str(invocation.habitat.path(home)),
                            env=invocation.habitat.environment,
                        ),
                        home.storage.lock,
                    ),
                    injection_errors="raise",
                )
            )
        # The core owns the session; the agent receives only its MCP connection.
        octomate_session = self.octomate.gateway.get(conversation.id)
        profile = (
            octomate_session.user_profile if octomate_session is not None else None
        )
        if profile is not None and profile.user_id is not None:
            key = await self.runtime_api_key(profile.user_id)
            if key is None or key.bearer is None:
                raise ValueError("Inkling MCP tools require configured authentication")
            if octomate_session is None or octomate_session.conversation_id is None:
                raise ValueError("Inkling MCP tools require a core-owned conversation")
            deployment = self.octomate.config
            client: MCPToolset[None] = MCPToolset(
                str(
                    URL(
                        scheme="http",
                        host="127.0.0.1"
                        if deployment.host.is_unspecified
                        else str(deployment.host),
                        port=deployment.port,
                        path=OCTOMATE_MCP_PATH,
                    )
                ),
                id="octomate",
                headers={
                    "Authorization": f"Bearer {key.bearer.get_secret_value()}",
                    CONVERSATION_HEADER: str(octomate_session.conversation_id),
                },
                process_tool_call=OctomateTools.call,
                max_retries=2,
            )
            capabilities.extend(OctomateTools.capabilities(client))
        cancellation = CancellationToken()

        async def interrupt() -> None:
            cancellation.cancel()

        graph_deps = ReactDeps[InklingOutput | RunOutputDataT, None](
            agent=self.agent,
            conversation_manager=self.conversation_manager,
            thread_manager=self.threads,
            agent_deps=deps,
            cancellation_token=cancellation,
            choose_resolvers=InklingDeferrals(
                interactive=interactive,
                configured=self.permission_mode,
                fallback=self.deferred_resolver,
            ),
            suspender=deferred_suspender,
            output_type=react_output_type,
            run_name=resolved_run_name,
            parent_run_id=invocation.parent_run_id,
            parent_tool_call_id=invocation.parent_tool_call_id,
            cwd=Path(invocation.cwd),
            model=model,
            permission_mode=self.permission_mode,
            instructions=instructions,
            model_settings=model_settings,
            usage_limits=usage_limits or UsageLimits(request_limit=self.request_limit),
            metadata=metadata,
            output_retries=output_retries,
            infer_name=infer_name,
            toolsets=toolsets,
            builtin_tools=builtin_tools,
            capabilities=capabilities,
            spec=spec,
        )
        state = ReactState(
            conversation_address=conversation_address,
            conversation=conversation,
            source_thread_address=source_thread_address,
            source_thread_message_ids=list(source_thread_message_ids or []),
        )
        start_node = (
            ResumeTurn(deferred_results=deferred_tool_results)
            if deferred_tool_results is not None
            else StartTurn(user_prompt=user_prompt)
        )
        with inkling_logfire.span(
            "AgentTentacle {agent_id} {run_name} [{conversation_address}]",
            agent_id=self.id,
            run_name=resolved_run_name,
            conversation_address=str(conversation_address),
        ):
            naming_task: asyncio.Task[None] | None = None
            if user_prompt and deferred_tool_results is None:
                naming_model = self.naming_model or model or self.agent.model
                if naming_model is None:
                    raise ValueError("session naming requires a model")
                naming_task = asyncio.create_task(
                    self.sync_session_name(
                        conversation, user_prompt, model=naming_model
                    )
                )
            handling = invocation.interruption.handling(interrupt)
            await handling.__aenter__()
            try:
                workspace = (
                    invocation.habitat.scope(
                        Path(invocation.cwd),
                        additional_dirs=tuple(
                            Path(path) for path in invocation.additional_dirs
                        ),
                    )
                    if invocation.project is not None
                    and isinstance(invocation.habitat, WorkspaceHabitat)
                    else nullcontext(invocation.habitat)
                )
                async with (
                    workspace as habitat,
                    ReactEventStream(
                        iter_react_graph_events(
                            start_node, state=state, deps=graph_deps
                        )
                    ) as events,
                ):
                    if invocation.project is not None:
                        graph_deps.capabilities = [
                            *capabilities,
                            *self.workspace_capabilities(
                                replace(invocation, habitat=habitat)
                            ),
                        ]
                    yield RunReadyEvent()
                    async for event in events:
                        yield event
                if naming_task is not None:
                    await naming_task
            except RunCancelled as error:
                raise RunInterrupted from error
            finally:
                await handling.__aexit__(None, None, None)
                if naming_task is not None:
                    naming_task.cancel()
                    await asyncio.gather(naming_task, return_exceptions=True)

    async def sync_session_name(
        self,
        conversation: Conversation,
        user_prompt: str | Sequence[UserContent],
        *,
        model: Model | str,
    ) -> None:
        """Name prior context and the new prompt alongside the foreground graph."""
        thread = await self.threads.get(conversation.thread_id, with_messages=False)
        if thread is None:
            raise ValueError(f"unknown thread {conversation.thread_id}")
        if thread.kind in {"group", "dm"} and thread.parent_thread_id is None:
            return
        messages = [
            *conversation.messages,
            ModelRequest(parts=[UserPromptPart(user_prompt)]),
        ]
        digest = conversation_text(messages)[-2400:]
        if not digest.strip():
            return
        prompt = (
            f"Previous title: {conversation.name or ''}\n"
            f"Current conversation tail:\n{digest}"
        )
        try:
            async with asyncio.timeout(30):
                named = await generate_name(
                    model=model,
                    prompt=prompt,
                )
        except Exception:
            # Naming is decorative; its failure must not fail the foreground run.
            # Cancellation still propagates to the caller.
            logger.warning(
                "Inkling session naming failed for %s", conversation.id, exc_info=True
            )
            return
        title = " ".join(named.title.split()[:8])
        await self.conversation_manager.set_name(conversation, title)
        if conversation.parent_conversation_id is not None:
            return
        await self.threads.rename(thread, title)
