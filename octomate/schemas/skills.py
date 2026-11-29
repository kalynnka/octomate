"""Installed skill manifests and their links to tracked files."""

from datetime import UTC, datetime
from pathlib import PureWindowsPath
from typing import Annotated
from urllib.parse import unquote

from arcanus import BaseTransmuter, Identity, MappedRelationship, RelationMap
from fastmcp.skills import SkillManifest
from pydantic import (
    UUID7,
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
)
from uuid_utils.compat import uuid7

from octomate.models import skills as skill_models
from octomate.schemas.base import sqlalchemy_materia
from octomate.schemas.files import File
from octomate.types.oauth import HttpsUrl


def validate_skill_file_path(path: str) -> str:
    """Reject unsafe package keys before any filesystem path normalization."""
    if (
        path.startswith("/")
        or PureWindowsPath(path).drive
        or "\\" in path
        or "\x00" in path
        or any(part in {"", ".", ".."} for part in path.split("/"))
    ):
        raise ValueError(
            "Skill file paths must be relative POSIX paths without a drive, "
            "backslash, NUL, or empty, '.' or '..' segments"
        )
    return path


SkillFilePath = Annotated[
    str,
    Field(
        strict=True,
        min_length=1,
        description=(
            "POSIX file path relative to the skill root, not a host filesystem path. "
            "No drive, leading slash, backslash, NUL, or empty, '.' or '..' segments."
        ),
    ),
    AfterValidator(validate_skill_file_path),
]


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


class SkillInfo(BaseModel):
    """An installed skill's inspectable manifest without storage keys or file bytes."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID7
    manifest: SkillManifest
    created_at: AwareDatetime


class SkillInstallRequest(BaseModel):
    """Import one standard skill directory from a public GitHub repository."""

    model_config = ConfigDict(extra="forbid")

    url: HttpsUrl = Field(
        description="Public GitHub repository, directory, or SKILL.md URL."
    )

    @field_validator("url")
    @classmethod
    def github_skill_url(cls, url: HttpsUrl) -> HttpsUrl:
        if (
            url.host != "github.com"
            or url.port not in {None, 443}
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("Use a public github.com URL without credentials or query")
        parts = (url.path or "").strip("/").split("/")
        if len(parts) != 2 and (
            len(parts) < 4
            or parts[2] not in {"tree", "blob"}
            or (parts[2] == "blob" and parts[-1] != "SKILL.md")
        ):
            raise ValueError("Use a GitHub repository, directory, or SKILL.md URL")
        if any(unquote(part) in {"", ".", ".."} for part in parts):
            raise ValueError("GitHub skill URL contains an invalid path")
        return url
