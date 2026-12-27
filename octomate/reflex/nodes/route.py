"""Select the caller's agent, the thread's owner, or the channel's entry agent."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace

from pydantic_graph import BaseNode, End, GraphRunContext

from octomate.events import ReflexPhaseChangedEvent
from octomate.nerve import Impulse
from octomate.reflex.nodes.react import React
from octomate.reflex.state import (
    PendingHandoff,
    ReflexDeps,
    ReflexGraphResult,
    ReflexResult,
    ReflexState,
)
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.triage import SummonDecision
from octomate.telemetry import reflex_logfire

logger = logging.getLogger(__name__)


@dataclass
class Route(BaseNode[ReflexState, ReflexDeps, ReflexGraphResult]):
    """Choose an agent for an inbound message, then enter `React`."""

    agent_id: str | None = (
        None  # Explicit caller choice takes precedence over ownership.
    )
    destination: ChannelAddress | None = None

    @reflex_logfire.instrument("reflex.route", extract_args=False)
    async def run(
        self,
        ctx: GraphRunContext[ReflexState, ReflexDeps],
    ) -> React | End[ReflexGraphResult]:
        state = ctx.state
        source_target = state.source_target
        if source_target is None or source_target.address is None:
            raise ValueError("Route requires a resolved source target")

        owner_id = state.user_profile.user_id
        if owner_id is None:
            raise PermissionError("An agent task requires a registered owner")
        source_address = source_target.address
        await ctx.deps.impulses.send(
            Impulse(ReflexPhaseChangedEvent(phase="routing"), source_address)
        )
        starts_task = source_target.starts_task
        message = state.trigger_message
        previous = None
        if starts_task and message is not None and message.reply_id:
            surface = state.execution_thread
            previous = await ctx.deps.thread_manager.quoted_task(
                surface, message.reply_id, owner_id
            )
        chat = previous if starts_task else state.thread
        active_agent_id = chat.active_agent_tentacle_id if chat is not None else None
        agent_id = self.agent_id
        hint = ""
        state.handoff = None
        if agent_id is not None:
            reason = "The caller selected this agent for the turn."
        elif chat is not None and active_agent_id is not None:
            agent_id = active_agent_id
            reason = hint = "Continuing with the active thread owner."
        elif (
            source_address.channel_thread_id
            and source_target.thread_strategy == "flat_thread"
        ):
            reflex_logfire.info(
                "route: flat-thread, skipping triage",
                channel_id=source_address.channel_tentacle_id,
                conversation_address=str(source_address),
            )
            reason = hint = "Continuing in the current thread."
            state.handoff = PendingHandoff()
        else:
            reason = "Entry agent."

        if agent_id is None:
            agent_id = state.preferences.agent
        resolved = ctx.deps.resolve_agent(source_address.channel_tentacle_id, agent_id)
        await ctx.deps.load_pending_prompt(
            state, resolved.agent, include_recap=previous is None
        )
        if not state.user_prompt:
            return End(ReflexResult(decision=None, target=source_target))
        state.decision = SummonDecision(
            action="summon",
            agent_id=resolved.agent,
            model=resolved.model,
            reason=reason,
            hint=hint,
            brief="",
        )
        state.target = replace(
            source_target, mode="sub" if source_address.channel_thread_id else "main"
        )
        if not starts_task:
            return React()
        agent = ctx.deps.agent(resolved.agent)
        preferences = state.preferences.agents[agent.id]
        if isinstance(preferences, str):
            raise ValueError(preferences)
        opened = self.destination
        if opened is None:
            state.thread = previous or await ctx.deps.thread_manager.open_sub_thread(
                state.execution_thread,
                owner_id=owner_id,
                entry_message_id=message.id if message is not None else None,
            )
            state.handoff = PendingHandoff()
            return React()
        if message is None:
            raise ValueError("A new task needs its triggering message")
        state.thread = await ctx.deps.thread_manager.ensure(
            opened,
            owner_id=owner_id,
            entry_message_id=message.id,
        )
        if previous is not None:
            source = await ctx.deps.conversation_manager.ensure(
                previous.id, agent_tentacle_id=agent.id, with_runs=False
            )
            async with ctx.deps.gateway.driving(None, conversation_id=source.id):
                state.thread = await ctx.deps.thread_manager.fork(
                    agent,
                    source,
                    opened.key,
                    sender=state.user_profile,
                    conversations=ctx.deps.conversation_manager,
                    workspaces=ctx.deps.workspaces,
                    invocations=ctx.deps.invocations,
                    prepared=state.preferences,
                )
        state.target = replace(source_target, address=opened, mode="sub")
        state.handoff = PendingHandoff()
        return React()
