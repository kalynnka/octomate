from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated

from arcanus import BaseTransmuter, Identity, Relation
from pydantic import (
    UUID7,
    BeforeValidator,
    ConfigDict,
    Field,
    GetPydanticSchema,
    StringConstraints,
    TypeAdapter,
)
from pydantic_core import core_schema
from uuid_utils.compat import uuid7

from octomate.models import project as project_models
from octomate.schemas.base import sqlalchemy_materia
from octomate.schemas.volumes import GitVolume


def local_path(value: str | Path) -> str:
    """A project root, normalized: an absolute local path with a name to go by.

    `~` is expanded here for the reason `ConfigPath` exists: pydantic keeps `~/...`
    literal, and `Path("~/x").resolve()` yields ``<cwd>/~/x`` — a root like that
    matches nothing, silently. A relative root is made absolute for the same reason,
    since it would otherwise hang off whatever directory Octomate was started in.

    A url is refused rather than mangled: `Path("file:///srv/x")` is a perfectly real
    relative path, and it matches nothing. That check runs before the `Path` is built
    because `PurePath` collapses `://` to `:/`, and the scheme stops being visible.

    Having a name is the one thing a root needs that a directory does not, so that
    everything downstream gets a directory it can call the project by.

    The directory need not be mounted or present when its stored project is loaded.
    """
    if "://" in str(value):
        raise ValueError(f"{value!r} is a url; a root is a plain local path")
    path = Path(value).expanduser().absolute()
    if not path.name:
        raise ValueError(f"{path} is the filesystem root, not a project")
    return str(path)


# Symlinks are left alone — the manager resolves both sides when it compares.
LocalPath = Annotated[Path, BeforeValidator(local_path)]


@sqlalchemy_materia.bless(project_models.Project)
class Project(BaseTransmuter):
    """A user-owned local directory whose files are tracked in Git volumes."""

    model_config = ConfigDict(
        from_attributes=True, extra="forbid", validate_assignment=True
    )

    id: Annotated[UUID7, Identity] = Field(default_factory=uuid7, frozen=True)
    # The shared attribute is a string; each variant validates its own literal.
    kind: Annotated[
        str,
        GetPydanticSchema(
            lambda source, handler: core_schema.literal_schema(["project"])
        ),
    ] = Field(default="project", frozen=True)
    owner_id: UUID7 = Field(
        frozen=True,
        description="The registered user who owns this project.",
    )
    volume_id: UUID7 = Field(
        frozen=True,
        description="The project's canonical Git storage, independent of thread working volumes.",
    )
    volume: Relation[GitVolume] = Field(
        default_factory=Relation,
        frozen=True,
        exclude=True,
        description="The required canonical Git volume, loaded with the project.",
    )
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] = (
        Field(
            description="Project name, unique within its owner.",
        )
    )
    root: LocalPath = Field(
        frozen=True,
        description="The directory this project is, as an absolute local path.",
    )
    extra_roots: list[LocalPath] = Field(
        default_factory=list,
        frozen=True,
        description=(
            "Further directories that are also this project — a settings tree, a "
            "sibling checkout — each an absolute local path."
        ),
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

    @property
    def roots(self) -> tuple[Path, ...]:
        """Every directory that is this project: `root`, then any `extra_roots`."""
        return (self.root, *self.extra_roots)

    def contains(self, path: Path) -> bool:
        """Whether `path` is one of this project's roots, or inside one.

        Both sides are resolved, because `is_relative_to` is lexical: a `..` and a
        symlink are the whole attack surface of a check that compares the string it
        was handed. A path that does not exist resolves fine, which is what a write
        creating a file needs.
        """
        resolved = path.resolve()
        return any(resolved.is_relative_to(root.resolve()) for root in self.roots)


@sqlalchemy_materia.bless(project_models.GithubProject)
class GithubProject(Project):
    """A locally Git-tracked project connected to a GitHub repository."""

    kind: Annotated[
        str,
        GetPydanticSchema(
            lambda source, handler: core_schema.literal_schema(["github"])
        ),
    ] = Field(default="github", frozen=True)
    remote_url: str = Field(
        pattern=r"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)[^/\s?#]+/[^/\s?#]+/?$",
        description="The GitHub repository URL, using HTTPS or Git over SSH.",
    )
    mcp_id: UUID7 | None = Field(
        default=None,
        description="The owner's selected GitHub MCP installation. Unset projects require a connection before remote Git operations.",
    )

    @property
    def https_url(self) -> str:
        """The repository's canonical HTTPS endpoint, without credentials or URL escapes."""
        match = re.fullmatch(
            r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
            r"([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9_.-]+)/?",
            self.remote_url,
        )
        if match is None or match[2].removesuffix(".git") in {"", ".", ".."}:
            raise ValueError("Invalid GitHub repository URL")
        return f"https://github.com/{match[1]}/{match[2].removesuffix('.git')}.git"


type ProjectVariant = Annotated[Project | GithubProject, Field(discriminator="kind")]
ProjectAdapter = TypeAdapter(ProjectVariant)
