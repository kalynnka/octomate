"""Shared agent configuration and routing metadata."""

from __future__ import annotations

import builtins
from typing import Annotated, ClassVar

from octomate_protocol.config import HabitatType
from pydantic import BaseModel, Field, model_validator

from octomate.config.habitat import BaseHabitatConfig, HabitatName
from octomate.types.volumes import ProtectedPath

type AgentRouteModelName = Annotated[str, Field(min_length=1)]
type ProtectedPaths = Annotated[
    tuple[ProtectedPath, ...],
    Field(
        description="Paths relative to the managed home that SRT protects from reads "
        "and writes across connected agents. A supplied list replaces this agent's defaults."
    ),
]


class AgentConfig(BaseModel):
    """What every agent tentacle's config block declares, whichever runtime it
    drives: the agent reads the same way everywhere — declared and enabled, or
    absent — and carries its own half of the gateway switch."""

    habitat_types: ClassVar[tuple[HabitatType, ...]] = (
        HabitatType.native,
        HabitatType.hosted,
    )

    # A project can require a different execution transport from the agent default.
    project_habitats: ClassVar[tuple[builtins.type[BaseHabitatConfig], ...]] = ()

    type: str
    habitat: HabitatName = Field(
        default="native",
        description="Name of the configured habitat used for driven runs. Agents selecting the same name share one runtime per user.",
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
    gateway: bool = Field(
        default=True,
        description="Whether this agent's driven turns offer the gateway spells — "
        "routing, and binding a thread to a project. Off, no channel connection can "
        "switch them on for it.",
    )

    @model_validator(mode="before")
    @classmethod
    def reject_agent_sandbox[T](cls, value: T) -> T:
        if isinstance(value, dict) and "sandbox" in value:
            raise ValueError(
                "Remove sandbox and select a named habitat with habitat "
                "(Codex's own sandbox is its permission_mode)"
            )
        return value
