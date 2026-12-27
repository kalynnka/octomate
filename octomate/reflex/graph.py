"""Wiring for the reflex graph.

The nodes live one per module under `nodes/`; this is where they are assembled
into a runnable graph. Names the rest of the project imports from
`octomate.reflex.graph` are re-exported here so the split stays invisible to
callers.
"""

from __future__ import annotations

import asyncio

from pydantic_ai._utils import now_utc
from pydantic_graph import Graph, GraphBuilder, TypeExpression

from octomate.events import (
    ReflexAsleepEvent,
    ReflexAwakeEvent,
    ReflexPhaseChangedEvent,
)
from octomate.managers.invocation import RunInterrupted
from octomate.nerve import Impulse
from octomate.reflex.nodes import (
    Awake,
    Command,
    React,
    ResumeDeferred,
    Route,
    Scheme,
    Summon,
    Teleport,
)
from octomate.reflex.state import (
    DeferredResult,
    ReflexDeps,
    ReflexEntryT,
    ReflexGraphResult,
    ReflexResult,
    ReflexState,
    ResponseTarget,
)
from octomate.schemas.commands import (
    CommandError,
    CommandOutcome,
    CommandOutcomeEvent,
    CommandResult,
)
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.triage import AgentRouteKey, ResponseTargetMode, SummonDecision
from octomate.signals import (
    AwakeSignal,
    CommandSignal,
    ContinueSignal,
    DrivenAwakeSignal,
    NativeAwakeSignal,
)
from octomate.types.threads import KickOutcome

__all__ = [
    "Awake",
    "Command",
    "DeferredResult",
    "React",
    "ReflexDeps",
    "ReflexEntryT",
    "ReflexGraphResult",
    "ReflexResult",
    "ReflexState",
    "ResponseTarget",
    "ResponseTargetMode",
    "ResumeDeferred",
    "Route",
    "Scheme",
    "Summon",
    "SummonDecision",
    "Teleport",
    "build_reflex_graph",
    "driven_reflex_graph",
    "native_reflex_graph",
    "run_reflex",
]


def build_reflex_graph(
    entry: type[ReflexEntryT],
) -> Graph[ReflexState, ReflexDeps, ReflexEntryT, ReflexGraphResult]:
    """Build the route reachable from an explicit entry, using node return types."""
    builder = GraphBuilder[ReflexState, ReflexDeps, ReflexEntryT, ReflexGraphResult](
        name="reflex",
        state_type=ReflexState,
        deps_type=ReflexDeps,
        input_type=entry,
        output_type=TypeExpression[ReflexGraphResult],
    )
    builder.add_reachable(entry)
    builder.add(builder.edge_from(builder.start_node).to(entry))
    return builder.build()


driven_reflex_graph = build_reflex_graph(Awake)
native_reflex_graph = build_reflex_graph(React)


async def run_reflex(
    signal: AwakeSignal,
    *,
    origin: ChannelAddress,
    state: ReflexState,
    deps: ReflexDeps,
) -> ReflexGraphResult:
    """Enter the driven or native route under one shared reflex lifecycle.

    Report failures at the origin, record the kick, and publish sleep last.
    """
    if deps.executor is None:
        raise ValueError("Running a reflex requires an executor")
    reflexes = deps.agent(deps.executor).octomate.active_reflexes
    active = reflexes.get(origin.key)
    if active is None:
        raise RuntimeError(f"No active reflex registered for {origin.key}")
    started = signal.woke_at if isinstance(signal, ContinueSignal) else None
    if started is not None and (
        active.started_at != started or active.owner_id != state.user_profile.user_id
    ):
        raise RuntimeError("The continuation does not belong to this active reflex")
    woke_at = started or now_utc()
    if isinstance(signal, CommandSignal):
        state.command_request_id = signal.request_id
    outcome: KickOutcome = "failed"
    command_outcome: CommandOutcome | None = None
    try:
        if started is None:
            await deps.impulses.send(
                Impulse(ReflexAwakeEvent(request_id=state.command_request_id), origin)
            )
            await deps.impulses.send(
                Impulse(ReflexPhaseChangedEvent(phase="preparing"), origin)
            )
        state.interruption.check()
        match signal:
            case NativeAwakeSignal():
                if deps.source is None:
                    raise ValueError("the native route requires an attached source")
                state.thread = await deps.admit(
                    signal.address.key,
                    owner_id=state.user_profile.user_id,
                )
                state.preferences = await deps.invocations.prepare(
                    state.user_profile.user_id, deps.agents, {}
                )
                state.conversation_id = signal.conversation_id
                state.selection = AgentRouteKey(signal.agent_id, None)
                state.source_target = state.target = deps.resolve_target(signal.address)
                result = await native_reflex_graph.run(
                    inputs=React(source=deps.source), state=state, deps=deps
                )
            case _:
                entry = Awake(signal)
                if state.thread is None:
                    state.thread = await entry.admit(deps, state)
                if active.preferences is None:
                    active.preferences = await deps.invocations.prepare(
                        state.user_profile.user_id,
                        deps.agents,
                        signal.agent_preferences
                        if isinstance(signal, DrivenAwakeSignal)
                        else {},
                    )
                state.preferences = active.preferences
                result = await driven_reflex_graph.run(
                    inputs=entry, state=state, deps=deps
                )
        state.interruption.check()
        if isinstance(result, DeferredResult):
            outcome = "deferred"
        elif isinstance(result, ReflexResult):
            outcome = result.outcome
        elif not isinstance(result, CommandError):
            outcome = "completed"
        if not state.dispatched and state.command_request_id is not None:
            command_outcome = (
                result
                if isinstance(result, CommandError | CommandResult)
                else CommandResult()
            )
        return result
    except RunInterrupted:
        outcome = "cancelled"
        interrupted = CommandError(status="failed", message="Run interrupted.")
        if state.command_request_id is not None:
            command_outcome = interrupted
        return interrupted
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except Exception as error:
        await deps.report(state, error)
        raise
    finally:
        if not state.dispatched:
            try:
                # Filed before the reflex is heard asleep, so whoever reads the thread
                # again on that word finds how long the kick took.
                if state.thread is not None:
                    await deps.thread_manager.record_kick(
                        state.thread, woke_at=woke_at, outcome=outcome
                    )
                if command_outcome is not None:
                    await deps.impulses.send(
                        Impulse(
                            CommandOutcomeEvent(
                                outcome=command_outcome,
                                request_id=state.command_request_id,
                            ),
                            origin,
                        )
                    )
            finally:
                active = reflexes.pop(origin.key)
                active.asleep.set_result(outcome)
                await deps.impulses.send(
                    Impulse(
                        ReflexAsleepEvent(
                            outcome=outcome, request_id=state.command_request_id
                        ),
                        state.target.address
                        if state.target and state.target.address
                        else origin,
                    )
                )
