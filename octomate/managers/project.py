"""Database-backed project lookup and native working-directory resolution."""

from __future__ import annotations

from pathlib import Path

from anyio import Path as AsyncPath
from pydantic import UUID7

from octomate.database import async_session
from octomate.managers.base import Manager
from octomate.schemas.project import Project
from octomate.schemas.thread import Thread


class ProjectManager(Manager):
    """Read persisted projects without retaining a process-local catalog."""

    async def get(
        self,
        owner_id: UUID7,
        *,
        project_id: UUID7 | None = None,
        name: str | None = None,
        thread: Thread | None = None,
    ) -> Project | None:
        """The owner's project matching all supplied filters; at least one is required.

        ID and name lookups include disabled projects. A thread lookup uses its
        stored project ID, refuses missing or foreign bindings, and returns None
        for unbound threads or disabled projects.
        """
        if project_id is None and name is None and thread is None:
            raise ValueError("Project lookup requires an ID, name, or thread")
        if thread is not None and thread.project_id is None:
            return None
        expressions = [Project["owner_id"] == owner_id]
        if project_id is not None:
            expressions.append(Project["id"] == project_id)
        if name is not None:
            expressions.append(Project["name"] == name)
        if thread is not None:
            expressions.append(Project["id"] == thread.project_id)
        async with async_session() as session:
            project = await session.one_or_none(Project, expressions=expressions)
        if thread is None:
            return project
        if project is None:
            raise FileNotFoundError("Project not found")
        return project if project.enabled else None

    async def list(self, owner_id: UUID7) -> list[Project]:
        """The owner's persisted projects, including disabled ones."""
        async with async_session() as session:
            return list(
                await session.list(
                    Project, expressions=[Project["owner_id"] == owner_id], limit=None
                )
            )

    async def resolve(self, owner_id: UUID7, cwd: Path) -> Project | None:
        """The owner's enabled project whose root most closely contains ``cwd``.

        Resolve paths before comparing so symlinks and alternate spellings of the
        same directory match. Roots are read anew on each call.
        """
        resolved = await AsyncPath(cwd).resolve()
        async with async_session() as session:
            projects = await session.list(
                Project,
                expressions=[
                    Project["owner_id"] == owner_id,
                    Project["enabled"].is_(True),
                ],
                limit=None,
            )
        roots = [
            (await AsyncPath(root).resolve(), project)
            for project in projects
            for root in project.roots
        ]
        roots.sort(key=lambda pair: len(pair[0].parts), reverse=True)
        for root, project in roots:
            if resolved.is_relative_to(root):
                return project
        return None
