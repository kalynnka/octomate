from __future__ import annotations

from pathlib import Path
from typing import Annotated

from arcanus import BaseTransmuter, Identity, Relation
from pydantic import UUID7, ConfigDict, Field, StringConstraints, computed_field
from uuid_utils.compat import uuid7

from octomate.models import project as project_models
from octomate.schemas.base import sqlalchemy_materia
from octomate.schemas.volumes import Volume


@sqlalchemy_materia.bless(project_models.Project)
class Project(BaseTransmuter):
    """A named, user-owned volume; Git is optional content inside it."""

    model_config = ConfigDict(
        from_attributes=True, extra="forbid", validate_assignment=True
    )

    id: Annotated[UUID7, Identity] = Field(default_factory=uuid7, frozen=True)
    owner_id: UUID7 = Field(
        frozen=True,
        description="The registered user who owns this project.",
    )
    volume_id: UUID7 = Field(
        frozen=True,
        description="The project's persistent storage, independent of thread working volumes.",
    )
    volume: Relation[Volume] = Field(
        default_factory=Relation,
        frozen=True,
        exclude=True,
        description="The required persistent volume, loaded with the project.",
    )
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] = (
        Field(
            description="Project name, unique within its owner.",
        )
    )
    description: str | None = Field(
        default=None,
        description=(
            "What this project is, for a human reading the registry and for a model "
            "choosing between registered projects. Not agent instructions: those live "
            "in the project's own `AGENTS.md`/`CLAUDE.md`."
        ),
    )
    enabled: bool = Field(
        default=True,
        description=(
            "Whether this project is available for new work. Disabled projects retain "
            "their identities and existing thread bindings."
        ),
    )

    @computed_field
    @property
    def root(self) -> Path:
        """Current host storage path, derived from the loaded volume."""
        return self.volume.value.path
