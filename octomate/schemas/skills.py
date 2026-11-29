"""Installed skill manifests and their links to tracked files."""

from datetime import UTC, datetime
from typing import Annotated

from arcanus import BaseTransmuter, Identity, MappedRelationship, RelationMap
from fastmcp.skills import SkillManifest
from pydantic import UUID7, AwareDatetime, ConfigDict, Field
from uuid_utils.compat import uuid7

from octomate.models import skills as skill_models
from octomate.schemas.base import sqlalchemy_materia
from octomate.schemas.files import File


@sqlalchemy_materia.bless(skill_models.Skill)
class Skill(BaseTransmuter):
    """An immutable installation snapshot, visible only to its registered owner."""

    model_config = ConfigDict(from_attributes=True)

    id: Annotated[UUID7, Identity] = Field(default_factory=uuid7, frozen=True)
    owner_id: UUID7 = Field(description="Registered user who installed this skill.")
    manifest: SkillManifest = Field(
        description="Validated frontmatter and file integrity metadata at installation."
    )
    created_at: AwareDatetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="When this skill snapshot was installed, in UTC.",
    )
    files: RelationMap[str, File] = MappedRelationship(
        description="Owned files keyed by their relative paths in the manifest."
    )
