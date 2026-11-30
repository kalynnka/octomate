"""The registry of persisted user-owned projects."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from octomate.database import async_session
from octomate.managers.base import Manager
from octomate.schemas.project import Project
from octomate.schemas.thread import Thread


class ProjectManager(Manager):
    """Load stored projects and index their enabled roots for native sessions."""

    def __init__(self) -> None:
        self.projects: dict[str, Project] = {}
        # (resolved root, project name), deepest first, so the first hit is the
        # longest prefix and a monorepo plus a sub-package can both be projects.
        self.roots: list[tuple[Path, str]] = []

    def get(self, name: str) -> Project | None:
        """The project called ``name``, or None if none is registered as it. Disabled
        ones answer too — a thread filed under one still has to say where it was.

        Reads the cache the registry keeps, so it does no IO and is safe from a sync
        caller.
        """
        return self.projects.get(name)

    async def of(self, thread: Thread) -> Project | None:
        """The project this thread's work runs in, or None when it runs in none.

        Disabled projects retain their thread attribution but offer no working root.
        The loaded registry determines which projects are currently available.
        """
        attributed = await thread.project
        if attributed is None:
            return None
        project = self.get(attributed.name)
        return project if project is not None and project.enabled else None

    def list(self) -> list[Project]:
        """Every registered project."""
        return list(self.projects.values())

    def resolve(self, cwd: Path) -> str | None:
        """The name of the project ``cwd`` is in, or None if none holds it yet.

        Resolved before comparing, because `is_relative_to` is lexical: `/tmp` against
        a registered `/private/tmp`, or a symlinked home, would otherwise miss silently.
        """
        resolved = cwd.resolve()
        for root, name in self.roots:
            if resolved.is_relative_to(root):
                return name
        return None

    async def load(self) -> None:
        """Read every stored project into the cache and the resolution index.

        One pass at startup, because a project resolves by existing: nothing narrows
        the registry to a subset that some other source still vouches for.
        """
        async with async_session() as session:
            self.index(await session.list(Project, limit=None))

    def index(self, projects: Iterable[Project]) -> None:
        """Rebuild the by-name map and the resolution index from `projects`.

        Every project is kept by name, disabled ones included, so a thread filed under
        one still reads back and its name stays taken. Only enabled projects get
        resolution roots; loading does not inspect or change their storage.

        Roots are sorted deepest first, so the first hit is the longest prefix and a
        monorepo plus a package inside it can both be projects.
        """
        self.projects = {project.name: project for project in projects}
        self.roots = sorted(
            (
                (root.resolve(), project.name)
                for project in self.projects.values()
                if project.enabled
                for root in (project.root, *project.extra_roots)
            ),
            key=lambda pair: len(pair[0].parts),
            reverse=True,
        )
