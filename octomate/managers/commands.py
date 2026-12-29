"""Command discovery and guarded execution for host-authorized contexts."""

import asyncio
import logging
import uuid
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from dataclasses import replace
from typing import Any, ClassVar, NamedTuple

from cachetools import LRUCache
from pydantic_ai import AgentCapability

from octomate.config.channels import FastapiChannelConfig
from octomate.managers.base import Manager
from octomate.managers.conversation import ConversationManager
from octomate.managers.files import FileManager
from octomate.managers.gateway import GatewayManager, OctomateSession
from octomate.managers.invocation import (
    Interruption,
    InvocationManager,
    ResolvedPreferences,
)
from octomate.managers.thread import ThreadManager
from octomate.managers.user import UserManager
from octomate.managers.volumes import VolumeManager
from octomate.managers.workspaces import WorkspaceManager
from octomate.schemas.commands import (
    CommandCatalog,
    CommandContext,
    CommandDescriptor,
    CommandError,
    CommandIntent,
    CommandOutcome,
    CommandResult,
)
from octomate.schemas.segments import TextSegment
from octomate.schemas.thread import Thread, ThreadCommand, ThreadKey
from octomate.schemas.user import UserProfile
from octomate.tentacles.agent import AgentDeps, AgentTentacle
from octomate.tentacles.base import Tentacle
from octomate.tentacles.channel import ChannelTentacle
from octomate.tentacles.deferred import DeferredSuspender
from octomate.tentacles.stream import ReactStreamEvent

logger = logging.getLogger(__name__)


class CommandCatalogKey(NamedTuple):
    """One user's agent catalog, before or after a conversation exists."""

    user_id: uuid.UUID
    agent_id: str
    conversation_id: uuid.UUID | None


class ValidatedCommand(NamedTuple):
    """Authorized command inputs, valid while the validation scope remains open."""

    surface: Thread | None
    profile: UserProfile
    descriptor: CommandDescriptor
    context: CommandContext
    prepared: ResolvedPreferences | None = None


class CommandManager(Manager):
    """Keep one LRU catalog per user, agent and conversation until invalidated.

    Callers must resolve and authorize a fresh context before every lookup, even
    a cache hit. Adapters must call `invalidate` on runtime reconnects and
    catalog-change events. Context changes replace the existing catalog and
    discard its pending result. Discovery errors are explicit, never empty lists.
    """

    capacity: ClassVar[int] = 256
    timeout: ClassVar[float] = 10.0

    catalogs: LRUCache[CommandCatalogKey, CommandCatalog]
    probes: dict[CommandCatalogKey, asyncio.Task[CommandCatalog]]
    tentacles: dict[str, Tentacle]
    conversations: ConversationManager
    files: FileManager
    gateway: GatewayManager
    invocations: InvocationManager
    threads: ThreadManager
    users: UserManager
    volumes: VolumeManager
    workspaces: WorkspaceManager

    def __init__(
        self,
        *,
        tentacles: dict[str, Tentacle],
        conversations: ConversationManager,
        files: FileManager,
        gateway: GatewayManager,
        invocations: InvocationManager,
        threads: ThreadManager,
        users: UserManager,
        volumes: VolumeManager,
        workspaces: WorkspaceManager,
    ) -> None:
        self.tentacles = tentacles
        self.conversations = conversations
        self.files = files
        self.gateway = gateway
        self.invocations = invocations
        self.threads = threads
        self.users = users
        self.volumes = volumes
        self.workspaces = workspaces
        self.catalogs = LRUCache(maxsize=self.capacity)
        self.probes = {}

    async def discover(
        self,
        agent: AgentTentacle[Any, Any],
        context: CommandContext,
        *,
        refresh: bool = False,
    ) -> CommandCatalog:
        """Read or refresh a catalog, sharing active discovery in the same context.

        Loading and failed results are reprobed on the next lookup. Canceling one
        caller leaves shared discovery alive under its timeout. New composers
        share a catalog per user and agent while their contexts match.
        """
        conversation = context.conversation
        if context.agent_id != agent.id or (
            conversation is not None and conversation.agent_tentacle_id != agent.id
        ):
            raise ValueError("command context belongs to another agent")

        key = CommandCatalogKey(
            user_id=context.user_id,
            agent_id=context.agent_id,
            conversation_id=conversation.id if conversation is not None else None,
        )
        while True:
            catalog = self.catalogs.get(key)
            task = self.probes.get(key)
            if catalog is not None and catalog.context.matches(context):
                if task is not None and not task.done():
                    return (await asyncio.shield(task)).snapshot()
                if not refresh and catalog.status not in {"loading", "failed"}:
                    return catalog.snapshot()
            if task is None or task.done():
                break
            self.catalogs.pop(key, None)
            if not task.cancelling():
                task.cancel()
            await asyncio.shield(asyncio.gather(task, return_exceptions=True))
        self.catalogs.pop(key, None)
        catalog = CommandCatalog(context=context, status="loading").snapshot()
        task = asyncio.create_task(self.probe(agent, catalog))
        self.probes[key] = task
        self.catalogs[key] = catalog

        def complete(task: asyncio.Task[CommandCatalog]) -> None:
            if self.probes.get(key) is task:
                del self.probes[key]

        task.add_done_callback(complete)
        return (await asyncio.shield(task)).snapshot()

    async def probe(
        self, agent: AgentTentacle[Any, Any], catalog: CommandCatalog
    ) -> CommandCatalog:
        """Replace a loading catalog only while it still represents this discovery."""
        context = catalog.context
        key = CommandCatalogKey(
            user_id=context.user_id,
            agent_id=context.agent_id,
            conversation_id=context.conversation.id
            if context.conversation is not None
            else None,
        )
        try:
            async with asyncio.timeout(self.timeout):
                result = await agent.probe_commands(context)
                if not result.context.matches(context):
                    raise ValueError("command catalog belongs to another context")
                result = result.snapshot()
                descriptors = {
                    entry
                    for entry in result.descriptors
                    if entry.name.casefold() != "goal"
                }
                if descriptors != result.descriptors:
                    result.descriptors = descriptors
                    result.limitations.append(
                        "Goal commands are excluded until automatic continuation is supported."
                    )
        except asyncio.CancelledError:
            if self.catalogs.get(key) is not catalog:
                return CommandCatalog(context=context, status="loading")
            raise
        except Exception:
            logger.exception("Command discovery failed for agent %s", agent.id)
            result = CommandCatalog(
                context=context,
                status="failed",
                message="Command discovery failed; refresh to retry.",
            )
        if self.catalogs.get(key) is not catalog:
            return CommandCatalog(context=context, status="loading")
        self.catalogs[key] = result
        return result

    @asynccontextmanager
    async def validate(
        self,
        agent: AgentTentacle[Any, Any],
        context: CommandContext,
        intent: CommandIntent,
        *,
        delivery_id: str,
        session: OctomateSession | None = None,
        prepared: ResolvedPreferences | None = None,
    ) -> AsyncGenerator[ValidatedCommand | CommandOutcome]:
        """Hold the turn guard while validating a delivery and its execution.

        Refresh the catalog, then check access and current context. Ownership is
        admitted at request or signal entry. Refusals and matching retries yield
        their outcome. Otherwise yield a ValidatedCommand with the authorized
        surface, profile and descriptor. Before a conversation exists the surface
        may be absent and its profile is transient. Prepare user
        capabilities and call `execute` inside this scope; validation never dispatches
        a command. The guard remains held through the caller's runtime cleanup.
        """
        if not delivery_id:
            raise ValueError("command deliveries require a delivery_id")
        conversation_id = context.conversation.id if context.conversation else None
        if session is not None and (
            session.conversation_id != conversation_id
            or session.current_agent_id != agent.id
        ):
            raise ValueError("gateway session belongs to another command context")
        if conversation_id is not None and conversation_id in self.gateway.sessions:
            yield CommandError(
                status="busy", message="This conversation already has an active turn."
            )
            return
        async with self.gateway.driving(session, conversation_id=conversation_id):
            if prepared is None:
                prepared = await self.invocations.prepare(
                    context.user_id, {agent.id: agent}, {}
                )
            preferences = prepared.agents[agent.id]
            models = prepared.catalogs[agent.id]
            if not isinstance(preferences, str):
                selection = preferences["habitat"]
                context = replace(
                    context,
                    profile=(selection.name, selection.mode),
                    provider=preferences.get("provider"),
                )
            catalog = await self.discover(agent, context, refresh=True)
            channel = self.tentacles.get(context.address.channel_tentacle_id)
            if (
                not isinstance(channel, ChannelTentacle)
                or self.tentacles.get(context.agent_id) is not agent
                or agent.id not in channel.agent_ids
            ):
                yield CommandError(
                    status="unavailable",
                    message="The command agent is unavailable on this channel.",
                )
                return
            profile = await self.users.profile(channel.id, context.address.user_id)
            new_composer = (
                conversation_id is None
                and isinstance(channel.config, FastapiChannelConfig)
                and context.address.user_id
                == context.address.chat_id
                == str(context.user_id)
                and context.address.channel_thread_id is None
            )
            if profile is None and new_composer:
                profile = UserProfile(
                    channel_tentacle_id=channel.id,
                    channel_user_id=context.address.user_id,
                    user_id=context.user_id,
                )
            if profile is None or profile.user_id != context.user_id:
                yield CommandError(
                    status="unavailable", message="The command surface is unavailable."
                )
                return
            surface = None
            current = context
            defaults = preferences if isinstance(preferences, dict) else {}
            route_matches = True
            if conversation_id is not None:
                surface = await self.threads.get(
                    ThreadKey.model_validate(context.address),
                    with_messages=False,
                    user_id=context.user_id,
                )
                try:
                    conversation = await self.conversations.get(
                        conversation_id, with_runs=False
                    )
                except ValueError:
                    conversation = None
                thread = surface
                if (
                    surface is not None
                    and conversation is not None
                    and conversation.thread_id != surface.id
                ):
                    thread = await self.threads.get(
                        conversation.thread_id, with_messages=False
                    )
                if (
                    conversation is None
                    or thread is None
                    or surface is None
                    or (thread.parent_thread_id or thread.id) != surface.id
                ):
                    yield CommandError(
                        status="unavailable",
                        message="The command conversation is unavailable.",
                    )
                    return
                route_matches = (
                    conversation.agent_tentacle_id == agent.id
                    and not conversation.subagent_id
                    and surface.active_agent_tentacle_id == agent.id
                )
                project = await thread.project
                if project is not None:
                    volume = await self.volumes.get(context.user_id, project.volume_id)
                else:
                    volume = await self.volumes.get(
                        context.user_id, thread_id=thread.id, usage="tree"
                    )
                current = replace(
                    context,
                    conversation=conversation,
                    cwd=volume.path if volume is not None else None,
                    model=conversation.model or defaults.get("model"),
                    permission_mode=conversation.permission_mode
                    or defaults.get("permission_mode"),
                )
            try:
                # Rejected runtimes have no catalog. Only runtime commands need
                # the rejection, once we know the descriptor and delivery.
                if not isinstance(preferences, str):
                    current = replace(
                        current, model=models.select(agent.id, current.model)
                    )
                agent.check_permission_mode(current.permission_mode)
            except ValueError:
                current = None
            if current is None or not route_matches or not context.matches(current):
                yield CommandError(
                    status="stale",
                    message="The command context changed; discover commands again.",
                )
                return
            recorded = (
                await self.threads.find_message(surface.id, delivery_id, "inbound")
                if surface is not None
                else None
            )
            if recorded is not None:
                if (
                    not isinstance(recorded, ThreadCommand)
                    or recorded.sender_id != profile.id
                    or recorded.conversation_id != conversation_id
                    or recorded.agent_tentacle_id != agent.id
                    or recorded.intent != intent
                ):
                    yield CommandError(
                        status="failed",
                        message="This delivery ID already identifies another request.",
                    )
                    return
                yield recorded.outcome or CommandError(
                    status="failed",
                    message="This command delivery was already accepted, but no outcome "
                    "was recorded; its effects may already have occurred.",
                )
                return
            descriptors = {
                descriptor.id: descriptor for descriptor in catalog.descriptors
            }
            match descriptors.get(intent.command_id):
                case _ if catalog.status != "ready":
                    yield CommandError(
                        status="stale"
                        if catalog.status == "loading"
                        else catalog.status,
                        message=catalog.message
                        or "The command catalog changed; discover it again.",
                    )
                case None:
                    yield CommandError(
                        status="unknown", message="This command is no longer available."
                    )
                case CommandDescriptor(unavailable_reason=str() as reason):
                    yield CommandError(status="unavailable", message=reason)
                case CommandDescriptor(requires_conversation=True) if (
                    conversation_id is None
                ):
                    yield CommandError(
                        status="unavailable",
                        message="This command requires an existing conversation.",
                    )
                case descriptor if (
                    intent.attachments and descriptor.accepts_attachments is not True
                ):
                    yield CommandError(
                        status="unsupported",
                        message="This command does not declare attachment support.",
                    )
                case _ if self.files.too_many_attachments(intent.attachments):
                    yield CommandError(status="failed", message="Too many attachments")
                case descriptor if (
                    descriptor.control is None
                    and not agent.needs_invocation(descriptor)
                ):
                    yield ValidatedCommand(surface, profile, descriptor, context)
                case _ if isinstance(preferences, str):
                    yield CommandError(status="failed", message=preferences)
                case CommandDescriptor(control="status" | "reasoning") as descriptor:
                    model = context.model
                    if model is None and conversation_id is not None:
                        model = await self.conversations.latest_model(conversation_id)
                    model = model or models.default_model
                    status = descriptor.control == "status"
                    effort = None if status else intent.arguments.strip() or None
                    try:
                        if status or effort is not None:
                            effort = await self.invocations.resolve_effort(
                                agent,
                                context.conversation,
                                model=model,
                                effort=effort,
                                preferences=preferences,
                                catalog=models,
                            )
                    except ValueError as error:
                        yield CommandError(status="unsupported", message=str(error))
                        return
                    yield ValidatedCommand(
                        surface,
                        profile,
                        descriptor,
                        replace(context, model=model, effort=effort),
                    )
                case descriptor:
                    yield ValidatedCommand(
                        surface, profile, descriptor, context, prepared
                    )

    @asynccontextmanager
    async def execute[OutputT, DepsT: AgentDeps](
        self,
        agent: AgentTentacle[OutputT, DepsT],
        intent: CommandIntent,
        validated: ValidatedCommand,
        *,
        delivery_id: str,
        interruption: Interruption | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        capabilities: list[AgentCapability[DepsT]] | None = None,
    ) -> AsyncGenerator[CommandOutcome | AsyncGenerator[ReactStreamEvent[OutputT]]]:
        """Record and execute a delivery inside its successful `validate` scope.

        Validation and user preparation belong to the caller. Persist the receipt
        before native dispatch, prepare the declared invocation resources, and
        invalidate the catalog on exit. Consume streamed events inside this
        context. Adapter cleanup and resource release finish before the outcome
        is recorded and before validation releases its guard.
        Without a conversation, dispatch produces only a direct outcome: no
        receipt, run or thread is created, and retries are not deduplicated.
        Direct adapter failures become failed outcomes; stream errors and
        cancellation propagate to the caller.
        """
        context = validated.context
        conversation = context.conversation
        surface = validated.surface
        profile = validated.profile

        receipt = None
        if conversation is not None:
            if surface is None:
                raise ValueError("A conversation command requires a validated thread")
            text = f"/{validated.descriptor.name}"
            if intent.arguments:
                text += f" {intent.arguments}"
            receipt_intent = intent.model_copy(deep=True)
            receipt = ThreadCommand(
                thread_id=surface.id,
                platform_message_id=delivery_id,
                direction="inbound",
                actor_kind="human",
                user_id=context.address.user_id,
                sender_id=profile.id,
                agent_tentacle_id=agent.id,
                conversation_id=conversation.id,
                intent=receipt_intent,
                segments=[
                    TextSegment(data={"text": text}),
                    *receipt_intent.attachments,
                ],
                message_text=text,
            )
            await self.threads.store_messages([receipt], surface)
        try:
            async with self.dispatch(
                agent,
                intent,
                validated,
                receipt_id=receipt.id if receipt is not None else None,
                interruption=interruption,
                deferred_suspender=deferred_suspender,
                capabilities=capabilities,
            ) as result:
                yield result
        finally:
            if conversation is not None:
                self.invalidate(conversation_id=conversation.id)
            else:
                self.invalidate(agent_id=agent.id)

    async def fork(
        self,
        agent: AgentTentacle[Any, Any],
        intent: CommandIntent,
        validated: ValidatedCommand,
    ) -> CommandOutcome:
        context = validated.context
        conversation = context.conversation
        if conversation is None or validated.prepared is None:
            raise ValueError("A fork requires a validated conversation")
        if intent.arguments.strip():
            return CommandError(
                status="unsupported", message="/fork takes no arguments."
            )
        if conversation.external_id is None:
            return CommandError(
                status="unavailable",
                message="Run this conversation before forking it.",
            )
        channel = self.tentacles[context.address.channel_tentacle_id]
        if not isinstance(channel, ChannelTentacle):
            raise ValueError("Forking requires a channel that can open a thread.")
        source = await self.threads.get(conversation.thread_id, with_messages=False)
        if source is None:
            raise FileNotFoundError("No conversation")
        destination = await channel.start_thread(
            channel.parent_address(context.address),
            self.threads.fork_title(conversation, source) or "Fork",
        )
        target = await self.threads.fork(
            agent,
            conversation,
            ThreadKey.model_validate(destination),
            sender=validated.profile,
            conversations=self.conversations,
            workspaces=self.workspaces,
            invocations=self.invocations,
            prepared=validated.prepared,
        )
        return CommandResult(
            segments=[
                TextSegment(
                    data={
                        "text": f"Forked into a new thread ({target.id}). Select it to continue; this conversation is unchanged."
                    }
                )
            ]
        )

    @asynccontextmanager
    async def dispatch[OutputT, DepsT: AgentDeps](
        self,
        agent: AgentTentacle[OutputT, DepsT],
        intent: CommandIntent,
        validated: ValidatedCommand,
        *,
        receipt_id: uuid.UUID | None,
        interruption: Interruption | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        capabilities: list[AgentCapability[DepsT]] | None = None,
    ) -> AsyncGenerator[CommandOutcome | AsyncGenerator[ReactStreamEvent[OutputT]]]:
        """Own native dispatch through cleanup, then record its terminal outcome."""
        context = validated.context
        interrupted = CommandError(
            status="failed",
            message="Command execution did not finish; its effects may already have occurred.",
        )
        outcome: CommandOutcome = interrupted
        streaming = False
        completed = asyncio.Event()

        async def forward(
            stream: AsyncGenerator[CommandOutcome | ReactStreamEvent[OutputT]],
            first_event: ReactStreamEvent[OutputT],
        ) -> AsyncGenerator[ReactStreamEvent[OutputT]]:
            await self.files.resolve_reply_files(first_event, invocation)
            yield first_event
            async for event in stream:
                if isinstance(event, CommandResult | CommandError):
                    raise RuntimeError(
                        "An agent command stream yielded a direct outcome"
                    )
                await self.files.resolve_reply_files(event, invocation)
                yield event
            completed.set()

        try:
            async with AsyncExitStack() as resources:
                invocation = None
                if validated.prepared is not None and agent.needs_invocation(
                    validated.descriptor
                ):
                    if validated.surface is None or context.conversation is None:
                        raise ValueError("A runtime command requires a conversation")
                    preferences = validated.prepared.agents[agent.id]
                    if isinstance(preferences, str):
                        raise ValueError(preferences)
                    invocation = await resources.enter_async_context(
                        self.invocations.invoke(
                            agent,
                            thread=validated.surface,
                            conversation=context.conversation,
                            owner_id=context.user_id,
                            preferences=preferences,
                            catalog=validated.prepared.catalogs[agent.id],
                            model=context.model,
                            interruption=interruption,
                        )
                    )
                    await resources.enter_async_context(
                        self.gateway.bind_invocation(invocation)
                    )
                if validated.descriptor.control == "fork":
                    outcome = await self.fork(agent, intent, validated)
                else:
                    stream = agent.execute_command(
                        context,
                        intent,
                        invocation=invocation,
                        deferred_suspender=deferred_suspender,
                        capabilities=capabilities,
                    )
                    resources.push_async_callback(stream.aclose)
                    result = await anext(stream)
                    if isinstance(result, CommandResult | CommandError):
                        outcome = result
                    elif receipt_id is None:
                        outcome = CommandError(
                            status="failed",
                            message="The command adapter emitted a run without a conversation.",
                        )
                    else:
                        streaming = True
                        forwarded = await resources.enter_async_context(
                            aclosing(forward(stream, result))
                        )
                        yield forwarded
            if completed.is_set():
                outcome = CommandResult()
        except asyncio.CancelledError:
            outcome = interrupted
            raise
        except Exception:
            outcome = interrupted
            if streaming:
                raise
            logger.exception("Command execution failed for agent %s", agent.id)
            outcome = CommandError(
                status="failed",
                message="Command execution failed; its effects may already have occurred.",
            )
        finally:
            if receipt_id is not None:
                await self.threads.record_command_outcome(receipt_id, outcome)
        if not streaming:
            yield outcome

    def invalidate(
        self,
        *,
        agent_id: str | None = None,
        conversation_id: uuid.UUID | None = None,
    ) -> None:
        """Forget matching catalogs; pending results cannot repopulate them.

        No filters clears all. Invalidated waiters receive loading and must
        resolve context again before requesting another catalog.
        """
        for key in list(self.catalogs):
            if agent_id is not None and key.agent_id != agent_id:
                continue
            if conversation_id is not None and key.conversation_id != conversation_id:
                continue
            del self.catalogs[key]

    async def close(self) -> None:
        """Cancel and drain discovery before the host shuts down its agents."""
        probes = list(self.probes.values())
        for task in probes:
            task.cancel()
        await asyncio.gather(*probes, return_exceptions=True)
        self.catalogs.clear()
