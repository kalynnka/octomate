"""The graph's entry node: reads the signal that woke it and picks the first
transition."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from pydantic import UUID7
from pydantic_graph import BaseNode, End, GraphRunContext

from octomate.events import GatewayEvent
from octomate.nerve import Impulse
from octomate.reflex.nodes.react import React
from octomate.reflex.nodes.resume_deferred import ResumeDeferred
from octomate.reflex.nodes.route import Route
from octomate.reflex.state import (
    ActiveReflex,
    PendingHandoff,
    ReflexDeps,
    ReflexGraphResult,
    ReflexResult,
    ReflexState,
    ResponseTarget,
)
from octomate.reflex.suspender import TeleportRequest
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.segments import MarkdownSegment
from octomate.schemas.thread import Thread, ThreadKey
from octomate.schemas.triage import SummonDecision, TeleportDecision
from octomate.schemas.user import UserProfile
from octomate.signals import (
    AwakeSignal,
    CommandSignal,
    ContinueSignal,
    DeferredActionBatchResponse,
    DrivenAwakeSignal,
    DrivenGatewaySignal,
    GatewaySignal,
    NativeGatewaySignal,
    NudgeSignal,
    SummonSignal,
)
from octomate.telemetry import reflex_logfire


@dataclass
class Awake(BaseNode[ReflexState, ReflexDeps, ReflexGraphResult]):
    """The entry node: explicit commands dispatch, batch replies resume, native
    handoffs land, independent work enters `React`, and user
    messages go to `Route` with their admitted execution thread."""

    signal: AwakeSignal

    async def admit(
        self,
        deps: ReflexDeps,
        state: ReflexState,
        *,
        active: ActiveReflex | None = None,
    ) -> Thread | None:
        """Resolve the execution thread or deliver a follow-up to its active run."""
        thread: Thread | UUID7 | ThreadKey
        signal = self.signal
        owner_id = state.user_profile.user_id
        if active is not None:
            if (
                not isinstance(signal, DrivenAwakeSignal)
                or owner_id is None
                or (signal.address.chat_type == "group" and active.owner_id != owner_id)
            ):
                logging.getLogger(__name__).info(
                    "Thread %s is already awake; leaving input in its ledger",
                    deps.origin,
                )
                return None

            trigger = signal.trigger_message
            if trigger is None:
                raise ValueError("A nudge requires a persisted trigger message")
            threads = deps.thread_manager
            thread = await threads.enter(signal.address, owner_id=owner_id)
            if thread.id != trigger.thread_id:
                raise ValueError("The nudge must belong to the running thread")
            await threads.advance_cursor(thread, target=trigger.id)
            # React can close the invocation and replace ready before we resume.
            while not active.ready.done() and not active.asleep.done():
                await asyncio.wait(
                    (active.ready, active.asleep), return_when=asyncio.FIRST_COMPLETED
                )
            if active.interrupt_requested or state.interruption.requested:
                return None
            if active.ready.done():
                agent = deps.agent(active.agent_id)
                agent.deps.nerves.signals.dispatch(active.ready.result(), NudgeSignal())
                return None

            # React may have picked up the target in its final read.
            if (
                active.asleep.result() != "completed"
                or not await threads.pending_prompt_messages(
                    thread, active.agent_id, trigger_message_id=trigger.id
                )
            ):
                return None
            return thread

        match signal:
            case DrivenAwakeSignal():
                if not signal:
                    return None
                return await deps.thread_manager.enter(
                    signal.address, owner_id=owner_id
                )
            case CommandSignal():
                conversation = signal.context.conversation
                if conversation is None:
                    return None
                thread = conversation.thread_id
            case ContinueSignal() | DrivenGatewaySignal():
                thread = signal.thread_id
            case SummonSignal():
                thread = await deps.thread_manager.ensure(
                    signal.destination, owner_id=owner_id
                )
            case NativeGatewaySignal(decision=TeleportDecision()):
                if signal.source is None:
                    raise ValueError("A native teleport requires its source address")
                thread = ThreadKey.model_validate(signal.source)
            case NativeGatewaySignal() | DeferredActionBatchResponse():
                return None
            case _:
                raise ValueError("Unsupported awake signal")
        return await deps.admit(thread, owner_id=owner_id)

    @reflex_logfire.instrument("reflex.awake", extract_args=False)
    async def run(
        self,
        ctx: GraphRunContext[ReflexState, ReflexDeps],
    ) -> (
        Command
        | Route
        | React
        | ResumeDeferred
        | Summon
        | Teleport
        | Scheme
        | End[ReflexGraphResult]
    ):
        if isinstance(self.signal, GatewaySignal):
            ctx.state.owner_id = self.signal.owner_id

        if isinstance(self.signal, CommandSignal):
            return Command(signal=self.signal)

        if isinstance(self.signal, DeferredActionBatchResponse):
            return ResumeDeferred(awake=self.signal)

        if isinstance(self.signal, ContinueSignal):
            signal = self.signal
            destination = signal.destination
            source = ctx.deps.resolve_target(signal.source_address)
            target = ctx.deps.resolve_target(destination, mode=signal.target_mode)
            ctx.state.source_target = source
            ctx.state.target = target
            ctx.state.user_profile = signal.user_profile
            ctx.state.decision = signal.decision
            ctx.state.run_name = signal.run_name
            ctx.state.command_request_id = signal.command_request_id
            ctx.state.handoff = PendingHandoff(
                source_agent_tentacle_id=signal.agent_id,
                source_conversation_id=signal.source_conversation_id,
                source_run_id=signal.source_run_id,
                source_model_message_id=signal.source_model_message_id,
            )
            ctx.state.user_messages = []
            ctx.state.continuation_prompt = signal.user_prompt
            ctx.state.source_thread_address = signal.source_thread_address
            ctx.state.source_thread_message_ids = signal.source_thread_message_ids
            if not signal.record_handoff:
                ctx.state.handoff = None
            return React(
                resume_batch_id=signal.resume_batch_id,
                tool_results=signal.tool_results,
            )

        if isinstance(self.signal, SummonSignal):
            signal = self.signal
            destination = signal.destination
            target = ctx.deps.resolve_target(destination, mode=signal.target_mode)
            ctx.state.source_target = ctx.state.target = target
            ctx.state.user_profile = signal.user_profile
            ctx.state.decision = signal.decision
            ctx.state.run_name = "summon"
            ctx.state.handoff = PendingHandoff(
                source_agent_tentacle_id=signal.agent_id,
                source_conversation_id=signal.source_conversation_id,
            )
            await ctx.deps.thread_manager.record_outbound(
                ctx.state.execution_thread,
                agent_tentacle_id=signal.agent_id,
                sender=signal.user_profile,
                actor_kind="system",
                segments=[MarkdownSegment(data={"text": signal.decision.hint})],
            )
            if signal.project is not None:
                project = await ctx.deps.workspaces.projects.get(
                    ctx.state.owner_id, name=signal.project
                )
                if project is None:
                    raise RuntimeError(
                        f"project {signal.project!r} vanished before summon"
                    )
                workspace = await ctx.deps.workspaces.resolve(
                    ctx.state.execution_thread.id,
                    project,
                    ctx.state.owner_id,
                )
                ctx.state.thread = await ctx.deps.thread_manager.bind(
                    ctx.state.execution_thread.id, project
                )
                await ctx.deps.workspaces.prepare(workspace)
            await ctx.deps.impulses.send(
                Impulse(
                    GatewayEvent(action="summon", destination=destination), destination
                )
            )
            return React()

        if isinstance(self.signal, DrivenGatewaySignal):
            signal = self.signal
            return await self.thread_operation(
                ctx,
                signal.decision,
                agent_id=signal.agent_id,
                sender=signal.user_profile,
                source=signal.source,
                requested_from="Trunkline",
            )

        if isinstance(self.signal, NativeGatewaySignal):
            # A native session's spell, already validated at the gateway: enter
            # the graph where React's post-run consumption would have, with the
            # registered native agent endpoint as the source.
            source = self.signal.source
            if source is None:
                raise ValueError("a gateway handoff signal needs its source address")
            decision = self.signal.decision
            if isinstance(decision, TeleportDecision):
                return await self.thread_operation(
                    ctx,
                    decision,
                    agent_id=self.signal.agent_id,
                    sender=self.signal.user_profile,
                    source=source,
                    requested_from=self.signal.agent_id,
                )
            source_target = ctx.deps.resolve_target(source)
            ctx.state.source_target = source_target
            ctx.state.user_profile = self.signal.user_profile
            ctx.state.handoff = PendingHandoff(
                source_agent_tentacle_id=self.signal.agent_id,
                source_conversation_id=self.signal.source_conversation_id,
            )
            return Scheme(
                request=decision,
                origin=source_target,
                agent_id=self.signal.agent_id,
            )

        if not isinstance(self.signal, DrivenAwakeSignal):
            raise ValueError("Unsupported awake signal")
        if not self.signal:
            reflex_logfire.info("awake short-circuit: empty signal")
            return End(
                ReflexResult(
                    decision=None,
                    target=ResponseTarget(channel_id=""),
                )
            )

        address = self.signal.address
        source_target = ctx.deps.resolve_target(address)
        ctx.state.source_target = source_target
        ctx.state.trigger_message = self.signal.trigger_message
        if ctx.state.trigger_message is None:
            messages = await ctx.deps.thread_manager.record_inbounds(
                self.signal.messages
            )
            ctx.state.trigger_message = messages[-1]
        ctx.state.user_profile = self.signal.messages[-1].sender
        return Route(agent_id=self.signal.agent_id, destination=self.signal.destination)

    async def thread_operation(
        self,
        ctx: GraphRunContext[ReflexState, ReflexDeps],
        decision: SummonDecision | TeleportDecision,
        *,
        agent_id: str,
        sender: UserProfile,
        source: ChannelAddress,
        requested_from: str,
    ) -> Summon | Teleport:
        """Enter an existing thread its owner acts on: the console's operation on
        any thread, or a native session's teleport of its own."""
        origin = ctx.deps.resolve_target(
            source,
            mode="sub" if source.channel_thread_id else "main",
        )
        # Set first, so a refusal below is still reported.
        ctx.state.source_target = origin
        thread = ctx.state.execution_thread
        if thread.active_agent_tentacle_id != agent_id:
            raise ValueError("The source thread changed; reload its operations.")
        ctx.state.user_profile = sender
        ctx.state.target = origin
        if isinstance(decision, TeleportDecision):
            agent = ctx.deps.agent(decision.agent_id)
            conversation = next(
                c
                for c in thread.conversations
                if c.agent_tentacle_id == agent_id and not c.subagent_id
            )
            stored = await ctx.deps.conversation_manager.get(conversation.id)
            if thread.kind == "native_thread":
                preferences = ctx.state.preferences.agents[agent.id]
                if isinstance(preferences, str):
                    raise ValueError(preferences)
                await ctx.deps.thread_manager.validate_fork(
                    agent,
                    stored,
                    sender=sender,
                    catalog=ctx.state.preferences.catalogs[agent.id],
                )
            model = stored.model or (
                stored.runs[-1].model_name if stored.runs else None
            )
            ctx.state.decision = SummonDecision(
                agent_id=agent.id,
                model=None if thread.kind == "native_thread" else model,
                reason=f"Teleport requested from {requested_from}",
                hint=decision.hint,
                brief="",
            )
            return Teleport(
                request=TeleportRequest(
                    tool_call_id=None,
                    hint=decision.hint,
                    destination=decision.destination,
                    new_thread=decision.new_thread,
                    project=decision.project,
                    resume=decision.resume,
                    prompt=decision.prompt,
                ),
                origin=origin,
                agent_id=agent.id,
            )
        ctx.state.decision = decision
        ctx.state.run_name = "summon"
        ctx.state.handoff = PendingHandoff(
            source_agent_tentacle_id=agent_id,
            source_conversation_id=next(
                (
                    c.id
                    for c in thread.conversations
                    if c.agent_tentacle_id == agent_id and not c.subagent_id
                ),
                None,
            ),
        )
        return Summon()


# `Summon` and `Scheme` share an import cycle with `react`, which closes it at its
# own bottom — so they only exist once `react` has run. The `route` import above
# already pulls `react` in, and importing them here, after it, is what `react`
# itself does for the same reason.
from octomate.reflex.nodes.command import Command  # noqa: E402
from octomate.reflex.nodes.scheme import Scheme  # noqa: E402
from octomate.reflex.nodes.summon import Summon  # noqa: E402
from octomate.reflex.nodes.teleport import Teleport  # noqa: E402
