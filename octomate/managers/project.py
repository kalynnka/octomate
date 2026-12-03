"""Owned project creation, lookup and native working-directory resolution."""

from __future__ import annotations

import shutil
from pathlib import Path

from anyio import Path as AsyncPath
from arcanus import Cursor, Page, Relation
from pydantic import UUID7, BaseModel
from uuid_utils.compat import uuid7

from octomate.config.mirrors import GitIdentity
from octomate.database import async_session
from octomate.managers.base import Locks, Manager
from octomate.managers.volumes import VolumeManager
from octomate.schemas.project import GithubProject, Project
from octomate.schemas.thread import Thread
from octomate.schemas.user import User
from octomate.schemas.volumes import GitVolume
from octomate.schemas.volumes.git import initialize
from octomate.tentacles.github.ink import GithubInk


class ProjectManager(Manager, Locks[UUID7]):
    """Manage persisted projects without retaining a process-local catalog."""

    def __init__(
        self,
        *,
        volumes: VolumeManager,
        # GitIdentity is frozen, so sharing this default is safe.
        identity: GitIdentity = GitIdentity(),  # noqa: B008
        github: GithubInk | None = None,
    ) -> None:
        self.volumes: VolumeManager = volumes
        self.github: GithubInk | None = github
        self.identity: GitIdentity = identity

    async def create(
        self,
        owner_id: UUID7,
        *,
        name: str,
        description: str | None = None,
        remote_url: str | None = None,
        mcp_id: UUID7 | None = None,
    ) -> Project:
        """Create a blank or GitHub repository, publishing its row only once usable.

        The canonical volume lives under immutable owner and project IDs. Failed
        initialization or persistence removes only this attempt's new directory.
        """
        if remote_url is None and mcp_id is not None:
            raise ValueError("A GitHub connection requires a remote repository URL")
        github = self.github
        if remote_url is not None and github is None:
            raise ValueError("GitHub project creation is not configured")
        name = name.strip()
        if not name:
            raise ValueError("Project name must not be empty")
        async with self.lock(owner_id):
            async with async_session() as session:
                if await session.get(User, owner_id) is None:
                    raise FileNotFoundError("Project owner not found")
                if (
                    await session.one_or_none(
                        Project,
                        expressions=[
                            Project["owner_id"] == owner_id,
                            Project["name"] == name,
                        ],
                    )
                    is not None
                ):
                    raise ValueError("A project with this name already exists")
            project_id = uuid7()
            path = (
                self.volumes.host_storage.volumes_dir
                / str(owner_id)
                / "projects"
                / str(project_id)
            )
            volume = GitVolume(
                owner_id=owner_id, storage=self.volumes.host_storage.get(path)
            )
            project: Project
            if remote_url is not None and github is not None:
                connection = await github.select_connection(owner_id, mcp_id)
                project = GithubProject(
                    id=project_id,
                    owner_id=owner_id,
                    volume_id=volume.id,
                    volume=Relation(volume),
                    root=path,
                    name=name,
                    description=description,
                    remote_url=remote_url,
                    mcp_id=connection.id,
                )
            else:
                project = Project(
                    id=project_id,
                    owner_id=owner_id,
                    volume_id=volume.id,
                    volume=Relation(volume),
                    root=path,
                    name=name,
                    description=description,
                )
            await AsyncPath(path).mkdir(parents=True)
            try:
                if isinstance(project, GithubProject) and github is not None:
                    await github.clone(project, path)
                else:
                    await initialize(path, identity=self.identity)
                async with async_session() as session:
                    session.add(project)
                    await session.commit()
            except BaseException:
                shutil.rmtree(path)
                raise
            return project

    async def update(
        self, owner_id: UUID7, project_id: UUID7, update: BaseModel
    ) -> Project:
        """Apply Project.Update metadata without moving storage or deleting work.

        Setting enabled to false archives the project; true restores it. Passing
        description=None clears it, while omitting it preserves the description.
        """
        async with self.lock(owner_id), async_session() as session:
            project = await session.one_or_none(
                Project,
                expressions=[
                    Project["owner_id"] == owner_id,
                    Project["id"] == project_id,
                ],
            )
            if project is None:
                raise FileNotFoundError("Project not found")
            project.absorb(update)
            await session.commit()
            return project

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

    async def list(
        self,
        owner_id: UUID7,
        *,
        cursor: str | None = None,
        limit: int = 20,
        enabled: bool | None = None,
        query: str = "",
    ) -> Page[Project]:
        """An owner-scoped page in stable ID order, optionally filtered by enabled state."""
        if not 1 <= limit <= 100:
            raise ValueError("Project page size must be between 1 and 100")
        scope = [Project["owner_id"] == owner_id]
        if enabled is not None:
            scope.append(Project["enabled"].is_(enabled))
        if query := query.strip():
            scope.append(
                Project["name"].icontains(query)
                | Project["description"].icontains(query)
            )
        bookmark = None if cursor is None else Cursor[Project](cursor).bookmark
        after = (
            []
            if bookmark is None or bookmark.expression is None
            else [bookmark.expression]
        )
        ordering = (Project["id"].asc(),)
        async with async_session() as session:
            rows = await session.list(
                Project,
                expressions=[*scope, *after],
                order_bys=ordering,
                limit=limit + 1,
            )
            total = await session.count(Project, expressions=scope)
        items = tuple(rows[:limit])
        return Page(
            items=items,
            total=total,
            next_cursor=str(
                Cursor[Project].from_expressions(
                    bookmark=Project["id"] > items[-1].id if items else None,
                    order_bys=ordering,
                    limit=limit,
                )
            ),
            has_more=len(rows) > limit,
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
