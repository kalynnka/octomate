"""Installed skill manifests and their links to tracked files."""

from datetime import UTC, datetime
from pathlib import PureWindowsPath
from re import fullmatch
from shlex import split
from typing import Annotated, Literal
from urllib.parse import unquote

from arcanus import (
    BaseTransmuter,
    Identity,
    MappedRelationship,
    RelationCollection,
    RelationMap,
    Relationships,
)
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
    pack_id: UUID7 = Field(description="Installation pack containing this skill.")
    owner_id: UUID7 = Field(
        exclude=True,
        description="Registered user who installed this skill.",
    )
    manifest: SkillManifest = Field(
        description="Validated frontmatter and file integrity metadata at installation."
    )
    created_at: AwareDatetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="When this skill snapshot was installed, in UTC.",
    )
    files: RelationMap[str, File] = MappedRelationship(
        exclude=True,
        description="Owned files keyed by their relative paths in the manifest.",
    )


class GitHubSkillSource(BaseModel):
    """Import one standard skill directory from a public GitHub repository."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["github"] = Field(description="Import a GitHub skill directory.")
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


class VercelSkillSource(BaseModel):
    """Install a public repository's skills, optionally selecting one by name."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["vercel"] = Field(
        description="Install repository skills through a Vercel Skills command."
    )
    command: str = Field(
        min_length=1,
        description="Vercel Skills npx skills add <public GitHub source> [--skill <name>] command; parsed, never executed.",
    )

    def resolve(self) -> tuple[GitHubSkillSource, str | None]:
        """Resolve an install hint into a public source and optional skill name.

        Confirmation and copy flags do not affect service snapshots. Other CLI
        behavior, including agent targeting and filesystem scope, is rejected.
        """
        args = split(self.command)
        if args[:2] in (["npx", "-y"], ["npx", "--yes"]):
            args.pop(1)
        if (
            len(args) < 4
            or args[0] != "npx"
            or args[1] not in {"skills", "skills@latest"}
            or args[2] != "add"
        ):
            raise ValueError(
                "This field accepts npx skills add … commands only. "
                "For other installation commands, select GitHub repo "
                "and paste the skill's GitHub URL."
            )
        url = args[3]
        name: str | None = None
        options = iter(args[4:])
        for option in options:
            if option in {"-y", "--yes", "--copy"}:
                continue
            if option not in {"-s", "--skill"} or name is not None:
                raise ValueError("Select exactly one skill; unsupported command option")
            name = next(options, "")
        if name is not None and (
            len(name) > 64 or not fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name)
        ):
            raise ValueError("Provide one exact skill name after --skill")
        if fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", url):
            url = f"https://github.com/{url}"
        return GitHubSkillSource.model_validate({"source": "github", "url": url}), name


SkillInstallRequest = Annotated[
    GitHubSkillSource | VercelSkillSource, Field(discriminator="source")
]


class ArchiveSkillSource(BaseModel):
    """An uploaded archive, independent of any upstream repository."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["upload"] = "upload"


class PreparedSkillSource(BaseModel):
    """Files supplied directly through the MCP installation tool."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["prepared"] = "prepared"


SkillSource = Annotated[
    GitHubSkillSource | VercelSkillSource | ArchiveSkillSource | PreparedSkillSource,
    Field(discriminator="source"),
]


@sqlalchemy_materia.bless(skill_models.SkillPack)
class SkillPack(BaseTransmuter):
    """An owned installation; its skills retain their individual resource IDs."""

    model_config = ConfigDict(from_attributes=True)

    id: Annotated[UUID7, Identity] = Field(default_factory=uuid7, frozen=True)
    owner_id: UUID7 = Field(
        exclude=True,
        description="Registered user who installed this pack.",
    )
    name: str = Field(min_length=1, description="Display name of this skill pack.")
    description: str | None = Field(
        default=None,
        description="Published description captured at installation, when available.",
    )
    source: SkillSource | None = Field(
        description="Installation source, or unknown for installations predating packs."
    )
    created_at: AwareDatetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="When this skill pack was installed, in UTC.",
    )
    skills: RelationCollection[Skill] = Relationships(
        description="Individually readable skill snapshots installed together."
    )
