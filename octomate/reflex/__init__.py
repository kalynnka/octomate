"""The reflex graph: how an inbound signal becomes an agent turn, and the state,
deps and results that run carries. Re-exports what callers need."""

from octomate.reflex.graph import (
    Awake,
    DeferredResult,
    ReflexDeps,
    ReflexGraphResult,
    ReflexResult,
    ReflexState,
    ResponseTarget,
    ResponseTargetMode,
    SummonDecision,
    driven_reflex_graph,
    native_reflex_graph,
    run_reflex,
)
from octomate.reflex.state import ActiveReflex
from octomate.reflex.suspender import ReflexSuspender

__all__ = [
    "ActiveReflex",
    "Awake",
    "DeferredResult",
    "ReflexDeps",
    "ReflexGraphResult",
    "ReflexResult",
    "ReflexState",
    "ReflexSuspender",
    "ResponseTarget",
    "ResponseTargetMode",
    "SummonDecision",
    "driven_reflex_graph",
    "native_reflex_graph",
    "run_reflex",
]
