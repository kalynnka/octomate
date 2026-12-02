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
from octomate.managers.habitat import RunInterrupted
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
from octomate.schemas.thread import ThreadKey
from octomate.schemas.triage import ResponseTargetMode, SummonDecision
from octomate.signals import AwakeSignal, CommandSignal, ContinueSignal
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
    "reflex_graph",
    "run_reflex",
]


def build_reflex_graph(
    entry: type[ReflexEntryT] = Awake,
) -> Graph[ReflexState, ReflexDeps, ReflexEntryT, ReflexGraphResult]:
    """Wire the reflex nodes into a runnable graph, entered at `entry`.

    Every edge comes from the nodes' own `run` return annotations, so the shape
    stays declared where the transition is written rather than in a second list
    here. A graph declares the one node it is entered at: a signal wakes the
    whole reflex, so that is `Awake`, and only a test wires the same nodes with
    a different door to exercise a stretch of them on its own.
    """
    builder = GraphBuilder(
        name="reflex",
        state_type=ReflexState,
        deps_type=ReflexDeps,
        input_type=entry,
        # `TypeExpression` is pydantic-graph's stand-in for a union in a
        # `type[...]` position — the result may also be a direct command outcome.
        output_type=TypeExpression[ReflexGraphResult],
    )
    builder.add(
        builder.edge_from(builder.start_node).to(entry),
        builder.node(Awake),
        builder.node(Command),
        builder.node(Route),
        builder.node(Summon),
        builder.node(React),
        builder.node(Scheme),
        builder.node(Teleport),
        builder.node(ResumeDeferred),
    )
    # Entering anywhere but the top necessarily strands the nodes above it, so the
    # reachability check only means something for the real entry.
    return builder.build(validate_graph_structure=entry is Awake)


reflex_graph = build_reflex_graph()


async def run_reflex(
    signal: AwakeSignal, *, origin: ChannelAddress, state: ReflexState, deps: ReflexDeps
) -> ReflexGraphResult:
    """Wake the reflex with `signal`, and say so on the nerve before anything
    else. A failure is reported where the kick came from, and the reflex falls
    asleep last whatever happened."""
    continuation = isinstance(signal, ContinueSignal)
    woke_at = (
        signal.woke_at
        if isinstance(signal, ContinueSignal) and signal.woke_at is not None
        else now_utc()
    )
    if isinstance(signal, CommandSignal):
        state.command_request_id = signal.request_id
    outcome: KickOutcome = "failed"
    command_outcome: CommandOutcome | None = None
    try:
        if not continuation:
            await deps.impulses.send(
                Impulse(ReflexAwakeEvent(request_id=state.command_request_id), origin)
            )
            await deps.impulses.send(
                Impulse(ReflexPhaseChangedEvent(phase="preparing"), origin)
            )
        state.interruption.check()
        state.thread = await deps.admit(signal, owner_id=state.user_profile.user_id)
        result = await reflex_graph.run(
            inputs=Awake(signal=signal), state=state, deps=deps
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
                if deps.executor is not None:
                    deps.agent(deps.executor).octomate.active_reflexes.pop(
                        ThreadKey.model_validate(origin), None
                    )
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
