"""The node that runs the agent: records the handoff, drives the run onto the
channel's timeline, and acts on whatever decision or deferral the run left."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass

from pydantic import UUID7
from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults
from pydantic_graph import BaseNode, End, GraphRunContext

from octomate.events import HabitatPreparationEvent
from octomate.reflex.state import (
    ReflexDeps,
    ReflexGraphResult,
    ReflexState,
)
from octomate.schemas.triage import SummonDecision
from octomate.telemetry import reflex_logfire
from octomate.tentacles.channel import ChannelOutput
from octomate.tentacles.stream import ReactStreamEvent


@dataclass
class React(BaseNode[ReflexState, ReflexDeps, ReflexGraphResult]):
    """Runs the summoned agent on the target channel and acts on how the run ends:
    a reply, a spell to perform, or a deferral to park."""

    resume_batch_id: UUID7 | None = None
    # Set by Teleport to resume the same agent where it landed, with its pending
    # call resolved — against the forked history, or in place.
    tool_results: dict[str, str] | None = None
    source: AsyncGenerator[ReactStreamEvent[ChannelOutput], None] | None = None

    @reflex_logfire.instrument("reflex.react", extract_args=False)
    async def run(
        self,
        ctx: GraphRunContext[ReflexState, ReflexDeps],
    ) -> React | Summon | Scheme | Teleport | End[ReflexGraphResult]:
        """Dispatch to the owning tentacle, then finalize only the run executed here."""
        decision = ctx.state.decision
        if (
            ctx.deps.executor is not None
            and decision is not None
            and ctx.deps.executor != decision.agent_id
        ):
            return End(
                await ctx.deps.handoff(
                    ctx.state,
                    resume_batch_id=self.resume_batch_id,
                    tool_results=self.tool_results,
                )
            )
        async with ctx.deps.runtime.finalizing(ctx):
            return await self.react(ctx)

    async def react(
        self,
        ctx: GraphRunContext[ReflexState, ReflexDeps],
    ) -> React | Summon | Scheme | Teleport | End[ReflexGraphResult]:
        state = ctx.state
        runtime = ctx.deps.runtime
        if self.source is not None:
            async with aclosing(self.source):
                if state.thread is None or state.conversation_id is None:
                    raise ValueError(
                        "an attached run requires its thread and conversation"
                    )
                session, suspender, _ = await runtime.resources(ctx)
                async with ctx.deps.gateway.driving(
                    session, conversation_id=state.conversation_id
                ):
                    result = await runtime.drive(
                        ctx, suspender, self.source, external=True
                    )
                    return await runtime.finish(ctx, session, suspender, result)
        decision = state.decision
        target = state.target
        source_target = state.source_target
        if (
            decision is None
            or target is None
            or target.address is None
            or source_target is None
            or source_target.address is None
        ):
            raise ValueError("React requires a decision and resolved target")
        if not isinstance(decision, SummonDecision):
            raise ValueError("React requires a summon decision")
        target_address = target.address
        # Against the channel the run will happen on, not the one it came from. A
        # spell that moves the turn to another channel leaves those two different,
        # and which agents serve a channel is that channel's own config — resolving
        # against the origin swaps in whatever the origin happens to list first.
        resolved = ctx.deps.resolve_agent(
            target.channel_id, decision.agent_id, decision.model
        )
        model = resolved.model
        decision = decision.model_copy(
            update={"agent_id": resolved.agent, "model": model}
        )
        state.decision = decision
        state.selection = decision.key
        state.conversation_id = None
        agent = ctx.deps.agent(resolved.agent)
        claim = state.handoff
        if state.thread is not None and claim is not None:
            await claim.land(ctx.deps, state.thread, decision)
            state.handoff = None
        if state.thread is None:
            raise ValueError("agent run requires a thread to own its conversation")
        conversation = await agent.resolve_conversation(
            state.thread.id, conversation_address=target_address
        )
        state.conversation_id = conversation.id
        session, suspender, capabilities = await runtime.resources(ctx)
        # A summon names the level it hands over at; every other turn runs at the
        # one the conversation was set to.
        effort = decision.effort
        if effort is None:
            effort = await agent.resolve_effort(conversation, model=model)
        await runtime.prepare_user(
            ctx,
            state.user_profile,
            session=session,
            suspender=suspender,
            capabilities=capabilities,
        )
        deferred_results = (
            DeferredToolResults(calls={**self.tool_results})
            if self.tool_results is not None
            else None
        )
        if self.resume_batch_id is not None:
            batch = await ctx.deps.action_manager.get_batch(self.resume_batch_id)
            if batch.conversation_id != conversation.id:
                raise ValueError("Deferred batch belongs to another conversation")
            deferred_results = batch.build_results()
        user_prompt = (
            None
            if self.resume_batch_id is not None or self.tool_results is not None
            else decision.brief or str(state.user_prompt or "")
        )

        async def events() -> AsyncGenerator[ReactStreamEvent[ChannelOutput], None]:
            if state.thread is None:
                raise ValueError("React requires a resolved thread")
            yield HabitatPreparationEvent(phase="preparing")
            async with (
                agent.inhabit(
                    thread=state.thread,
                    interruption=state.interruption,
                    conversation=conversation,
                    owner_id=state.user_profile.user_id,
                ) as invocation,
                agent.run_stream_events(
                    await ctx.deps.thread_manager.prepare_prompt(
                        user_prompt,
                        state.attachment_ids,
                        invocation=invocation,
                    ),
                    conversation_address=target_address,
                    invocation=invocation,
                    source_thread_address=state.source_thread_address,
                    source_thread_message_ids=state.source_thread_message_ids,
                    run_name=state.run_name,
                    model=agent.models[model] if model is not None else None,
                    effort=effort,
                    deferred_tool_results=deferred_results,
                    deferred_suspender=suspender,
                    capabilities=capabilities,
                ) as stream,
            ):
                yield HabitatPreparationEvent(phase="ready")
                async for event in stream:
                    yield event

        channel = ctx.deps.channels.get(target.channel_id)
        with reflex_logfire.span(
            "react",
            channel_id=target_address.channel_tentacle_id,
            agent_id=agent.id,
            conversation_address=str(target_address),
            streaming=channel.config.stream.enabled if channel is not None else True,
            resume_batch_id=str(self.resume_batch_id) if self.resume_batch_id else None,
        ) as span:
            async with ctx.deps.gateway.driving(
                session, conversation_id=state.conversation_id
            ):
                result = await runtime.drive(ctx, suspender, events())
                if result is not None:
                    span.set_attribute("react.run_id", result.run_id)
                    span.set_attribute(
                        "react.deferred",
                        isinstance(result.output, DeferredToolRequests),
                    )
                if self.resume_batch_id is not None:
                    await ctx.deps.action_manager.mark_batch(
                        self.resume_batch_id, "completed", completed=True
                    )
                return await runtime.finish(ctx, session, suspender, result)


# React and the three nodes it hands off to name each other in their `run` return
# hints, and pydantic-graph resolves those hints against this module's globals when
# the graph is built — so `if TYPE_CHECKING` is not enough, the names must really be
# here. Importing them at the top would deadlock the cycle (react would be half-built
# when summon asked for it), so the cycle is closed here instead, after `React`
# exists. `nodes/__init__` imports this module first to keep that order.
from octomate.reflex.nodes.scheme import Scheme  # noqa: E402
from octomate.reflex.nodes.summon import Summon  # noqa: E402
from octomate.reflex.nodes.teleport import Teleport  # noqa: E402
