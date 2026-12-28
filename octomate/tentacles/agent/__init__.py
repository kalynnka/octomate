"""Agent tentacle base contracts and inbound signal siphon."""

from __future__ import annotations

from octomate.tentacles.agent.base import AgentInk, AgentSpecInput, AgentTentacle
from octomate.tentacles.agent.siphon import AgentSiphon

__all__ = [
    "AgentInk",
    "AgentSiphon",
    "AgentSpecInput",
    "AgentTentacle",
]
