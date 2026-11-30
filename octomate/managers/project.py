"""Database-backed project lookup and native working-directory resolution."""

from __future__ import annotations

from pathlib import Path

from anyio import Path as AsyncPath

from octomate.database import async_session
from octomate.managers.base import Manager
from octomate.schemas.project import Project
from octomate.schemas.thread import Thread


class ProjectManager(Manager):
    """Read persisted projects without retaining a process-local catalog."""

    async def get(self, name: str) -> Project | None:
        """The project uniquely called ``name``, including disabled projects.

        Missing or ambiguous names return None.
        """
        async with async_session() as session:
            matches = await session.list(
                Project, expressions=[Project["name"] == name], limit=2
            )
        return matches[0] if len(matches) == 1 else None

    async def of(self, thread: Thread) -> Project | None:
        """The enabled project bound to this thread, read by its stored ID.

        Disabled projects retain their thread attribution but offer no working root.
        """
        if thread.project_id is None:
            return None
        async with async_session() as session:
            project = await session.get(Project, thread.project_id)
        return project if project is not None and project.enabled else None

    async def list(self) -> list[Project]:
        """Every persisted project, including disabled ones."""
        async with async_session() as session:
            return list(await session.list(Project, limit=None))

    async def resolve(self, cwd: Path) -> str | None:
        """The name of the enabled project whose root most closely contains ``cwd``.

        Resolve paths before comparing so symlinks and alternate spellings of the
        same directory match. Roots are read anew on each call.
        """
        resolved = await AsyncPath(cwd).resolve()
        async with async_session() as session:
            projects = await session.list(
                Project, expressions=[Project["enabled"].is_(True)], limit=None
            )
        roots = [
            (await AsyncPath(root).resolve(), project.name)
            for project in projects
            for root in project.roots
        ]
        roots.sort(key=lambda pair: len(pair[0].parts), reverse=True)
        for root, name in roots:
            if resolved.is_relative_to(root):
                return name
        return None
