"""The node that runs the agent: records the handoff, drives the run onto the
channel's timeline, and acts on whatever decision or deferral the run left."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, suppress
from dataclasses import dataclass
from typing import Any

from pydantic import UUID7
from pydantic_ai import AgentRunResult, AgentRunResultEvent
from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults
from pydantic_graph import BaseNode, End, GraphRunContext

from octomate.events import HabitatPreparationEvent, RunEndedEvent, RunReadyEvent
from octomate.fibers import MemoryFiber
from octomate.managers.invocation import Invocation, RunInterrupted
from octomate.nerve import InvocationTopic
from octomate.reflex.state import (
    ReflexDeps,
    ReflexGraphResult,
    ReflexResult,
    ReflexState,
)
from octomate.schemas.segments import FileSegment, StoredFileData
from octomate.schemas.triage import SummonDecision
from octomate.signals import NudgeSignal, Signal
from octomate.telemetry import reflex_logfire
from octomate.tentacles.agent import AgentTentacle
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
    source: AsyncGenerator[ReactStreamEvent[ChannelOutput]] | None = None

    @reflex_logfire.instrument("reflex.react", extract_args=False)
    async def run(
        self,
        ctx: GraphRunContext[ReflexState, ReflexDeps],
    ) -> React | Summon | Scheme | Teleport | End[ReflexGraphResult]:
        """Dispatch to the owning tentacle, then finalize only the run executed here."""
        if ctx.deps.needs_handoff(ctx.state.decision):
            return End(
                await ctx.deps.handoff(
                    ctx.state,
                    resume_batch_id=self.resume_batch_id,
                    tool_results=self.tool_results,
                )
            )
        async with ctx.deps.finalizing(ctx.state):
            return await self.react(ctx)

    async def react(
        self,
        ctx: GraphRunContext[ReflexState, ReflexDeps],
    ) -> React | Summon | Scheme | Teleport | End[ReflexGraphResult]:
        deps, state = ctx.deps, ctx.state
        if self.source is not None:
            async with aclosing(self.source):
                if state.thread is None or state.conversation_id is None:
                    raise ValueError(
                        "an attached run requires its thread and conversation"
                    )
                session, suspender, _ = await deps.resources(state)
                async with deps.gateway.driving(
                    session, conversation_id=state.conversation_id
                ):
                    result = await deps.drive(
                        state, suspender, self.source, external=True
                    )
                    return await deps.finish(state, session, suspender, result)
        decision = state.decision
        if not isinstance(decision, SummonDecision):
            raise ValueError("React requires a summon decision")
        target, target_address, _ = state.resolved_targets()
        thread = state.thread
        if thread is None:
            raise ValueError("agent run requires a thread to own its conversation")
        origin = deps.origin.key if deps.origin is not None else None
        user_prompt = (
            None
            if self.resume_batch_id is not None or self.tool_results is not None
            else decision.brief or str(state.user_prompt or "")
        )
        source_ids = state.source_thread_message_ids if user_prompt is not None else []
        source_thread = thread
        if source_ids:
            source = state.source_thread_address
            if source is None:
                raise ValueError("Opening message IDs require a source thread address")
            if source != target_address:
                source_thread = await deps.admit(
                    source.key,
                    owner_id=state.user_profile.user_id,
                )

        # Against the channel the run will happen on, not the one it came from. A
        # spell that moves the turn to another channel leaves those two different,
        # and which agents serve a channel is that channel's own config — resolving
        # against the origin swaps in whatever the origin happens to list first.
        resolved = deps.resolve_agent(
            target.channel_id,
            decision.agent_id,
            decision.model,
            preferences=state.preferences,
        )
        agent = deps.agent(resolved.agent)
        preferences = state.preferences.agents[agent.id]
        if isinstance(preferences, str):
            raise ValueError(preferences)
        state.conversation_id = None
        if state.handoff is not None:
            await state.handoff.land(
                deps, thread, decision.model_copy(update={"model": resolved.model})
            )
            state.handoff = None
        conversation = await agent.resolve_conversation(
            thread.id, conversation_address=target_address
        )
        catalog = state.preferences.catalogs[agent.id]
        model = resolved.model
        if model is None:
            model = catalog.select(
                agent.id, conversation.model or preferences.get("model")
            )
        decision = decision.model_copy(
            update={"agent_id": resolved.agent, "model": model}
        )
        state.decision = decision
        state.selection = decision.key
        state.conversation_id = conversation.id
        session, suspender, capabilities = await deps.resources(state)
        await deps.prepare_user(
            state,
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
            batch = await deps.action_manager.get_batch(self.resume_batch_id)
            if batch.conversation_id != conversation.id:
                raise ValueError("Deferred batch belongs to another conversation")
            deferred_results = batch.build_results()

        async def events() -> AsyncGenerator[ReactStreamEvent[ChannelOutput]]:
            yield HabitatPreparationEvent(phase="preparing")
            async with (
                deps.invocations.invoke(
                    agent,
                    thread=thread,
                    preferences=preferences,
                    catalog=catalog,
                    interruption=state.interruption,
                    owner_id=state.user_profile.user_id,
                    model=model,
                    effort=decision.effort,
                    conversation=conversation,
                ) as invocation,
                deps.gateway.bind_invocation(invocation),
                agent.run_stream_events(
                    await deps.thread_manager.prepare_prompt(
                        user_prompt,
                        [
                            segment.data.file_id
                            for message in state.user_messages
                            if message.kind == "message"
                            for segment in message.segments
                            if isinstance(segment, FileSegment)
                            and isinstance(segment.data, StoredFileData)
                        ],
                        invocation=invocation,
                    ),
                    conversation_address=target_address,
                    invocation=invocation,
                    source_thread_message_ids=source_ids,
                    run_name=state.run_name,
                    deferred_tool_results=deferred_results,
                    deferred_suspender=suspender,
                    capabilities=capabilities,
                ) as stream,
                AsyncExitStack() as controls,
            ):
                yield HabitatPreparationEvent(phase="ready")
                opening = source_ids[-1] if source_ids else None
                if (
                    state.trigger_message is not None
                    and thread.parent_thread_id == state.trigger_message.thread_id
                ):
                    opening = state.trigger_message.id
                async for event in stream:
                    # A silent turn can return its result without ever signalling ready.
                    if opening is not None and isinstance(
                        event, RunReadyEvent | AgentRunResultEvent
                    ):
                        await deps.thread_manager.advance_cursor(
                            source_thread, position=opening
                        )
                        opening = None
                    match event:
                        case RunReadyEvent() if origin == thread.key:
                            await controls.enter_async_context(
                                self.steering(ctx, agent, invocation)
                            )
                        case AgentRunResultEvent() | RunEndedEvent():
                            await controls.aclose()
                    await deps.thread_manager.files.resolve_reply_files(
                        event, invocation
                    )
                    yield event

        channel = deps.channels.get(target.channel_id)
        with reflex_logfire.span(
            "react",
            channel_id=target_address.channel_tentacle_id,
            agent_id=agent.id,
            conversation_address=str(target_address),
            streaming=channel.config.stream.enabled if channel is not None else True,
            resume_batch_id=str(self.resume_batch_id) if self.resume_batch_id else None,
        ) as span:
            async with deps.gateway.driving(
                session, conversation_id=state.conversation_id
            ):
                result = await deps.drive(state, suspender, events())
                if isinstance(result, AgentRunResult):
                    span.set_attribute("react.run_id", result.run_id)
                    span.set_attribute(
                        "react.deferred",
                        isinstance(result.output, DeferredToolRequests),
                    )
                if self.resume_batch_id is not None:
                    await deps.action_manager.mark_batch(
                        self.resume_batch_id, "completed", completed=True
                    )
                next_node = await deps.finish(state, session, suspender, result)

        if not (
            isinstance(next_node, End)
            and isinstance(next_node.data, ReflexResult)
            and next_node.data.result is not None
        ):
            return next_node

        messages = await deps.thread_manager.pending_prompt_messages(thread, agent.id)
        if not messages:
            return next_node
        state.interruption.check()
        if (
            origin is not None
            and agent.octomate.active_reflexes[origin].interrupt_requested
        ):
            raise RunInterrupted
        state.source_target = target
        state.trigger_message = messages[-1]
        state.user_messages = messages
        state.source_thread_address = target_address
        state.source_thread_message_ids = [message.id for message in messages]
        state.chat_recap = ""
        state.continuation_prompt = None
        state.decision = decision.model_copy(update={"brief": ""})
        state.run_name = "react"
        return React()

    @asynccontextmanager
    async def steering(
        self,
        ctx: GraphRunContext[ReflexState, ReflexDeps],
        agent: AgentTentacle[Any, Any],
        invocation: Invocation,
    ) -> AsyncGenerator[None]:
        topic = InvocationTopic(invocation.id)
        active = agent.octomate.active_reflexes[ctx.state.execution_thread.key]
        async with MemoryFiber[Signal]() as signals:
            reader = asyncio.create_task(self.steer(ctx, agent, invocation, signals))
            try:
                with agent.deps.nerves.signals.accept(topic, signals):
                    active.ready.set_result(topic)
                    yield
            finally:
                active.ready = asyncio.Future()
                reader.cancel()
                with suppress(asyncio.CancelledError):
                    await reader

    async def steer(
        self,
        ctx: GraphRunContext[ReflexState, ReflexDeps],
        agent: AgentTentacle[Any, Any],
        invocation: Invocation,
        signals: MemoryFiber[Signal],
    ) -> None:
        threads = ctx.deps.thread_manager
        thread = ctx.state.execution_thread
        async for signal in signals:
            try:
                if not isinstance(signal, NudgeSignal):
                    raise ValueError("An invocation expects a nudge")
                messages = await threads.pending_prompt_messages(thread, agent.id)
                if not messages:
                    continue
                prompt = await threads.prepare_prompt(
                    threads.render_prompt(messages),
                    [
                        segment.data.file_id
                        for message in messages
                        for segment in message.segments
                        if isinstance(segment, FileSegment)
                        and isinstance(segment.data, StoredFileData)
                    ],
                    invocation=invocation,
                )
                if not prompt:
                    raise ValueError("A nudge requires message content")
                if await agent.steer(invocation, prompt):
                    await threads.advance_cursor(thread, position=messages[-1].id)
            except Exception as error:
                await ctx.deps.report(ctx.state, error)


# React and the three nodes it hands off to name each other in their `run` return
# hints, and pydantic-graph resolves those hints against this module's globals when
# the graph is built — so `if TYPE_CHECKING` is not enough, the names must really be
# here. Importing them at the top would deadlock the cycle (react would be half-built
# when summon asked for it), so the cycle is closed here instead, after `React`
# exists. `nodes/__init__` imports this module first to keep that order.
from octomate.reflex.nodes.scheme import Scheme  # noqa: E402
from octomate.reflex.nodes.summon import Summon  # noqa: E402
from octomate.reflex.nodes.teleport import Teleport  # noqa: E402
