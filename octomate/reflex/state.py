"""Graph state, shared dependencies, orchestration and result variants."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncGenerator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, Any, Literal, TypeVar, overload

from anyio.abc import ObjectSendStream
from opentelemetry import trace
from pydantic import UUID7, AwareDatetime
from pydantic_ai import AgentCapability, AgentRunResult, AgentRunResultEvent
from pydantic_ai.tools import DeferredToolRequests
from pydantic_graph import BaseNode, End

from octomate.config.agents import AgentRouteModelName
from octomate.config.channels import AgentModelConfig
from octomate.events import (
    MessageSentEvent,
    ReflexPhaseChangedEvent,
    RunActivityChangedEvent,
    RunEndedEvent,
    RunErrorEvent,
    RunStartedEvent,
    to_wire,
)
from octomate.managers.conversation import ConversationManager
from octomate.managers.deferred import DeferredActionManager
from octomate.managers.gateway import GatewayManager, OctomateSession
from octomate.managers.habitat import Interruption, RunInterrupted
from octomate.managers.invocation import InvocationManager
from octomate.managers.thread import ThreadManager
from octomate.managers.user import UserManager
from octomate.managers.workspaces import WorkspaceManager
from octomate.nerve import AgentTopic, Impulse, InvocationTopic
from octomate.reflex.suspender import ReflexSuspender
from octomate.schemas.commands import CommandError, CommandOutcome
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.segments import MarkdownSegment, MessageSegment, TextSegment
from octomate.schemas.thread import Thread, ThreadKey, ThreadMessage
from octomate.schemas.triage import (
    AgentRoute,
    AgentRouteKey,
    ResponseTargetMode,
    RunName,
    SchemeDecision,
    SummonDecision,
)
from octomate.schemas.user import AgentPreferenceMap, AgentPreferences, UserProfile
from octomate.signals import ContinueSignal, NativeGatewaySignal
from octomate.telemetry import reflex_logfire
from octomate.tentacles.acp.channel import AcpChannelTentacle
from octomate.tentacles.agent import AgentTentacle
from octomate.tentacles.base import Tentacle
from octomate.tentacles.channel import (
    ChannelOutput,
    ChannelTentacle,
    DMStrategy,
    ThreadStrategy,
)
from octomate.tentacles.feelers.output import split_reply
from octomate.tentacles.stream import ReactStreamEvent
from octomate.types.threads import KickOutcome

if TYPE_CHECKING:
    from octomate.reflex.nodes.scheme import Scheme
    from octomate.reflex.nodes.summon import Summon
    from octomate.reflex.nodes.teleport import Teleport

logger = logging.getLogger(__name__)


@dataclass
class ActiveReflex:
    started_at: AwareDatetime  # Admission time on the original thread surface.
    agent_id: str  # Executor receiving signals, including a queued continuation.
    interrupt_requested: bool = False  # Accepted stop intent prevents later handoff.
    # Each invocation accepts nudges on its own topic until React closes it.
    ready: asyncio.Future[InvocationTopic] = field(default_factory=asyncio.Future)
    asleep: asyncio.Future[KickOutcome] = field(default_factory=asyncio.Future)
    # A flat group shares its address across owners' tasks.
    owner_id: UUID7 | None = None


@dataclass(frozen=True)
class ResponseTarget:
    """Where a turn answers: the channel, the address on it, and how the reply is
    placed."""

    channel_id: str
    address: ChannelAddress | None = None
    dm_strategy: DMStrategy = "continuous"  # How a top-level DM starts work.
    # Routing only — how an inbound message is handled (`Route`). What this
    # channel can actually open lives on the channel itself, as `surfaces`.
    thread_strategy: ThreadStrategy = "main_only"
    mode: ResponseTargetMode = "main"

    @property
    def starts_task(self) -> bool:
        """Main-chat calls open tasks; continuous DMs reuse their conversation."""
        return self.address is not None and (
            self.address.chat_type == "group"
            or (self.address.chat_type == "dm" and self.dm_strategy == "thread")
        )

    def __str__(self) -> str:
        chat_type = self.address.chat_type if self.address else "unresolved"
        return (
            f"- {self.channel_id}: chat_type={chat_type}, mode={self.mode}, "
            f"dm_strategy={self.dm_strategy}, thread_strategy={self.thread_strategy}"
        )


@dataclass(frozen=True)
class PendingHandoff:
    """A handoff one node decided, as far as it is known before it lands: the source
    side. The target is what landing resolves — the decision's route, as the agent
    is actually mounted — so it is read there when the row is recorded, and
    nothing here could name it without risking a second, drifting copy.

    The source is who handed the conversation over, and where from as the row names
    it: the conversation the deciding turn ran in, the last model message in it and
    the run that left that message, read off the ledger rather than the run result
    because the row's foreign keys hold only for what was persisted. A native summon
    names its agent and nothing else, since the gateway cannot name the terminal
    session it came from; a route that pins a thread's owner names nobody."""

    source_agent_tentacle_id: str | None = None
    source_conversation_id: UUID7 | None = None
    source_run_id: str | None = None
    source_model_message_id: UUID7 | None = None

    async def land(
        self, deps: ReflexDeps, thread: Thread, decision: SummonDecision
    ) -> None:
        """Record this handoff on the chat `thread` belongs to, naming the agent
        and model `decision` resolved to, unless that chat already names them."""
        target_conversation = await deps.conversation_manager.ensure(
            thread.id, agent_tentacle_id=decision.agent_id, with_runs=False
        )
        chat = (
            thread
            if thread.kind == "group"
            else await deps.thread_manager.surface(thread)
        )
        model = decision.model or target_conversation.model
        latest = chat.latest_handoff
        if (
            latest is not None
            and latest.target_conversation_id == target_conversation.id
            and latest.to_agent_tentacle_id == decision.agent_id
            and latest.to_model == model
        ):
            return
        await deps.thread_manager.record_handoff(
            chat,
            source_agent_tentacle_id=self.source_agent_tentacle_id,
            to_agent_tentacle_id=decision.agent_id,
            to_model=model,
            reason=decision.reason,
            hint=decision.hint,
            brief=decision.brief,
            source_conversation_id=self.source_conversation_id,
            target_conversation_id=target_conversation.id,
            source_run_id=self.source_run_id,
            source_model_message_id=self.source_model_message_id,
        )


@dataclass
class ReflexResult:
    """A finished turn: the decision it ran on, where it answered, and the agent's
    result."""

    decision: SummonDecision | None
    target: ResponseTarget
    result: AgentRunResult[ChannelOutput] | None = None
    outcome: Literal["completed", "failed", "handed_off"] = "completed"


@dataclass
class DeferredResult:
    """A turn that stopped on deferred requests, and the batch they were parked
    as."""

    requests: DeferredToolRequests
    target: ResponseTarget
    # The name of the run that deferred — carried for observability. `str`, not
    # `RunName`, because on a re-present it is read back from the persisted batch.
    run_name: str
    result: AgentRunResult[Any]
    batch_id: UUID7 | None = None


type ReflexGraphResult = ReflexResult | DeferredResult | CommandOutcome
# The node a reflex graph is entered at — see `build_reflex_graph`.
ReflexEntryT = TypeVar(
    "ReflexEntryT",
    bound="BaseNode[ReflexState, ReflexDeps, ReflexGraphResult]",
)


@dataclass
class ReflexState:
    """All run-wide context for one reflex graph run.

    Admission resolves the execution thread before the graph starts. Nodes read
    that thread from state and carry only transition discriminators.
    """

    user_profile: UserProfile  # The caller whose identity this run carries.
    owner_id: UUID7 = field(
        init=False, repr=False
    )  # Set from a validated Gateway signal or session before an owned operation.

    source_target: ResponseTarget | None = None
    target: ResponseTarget | None = None
    run_name: RunName = "react"
    decision: SummonDecision | None = None
    selection: AgentRouteKey | None = None  # Selected agent and model.
    agent_preferences: AgentPreferenceMap = field(
        default_factory=dict, repr=False, kw_only=True
    )
    resolved_preferences: dict[str, AgentPreferences | str] = field(
        default_factory=dict, init=False, repr=False
    )
    conversation_id: uuid.UUID | None = None  # Current invocation's conversation.
    targets: dict[str, ResponseTarget] = field(default_factory=dict)
    summon_routes: list[AgentRoute] = field(default_factory=list)
    thread: Thread | None = None
    trigger_message: ThreadMessage | None = None  # Persisted incoming message.
    source_thread_address: ChannelAddress | None = None
    source_thread_message_ids: list[UUID7] = field(default_factory=list)
    # The handoff the next React records when it lands, or None when it records
    # none.
    handoff: PendingHandoff | None = None
    user_messages: list[ThreadMessage] = field(default_factory=list)
    chat_recap: str = ""
    continuation_prompt: str | None = None
    command_request_id: UUID7 | None = (
        None  # Command whose completion this reflex owes.
    )
    dispatched: bool = False  # A receiving agent now owns the rest of this reflex.
    interruption: Interruption = field(default_factory=Interruption)

    @property
    def user_prompt(self) -> str | None:
        if not self.user_messages:
            return self.continuation_prompt
        return ThreadManager.render_prompt(self.user_messages, recap=self.chat_recap)

    @property
    def execution_thread(self) -> Thread:
        """The admitted thread for an operation that requires an existing task."""
        if self.thread is None:
            raise ValueError("This operation requires an admitted execution thread")
        return self.thread

    def resolved_targets(self) -> tuple[ResponseTarget, ChannelAddress, ChannelAddress]:
        """Return the delivery target, its address and the address the turn came from."""
        target = self.target
        if target is None or target.address is None:
            raise ValueError("The reflex requires a destination address")
        source = self.source_target
        if source is None or source.address is None:
            raise ValueError("The reflex requires a source address")
        return target, target.address, source.address


@dataclass
class ReflexDeps:
    """Host dependencies and shared operations for a reflex run."""

    tentacles: dict[str, Tentacle]
    # No defaults for the managers: a deps object must carry the host's own — the
    # ledger, the conversations, the deferred actions, the gateway's live-session
    # registry — never private ones with their own identity or state.
    thread_manager: ThreadManager
    # For the bookkeeping a finished turn owes and the agent has no part in:
    # leaving the thread's workspace somewhere losing the directory cannot cost it.
    workspaces: WorkspaceManager
    conversation_manager: ConversationManager
    action_manager: DeferredActionManager
    users: UserManager
    invocations: InvocationManager
    gateway: GatewayManager
    # The graph's end of the nerve: what the kick does, sent as impulses.
    impulses: ObjectSendStream[Impulse]
    executor: str | None = (
        None  # Owning tentacle; None when exercising graph nodes directly.
    )
    origin: ChannelAddress | None = (
        None  # Surface that owns the reflex and receives follow-ups.
    )
    source: AsyncGenerator[ReactStreamEvent[ChannelOutput], None] | None = (
        None  # Attached event source for a native wake.
    )

    @property
    def channels(self) -> dict[str, ChannelTentacle[Any, Any]]:
        return {
            id: tentacle
            for id, tentacle in self.tentacles.items()
            if isinstance(tentacle, ChannelTentacle)
        }

    @property
    def agents(self) -> dict[str, AgentTentacle[Any, Any]]:
        return {
            id: tentacle
            for id, tentacle in self.tentacles.items()
            if isinstance(tentacle, AgentTentacle)
        }

    def resolve_target(
        self, address: ChannelAddress, *, mode: ResponseTargetMode = "main"
    ) -> ResponseTarget:
        """Resolve registered IM policies or a direct native/ACP endpoint."""
        match self.tentacles.get(address.channel_tentacle_id):
            case ChannelTentacle() as channel:
                return ResponseTarget(
                    channel_id=channel.id,
                    address=address,
                    dm_strategy=channel.dm_strategy,
                    thread_strategy=channel.thread_strategy,
                    mode=mode,
                )
            case AgentTentacle() | AcpChannelTentacle():
                return ResponseTarget(
                    channel_id=address.channel_tentacle_id,
                    address=address,
                    dm_strategy="continuous",
                    thread_strategy="main_only",
                    mode=mode,
                )
            case None:
                raise ValueError(
                    f"unknown response endpoint {address.channel_tentacle_id!r}"
                )
            case _:
                raise ValueError(
                    f"tentacle {address.channel_tentacle_id!r} cannot receive agent responses"
                )

    async def admit(
        self, thread: Thread | UUID7 | ThreadKey, *, owner_id: UUID7 | None
    ) -> Thread:
        """Load an execution thread and verify its owner before entering the graph."""
        if not isinstance(thread, Thread):
            found = await self.thread_manager.get(thread, with_messages=False)
            if found is None:
                raise ValueError("The task thread is unavailable")
            thread = found
        if thread.owner_id is None or thread.owner_id != owner_id:
            raise PermissionError("Only the thread owner may control this task")
        return thread

    @overload
    def channel(self, target: ResponseTarget) -> ChannelTentacle[Any, Any]: ...

    @overload
    def channel(self, target: str) -> ChannelTentacle[Any, Any]: ...

    def channel(self, target: ResponseTarget | str) -> ChannelTentacle[Any, Any]:
        channel_id = target.channel_id if isinstance(target, ResponseTarget) else target
        channel = self.tentacles.get(channel_id)
        if not isinstance(channel, ChannelTentacle):
            raise ValueError(f"unknown channel {channel_id!r}")
        return channel

    def agent(self, agent_id: str) -> AgentTentacle[Any, Any]:
        agent = self.tentacles.get(agent_id)
        if not isinstance(agent, AgentTentacle):
            raise ValueError(f"unknown agent {agent_id!r}")
        return agent

    async def reconcile(self, signal: NativeGatewaySignal) -> None:
        """Apply a native crossing on the live publisher without changing the observed state."""
        # Graph construction imports these dependencies.
        from octomate.reflex.graph import Awake, driven_reflex_graph

        state = ReflexState(user_profile=signal.user_profile)
        entry = Awake(signal)
        state.thread = await entry.admit(self, state)
        state.resolved_preferences = await self.invocations.prepare(
            signal.user_profile.user_id, self.agents, state.agent_preferences
        )
        await driven_reflex_graph.run(inputs=entry, state=state, deps=self)

    def needs_handoff(self, decision: SummonDecision | None) -> bool:
        """An observed turn keeps running even when its own agent takes the destination."""
        if self.executor is None or decision is None:
            return False
        return self.source is not None or decision.agent_id != self.executor

    async def handoff(
        self,
        state: ReflexState,
        *,
        resume_batch_id: UUID7 | None,
        tool_results: dict[str, str] | None,
    ) -> ReflexGraphResult:
        """Continue this reflex on its selected agent through the signal nerve."""
        state.interruption.check()
        if self.origin is None or self.executor is None:
            raise ValueError("A handoff requires an owned reflex")
        decision = state.decision
        if decision is None:
            raise ValueError("A handoff requires a routing decision")
        thread = state.execution_thread
        target, destination, source = state.resolved_targets()

        agent = self.agent(decision.agent_id)
        if self.source is not None:
            origin = destination
            active = None
        else:
            origin = self.origin
            active = agent.octomate.active_reflexes[origin.key]
            if active.interrupt_requested:
                raise RunInterrupted

        claim = state.handoff or PendingHandoff()
        signal = ContinueSignal(
            decision=decision,
            destination=destination,
            agent_id=claim.source_agent_tentacle_id or self.executor,
            user_profile=state.user_profile,
            agent_preferences=state.agent_preferences,
            source_conversation_id=claim.source_conversation_id,
            source_run_id=claim.source_run_id,
            source_model_message_id=claim.source_model_message_id,
            thread_id=thread.id,
            origin=origin,
            woke_at=active.started_at if active is not None else None,
            source_address=source,
            target_mode=target.mode,
            run_name=state.run_name,
            user_prompt=decision.brief or str(state.user_prompt or ""),
            source_thread_address=state.source_thread_address,
            source_thread_message_ids=state.source_thread_message_ids,
            record_handoff=state.handoff is not None,
            resume_batch_id=resume_batch_id,
            tool_results=tool_results,
            command_request_id=state.command_request_id,
        )

        agent.nerves.signals.dispatch(AgentTopic(agent.id), signal)
        if active is not None:
            active.agent_id = agent.id
        state.dispatched = True
        return ReflexResult(decision=decision, target=target, outcome="handed_off")

    @cached_property
    def gateway_agents(self) -> frozenset[str]:
        """The agents whose driven turns offer the gateway spells: each agent's own
        flag, settled at startup and read once."""
        return frozenset(id for id, agent in self.agents.items() if agent.gateway)

    async def octomate_session(
        self,
        agent: AgentTentacle[Any, Any],
        *,
        user_profile: UserProfile,
        thread_id: UUID7 | None,
        conversation_address: ChannelAddress,
        conversation_id: uuid.UUID | None = None,
    ) -> OctomateSession | None:
        """One turn's gateway, or None for a driven turn with its gateway off.

        Built from the host's own registries, every channel's and not just this
        one's: a spell that crosses lands where another channel's config decides who
        runs, so the gateway offers — and checks against — that channel's routes,
        and reads `surfaces` off it to know whether `scheme` can land. The agents
        are what the accomplice spells run; without a thread there is nowhere for
        a child conversation to live, and the gateway then does not offer them.
        """
        native = self.source is not None
        if not native and agent.id not in self.gateway_agents:
            return None
        session = OctomateSession(
            channel_routes=self.available_routes,
            current_agent_id=agent.id,
            channels=self.channels,
            users=self.users,
            invocations=self.invocations,
            user_profile=user_profile,
            agents=self.agents,
            thread_id=thread_id,
            conversation_address=conversation_address,
            threads=self.thread_manager,
            workspaces=self.workspaces,
            reflex=self,
            nerves=agent.nerves,
            native=native,
        )
        if conversation_id is not None:
            session.conversation_id = conversation_id
        elif thread_id is not None:
            # The same (thread, agent) key the run resolves internally, so an
            # external runtime's tool call finds this turn's session by the
            # conversation it already knows.
            conversation = await self.conversation_manager.ensure(
                thread_id, agent_tentacle_id=agent.id, with_runs=False
            )
            session.conversation_id = conversation.id
        return session

    @property
    def available_routes(self) -> dict[str, list[AgentRoute]]:
        return self.gateway.available_routes(self.channels, self.agents)

    def resolve_agent(
        self,
        channel_id: str,
        agent_id: str | None,
        model: AgentRouteModelName | None = None,
    ) -> AgentModelConfig:
        """Resolve a channel route, or an explicitly selected executor without a channel."""
        channel = self.channels.get(channel_id)
        if channel is not None:
            agent_ids = channel.agent_ids
        elif agent_id is not None:
            agent_ids = [agent_id]
        else:
            raise ValueError(f"unknown channel {channel_id!r}")
        if agent_id is None:
            agent_id = agent_ids[0]
        if agent_id not in agent_ids:
            raise ValueError(
                f"agent {agent_id!r} is not bound to channel {channel_id!r}"
            )

        agent = self.agent(agent_id)
        if model is None:
            return AgentModelConfig(agent=agent_id, model=None)
        served = agent.served_model(model)
        if served is None:
            raise ValueError(f"agent {agent_id!r} does not serve model {model!r}")
        return AgentModelConfig(agent=agent_id, model=served)

    async def report(self, state: ReflexState, error: Exception) -> None:
        """Publish that the turn failed, on the thread it came from. A turn that
        failed before it knew its source has nobody to tell."""
        source = state.source_target.address if state.source_target else None
        if source is None:
            return
        trace_id = format(trace.get_current_span().get_span_context().trace_id, "032x")
        failure = RunErrorEvent(message=str(error), trace_id=trace_id)
        await self.impulses.send(Impulse(failure, source))

    async def record_move(
        self,
        address: ChannelAddress,
        text: str,
        *,
        agent_tentacle_id: str,
        platform_message_id: str | None = None,
    ) -> ThreadMessage:
        """Write the line a move leaves behind to the ledger of the chat it left.

        A person already sees it — the channel posted it, and a thread opened here
        hangs off it. The turn that comes next does not: a chat room's recap is built
        from the ledger, and a move nobody recorded leaves a chat in which the work
        simply stops. An agent reading that answers what was carried away ten minutes
        ago.

        The row carries the opener's own platform id, so the ledger and the platform
        name the same message rather than two; a line still to be posted gets its id
        from the channel that posts it.
        """
        return await self.thread_manager.record_outbound(
            address,
            agent_tentacle_id=agent_tentacle_id,
            segments=[MarkdownSegment(data={"text": text})],
            sender=self.channel(address.channel_tentacle_id).self_profile,
            platform_message_id=platform_message_id,
            message_text=text,
            raw=text,
        )

    async def load_pending_prompt(
        self,
        state: ReflexState,
        active_agent_id: str,
        *,
        include_recap: bool = True,
    ) -> None:
        source_target = state.source_target
        if (
            state.thread is None
            or state.trigger_message is None
            or source_target is None
            or source_target.address is None
        ):
            return
        # Tasks consume their pending ledger messages; a new main-chat task takes
        # its triggering request and receives earlier chat through the recap.
        messages = await self.thread_manager.pending_prompt_messages(
            state.thread,
            active_agent_id,
            trigger_message_id=state.trigger_message.id,
            trigger_only=source_target.starts_task,
        )
        state.user_messages = messages
        state.chat_recap = ""
        state.continuation_prompt = None
        if not source_target.starts_task:
            state.source_thread_address = source_target.address
            state.source_thread_message_ids = [message.id for message in messages]

        if messages and include_recap:
            state.chat_recap = await self.chat_recap(state, messages[0])

    async def chat_recap(self, state: ReflexState, earliest: ThreadMessage) -> str:
        """What was said in this chat room before the messages the turn must answer.

        Only a new task invoked from a main chat needs a preceding window.
        Continuous DMs and platform subthreads consume all pending messages as
        input, without a separate recap window.

        Read the main ledger before opening the task destination. The channel
        bounds how many human messages and how much of each to include.
        """
        thread = state.thread
        source_target = state.source_target
        if thread is None or source_target is None or not source_target.starts_task:
            return ""
        recap = self.channel(source_target).config.recap
        if not recap.messages:
            return ""
        messages = await self.thread_manager.chat_messages_before(
            thread.parent_thread_id or thread.id,
            earliest.id,
            limit=recap.messages,
            actor_kind="human",
        )
        return self.thread_manager.render_prompt(messages, ceiling=recap.characters)

    @asynccontextmanager
    async def finalizing(self, state: ReflexState) -> AsyncGenerator[None]:
        """Publish finalization; project files persist directly in their volumes."""
        try:
            yield
        finally:
            await self.impulses.send(
                Impulse(
                    ReflexPhaseChangedEvent(phase="finalizing"),
                    state.target.address if state.target is not None else None,
                )
            )

    async def resources(
        self,
        state: ReflexState,
    ) -> tuple[OctomateSession | None, ReflexSuspender, list[AgentCapability[None]]]:
        """Build fresh gateway, approval and tool context for the selected invocation."""
        selection = state.selection
        if selection is None:
            raise ValueError("The reflex requires a selected agent")
        target, destination, source = state.resolved_targets()
        agent = self.agent(selection.agent_id)
        thread_id = state.thread.id if state.thread else None
        state.summon_routes = [
            route
            for route in self.available_routes.get(target.channel_id, [])
            if route.agent_id != agent.id
        ]
        session = await self.octomate_session(
            agent,
            user_profile=state.user_profile,
            thread_id=thread_id,
            conversation_address=destination,
            conversation_id=state.conversation_id,
        )
        if session is not None:
            state.owner_id = session.owner_id
        capabilities: list[AgentCapability[None]] = []
        suspender = ReflexSuspender(
            action_manager=self.action_manager,
            conversation_manager=self.conversation_manager,
            agent_tentacle_id=agent.id,
            run_name=state.run_name,
            source_address=source,
            target_address=destination,
            target_mode=target.mode,
            decision=state.decision,
            model=selection.model,
            thread_id=thread_id,
        )
        return session, suspender, capabilities

    async def prepare_user(
        self,
        state: ReflexState,
        profile: UserProfile,
        *,
        session: OctomateSession | None,
        suspender: ReflexSuspender,
        capabilities: list[AgentCapability[None]],
    ) -> None:
        """Mount capabilities belonging to the user authorized for this invocation."""
        state.user_profile = profile
        if session is not None:
            session.user_profile = profile
        agent = self.agent(suspender.agent_tentacle_id)
        capabilities.extend(await agent.user_capabilities(profile))

    async def send(
        self,
        state: ReflexState,
        suspender: ReflexSuspender,
        event: MessageSentEvent,
    ) -> bool:
        """Deliver a gateway send to a person's direct messages, when possible:
        recorded there first, then published for that thread alone."""
        destination = event.destination
        if destination is None:
            return False
        channel = self.channel(destination.channel_tentacle_id)
        dm = await channel.open_dm(destination.user_id)
        if dm is None:
            logger.warning(
                "Channel %s could not open a DM with %s; delivering the send to %s instead",
                destination.channel_tentacle_id,
                destination.user_id,
                suspender.target_address,
            )
            return False
        message = await self.thread_manager.record_outbound(
            dm,
            agent_tentacle_id=suspender.agent_tentacle_id,
            segments=event.segments,
            sender=channel.self_profile,
            owner_id=state.owner_id,
        )
        sent = MessageSentEvent(
            segments=event.segments, destination=dm, thread_message_id=message.id
        )
        await self.impulses.send(Impulse(sent, dm, private=True))
        return True

    async def drive(
        self,
        state: ReflexState,
        suspender: ReflexSuspender,
        source: AsyncGenerator[ReactStreamEvent[ChannelOutput], None],
        *,
        external: bool = False,
    ) -> AgentRunResult[ChannelOutput] | RunEndedEvent:
        """Publish one run's lifecycle around consuming and reconciling its source.

        Return the agent result, or the transcript's end event when it reports
        failure or completes without a model run.
        """
        result_event: AgentRunResultEvent[ChannelOutput] | None = None
        ended: RunEndedEvent | None = None
        failure: Literal["cancelled", "failed"] | None = None
        address = suspender.target_address
        try:
            await self.impulses.send(
                Impulse(
                    RunStartedEvent(
                        address=address,
                        sender=state.user_profile,
                        agent_tentacle_id=suspender.agent_tentacle_id,
                        external=external,
                    ),
                    address,
                )
            )
            await self.impulses.send(
                Impulse(RunActivityChangedEvent(activity="working"), address)
            )
            async for event in source:
                if ended is not None:
                    raise ValueError("a react source must contain exactly one run")
                match event:
                    case AgentRunResultEvent():
                        result_event = event
                    case RunStartedEvent():
                        continue
                    case RunEndedEvent():
                        ended = event
                        continue
                    case MessageSentEvent() if await self.send(state, suspender, event):
                        continue
                if (wire := to_wire(event)) is not None:
                    await self.impulses.send(Impulse(wire, address))
            state.interruption.check()
            match ended:
                case None if external:
                    raise RunInterrupted
                case RunEndedEvent(outcome="cancelled"):
                    raise RunInterrupted
                case RunEndedEvent(outcome="failed"):
                    return ended
                case RunEndedEvent(outcome="completed") if result_event is None:
                    return ended
            if result_event is None:
                raise RuntimeError(
                    f"react stream for {address} completed without a result"
                )
            result: AgentRunResult[ChannelOutput] = result_event.result
            if not external:
                reply = await self.record_reply(state, suspender, result)
                ended = RunEndedEvent(
                    thread_message_id=reply.id if reply is not None else None,
                    outcome="deferred"
                    if isinstance(result.output, DeferredToolRequests)
                    else "completed",
                )
            return result
        except (asyncio.CancelledError, RunInterrupted):
            failure = "cancelled"
            raise
        except Exception:
            failure = "failed"
            raise
        finally:
            try:
                await source.aclose()
            except (asyncio.CancelledError, RunInterrupted):
                failure = "cancelled"
                raise
            except Exception:
                failure = "failed"
                raise
            finally:
                if ended is None:
                    ended = RunEndedEvent(external=external)
                if failure is not None:
                    ended.outcome = failure
                await self.impulses.send(Impulse(ended, address))

    async def record_reply(
        self,
        state: ReflexState,
        suspender: ReflexSuspender,
        result: AgentRunResult[ChannelOutput],
    ) -> ThreadMessage | None:
        """Record and bind the run's reply, answering its row for the channel to
        mark with the platform id it renders the reply as."""
        output = result.output
        segments: list[MessageSegment]
        if isinstance(output, str):
            segments = [MarkdownSegment(data={"text": output})] if output else []
        elif isinstance(output, Iterable):
            segments = list(output)
        else:
            return None
        reply_to, body = split_reply(segments)
        message = None
        if body:
            channel = self.channels.get(suspender.target_address.channel_tentacle_id)
            sender = channel.self_profile if channel is not None else state.user_profile
            message = await self.thread_manager.record_outbound(
                suspender.target_address,
                agent_tentacle_id=suspender.agent_tentacle_id,
                segments=segments,
                reply_id=reply_to or "",
                sender=sender,
                raw=output
                if isinstance(output, str)
                else "\n\n".join(str(segment) for segment in body),
                message_text=output if isinstance(output, str) else None,
            )
        await self.thread_manager.bind_assistant_replies(
            [message.id] if message is not None else [],
            run_id=result.run_id,
        )
        return message

    async def present_command(
        self,
        suspender: ReflexSuspender,
        outcome: CommandOutcome,
    ) -> None:
        """Publish direct feedback; its command receipt already owns the output."""
        segments: list[MessageSegment] = (
            [TextSegment(data={"text": outcome.message})]
            if isinstance(outcome, CommandError)
            else outcome.segments
        )
        if not segments:
            return
        await self.impulses.send(
            Impulse(MessageSentEvent(segments=segments), suspender.target_address)
        )

    async def finish(
        self,
        state: ReflexState,
        session: OctomateSession | None,
        suspender: ReflexSuspender,
        run_result: AgentRunResult[ChannelOutput] | RunEndedEvent,
    ) -> Summon | Teleport | Scheme | End[ReflexGraphResult]:
        """Settle a terminal event or follow the decision left by an agent run."""
        # These nodes import ReflexDeps from this module.
        from octomate.reflex.nodes.scheme import Scheme
        from octomate.reflex.nodes.summon import Summon
        from octomate.reflex.nodes.teleport import Teleport

        target = state.target
        if target is None:
            raise ValueError("a Reflex run requires a resolved target")
        decision = state.decision
        if isinstance(run_result, RunEndedEvent):
            outcome = run_result.outcome
            if outcome not in ("completed", "failed"):
                raise ValueError(f"Unexpected terminal outcome: {outcome}")
            return End(ReflexResult(decision=decision, target=target, outcome=outcome))
        agent_id = suspender.agent_tentacle_id
        thread_id = state.thread.id if state.thread else None
        output = run_result.output
        with reflex_logfire.span("reflex.finish", run_id=run_result.run_id) as span:
            # `teleport` is resolved by the graph (fork + resume), not a human. The
            # suspender classified it by its declared metadata kind and stashed it,
            # so route on the typed request instead of re-scanning tool names.
            if (
                isinstance(output, DeferredToolRequests)
                and suspender.teleport is not None
            ):
                if session is None:
                    raise ValueError("Teleport requires an owned Gateway session")
                return Teleport(
                    request=suspender.teleport,
                    origin=target,
                    agent_id=agent_id,
                )
            if isinstance(output, DeferredToolRequests):
                return End(
                    DeferredResult(
                        requests=output,
                        target=target,
                        run_name=state.run_name,
                        result=run_result,
                        batch_id=suspender.suspended_batch_id,
                    )
                )

            gateway_decision = session.decision if session else None
            if isinstance(gateway_decision, SchemeDecision | SummonDecision):
                # Where this handoff came from, as the row records it: the
                # conversation this turn ran in, as of its last message.
                conversation = (
                    await self.conversation_manager.ensure(
                        thread_id, agent_tentacle_id=agent_id, with_runs=False
                    )
                    if thread_id is not None
                    else None
                )
                history = (
                    await self.conversation_manager.history(conversation.id, limit=1)
                    if conversation is not None
                    else []
                )
                last = history[-1] if history else None
                state.handoff = PendingHandoff(
                    source_agent_tentacle_id=agent_id,
                    source_conversation_id=conversation.id if conversation else None,
                    source_run_id=last.run_id if last else None,
                    source_model_message_id=last.id if last else None,
                )
            if session is not None and isinstance(gateway_decision, SchemeDecision):
                span.set_attribute("react.action", gateway_decision.action)
                reflex_logfire.info(
                    "react -> scheme into the asker's dm",
                    destination=str(gateway_decision.destination),
                )
                return Scheme(
                    request=gateway_decision,
                    origin=target,
                    agent_id=agent_id,
                )
            if session is not None and isinstance(gateway_decision, SummonDecision):
                state.decision = gateway_decision
                state.target = target
                state.run_name = "summon"
                span.set_attribute("react.action", gateway_decision.action)
                span.set_attribute("react.next_agent_id", gateway_decision.agent_id)
                reflex_logfire.info(
                    "react -> {action} agent={agent_id}",
                    action=gateway_decision.action,
                    agent_id=gateway_decision.agent_id,
                    reason=gateway_decision.reason,
                )
                return Summon()

            return End(
                ReflexResult(
                    decision=decision,
                    target=target,
                    result=run_result,
                )
            )
