"""Agent tentacle base contracts and inbound signal siphon."""

from __future__ import annotations

from octomate.tentacles.agent.base import (
    AgentInk,
    AgentSpecInput,
    AgentTentacle,
    RunOptions,
)
from octomate.tentacles.agent.siphon import AgentSiphon
from octomate.tentacles.agent.traits import DrivingTrait, NativeTrait, TranscriptTrait

__all__ = [
    "AgentInk",
    "AgentSiphon",
    "AgentSpecInput",
    "AgentTentacle",
    "DrivingTrait",
    "NativeTrait",
    "RunOptions",
    "TranscriptTrait",
]
