"""Shared agent configuration and routing metadata."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from octomate.config.habitat import HabitatMode, HabitatName
from octomate.types.volumes import ProtectedPath

type AgentStatus = Literal[
    "unavailable", "unconfigured", "signed out", "check failed", "credentials detected"
]
type AgentRouteModelName = Annotated[str, Field(min_length=1)]
type ProtectedPaths = Annotated[
    tuple[ProtectedPath, ...],
    Field(
        description="Paths relative to the managed home that SRT protects from reads "
        "and writes across connected agents. A supplied list replaces this agent's defaults."
    ),
]


def probe_cli(binary: Path, *args: str, login_status: bool = True) -> AgentStatus:
    if not binary.is_file() or not os.access(binary, os.X_OK):
        return "unavailable"
    try:
        status = subprocess.run(
            [binary, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "check failed"
    match status.returncode:
        case 0:
            return "credentials detected"
        case 1 if login_status:
            return "signed out"
        case _:
            return "check failed"


class AgentHabitatConfig(BaseModel, extra="forbid"):
    """An agent's selection of a named habitat and execution mode."""

    name: HabitatName = Field(default="native", description="Configured habitat name.")
    mode: HabitatMode | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Execution mode for this agent. Omit to use the first compatible mode in the habitat's preference order.",
    )


class AgentConfig(BaseModel):
    """What every agent tentacle's config block declares, whichever runtime it
    drives: the agent reads the same way everywhere — declared and enabled, or
    absent — and carries its own half of the gateway switch."""

    type: str
    habitat: AgentHabitatConfig = Field(
        default_factory=AgentHabitatConfig,
        description="Habitat and mode for driven runs. Agents selecting the same name share one runtime per user.",
    )
    protected_paths: ProtectedPaths = ()
    icon_url: str | None = Field(
        default=None,
        description="Browser-loadable icon URL or absolute URL path. Null uses the "
        "tentacle's default icon; an empty string uses its text name instead.",
    )

    enabled: bool = Field(
        default=True,
        description="Whether to register the tentacle when its config block exists.",
    )
    host_provider: bool = Field(
        default=False,
        description="Probe this agent's host CLI at startup and list detected credentials "
        "as `octomate-<tentacle-id>`. Agents without a host probe add no provider.",
    )
    gateway: bool = Field(
        default=True,
        description="Whether this agent's driven turns offer the gateway spells — "
        "routing, and binding a thread to a project. Off, no channel connection can "
        "switch them on for it.",
    )

    def probe_host_provider(self) -> AgentStatus:
        """Check for local credentials without starting a model request."""
        return "unavailable"
