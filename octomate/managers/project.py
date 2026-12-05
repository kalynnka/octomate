"""Owned project creation, lookup and native working-directory resolution."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

from anyio import Path as AsyncPath
from arcanus import Cursor, Page, Relation
from pydantic import UUID7, BaseModel
from uuid_utils.compat import uuid7

from octomate.database import async_session
from octomate.managers.base import Locks, Manager
from octomate.managers.volumes import VolumeManager
from octomate.schemas.project import Project
from octomate.schemas.thread import Thread
from octomate.schemas.user import User
from octomate.schemas.volumes import Volume


class ProjectManager(Manager, Locks[UUID7]):
    """Manage persisted projects without retaining a process-local catalog."""

    def __init__(
        self,
        *,
        volumes: VolumeManager,
    ) -> None:
        self.volumes: VolumeManager = volumes

    async def create(
        self,
        owner_id: UUID7,
        *,
        name: str,
        description: str | None = None,
    ) -> Project:
        """Allocate an empty persistent volume and give it an owner-scoped name.

        Failure removes only this attempt's new directory. Git and other contents
        are managed by the user or agent after creation.
        """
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
            volume = Volume(
                owner_id=owner_id, storage=self.volumes.host_storage.get(path)
            )
            project = Project(
                id=project_id,
                owner_id=owner_id,
                volume_id=volume.id,
                volume=Relation(volume),
                name=name,
                description=description,
            )
            await AsyncPath(path).mkdir(parents=True)
            try:
                async with async_session() as session:
                    session.add(project)
                    await session.commit()
            except BaseException:
                shutil.rmtree(path)
                raise
            return project

    async def promote(
        self,
        owner_id: UUID7,
        volume_id: UUID7,
        *,
        name: str,
        description: str | None = None,
    ) -> Project:
        """Name and retain an active temporary volume without moving its files.

        Keep its source thread association so later turns reuse the same directory.
        Project attribution remains the caller's choice through ThreadManager.bind.
        """
        async with self.lock(owner_id), async_session() as session:
            volume = await session.one_or_none(
                Volume,
                expressions=[
                    Volume["id"] == volume_id,
                    Volume["owner_id"] == owner_id,
                ],
            )
            if volume is None:
                raise FileNotFoundError("Volume not found")
            if not volume.ephemeral or volume.usage != "tree":
                raise ValueError("Promotion requires a temporary working volume")
            await self.volumes.resolve(volume)
            storage = volume.storage
            async with storage.lock:
                if not storage.uses:
                    raise ValueError("Promotion requires an active workspace")
                project = Project(
                    owner_id=owner_id,
                    volume_id=volume.id,
                    volume=Relation(volume),
                    name=name,
                    description=description,
                )
                volume.ephemeral = False
                session.add(project)
                await session.commit()
                storage.retained = True
            return project

    async def update(
        self,
        owner_id: UUID7,
        project_id: UUID7,
        update: BaseModel,
        *,
        enabled: bool | None = None,
    ) -> Project:
        """Apply Project.Update metadata without moving storage or deleting work.

        Setting enabled to false archives the project; true restores it. Passing
        description=None clears it, while omitting it preserves the description.
        The enabled filter restricts which projects the caller may update.
        """
        async with self.lock(owner_id), async_session() as session:
            expressions = [
                Project["owner_id"] == owner_id,
                Project["id"] == project_id,
            ]
            if enabled is not None:
                expressions.append(Project["enabled"].is_(enabled))
            project = await session.one_or_none(
                Project,
                expressions=expressions,
            )
            if project is None:
                raise FileNotFoundError("Project not found")
            # TODO: Restore absorb() once Arcanus preserves omitted fields across
            # update-model types.
            for name in update.model_fields_set:
                setattr(project, name, getattr(update, name))
            await session.commit()
            await self.volumes.resolve(await project.volume)
            return project

    async def delete(self, owner_id: UUID7, project_id: UUID7) -> None:
        """Permanently remove an archived project, its volume row, and managed files.

        Active projects and in-use volumes are refused. Directories outside the
        managed volumes root are left untouched on disk.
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
            if project.enabled:
                raise ValueError("Archive the project before deleting it")
            volume = await self.volumes.resolve(await project.volume)
            storage = volume.storage
            async with storage.lock:
                if storage.uses:
                    raise ValueError("Cannot delete a project while it is in use")
                await session.delete(project)
                await session.flush()
                await session.delete(volume)
                await session.commit()
                managed_root = await AsyncPath(
                    self.volumes.host_storage.volumes_dir
                ).resolve()
                resolved_path = await AsyncPath(storage.path).resolve()
                if (
                    resolved_path.is_relative_to(managed_root)
                    and resolved_path != managed_root
                ):
                    await storage.release()
                self.volumes.host_storage.directories.pop(storage.path, None)

    async def get(
        self,
        owner_id: UUID7,
        *,
        project_id: UUID7 | None = None,
        name: str | None = None,
        thread: Thread | None = None,
        enabled: bool | None = None,
    ) -> Project | None:
        """The owner's project matching all supplied filters; at least one is required.

        ID and name lookups include disabled projects unless filtered. A thread
        lookup uses its stored project ID, refuses missing or foreign bindings,
        and returns None for unbound threads or disabled projects.
        """
        if project_id is None and name is None and thread is None:
            raise ValueError("Project lookup requires an ID, name, or thread")
        if thread is not None and thread.project_id is None:
            return None
        expressions = [Project["owner_id"] == owner_id]
        if enabled is not None:
            expressions.append(Project["enabled"].is_(enabled))
        if project_id is not None:
            expressions.append(Project["id"] == project_id)
        if name is not None:
            expressions.append(Project["name"] == name)
        if thread is not None:
            expressions.append(Project["id"] == thread.project_id)
        async with async_session() as session:
            project = await session.one_or_none(Project, expressions=expressions)
        if project is None:
            if thread is not None:
                raise FileNotFoundError("Project not found")
            return None
        if thread is not None and not project.enabled:
            return None
        await self.volumes.resolve(await project.volume)
        return project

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
            # Arcanus's expression wrapper does not yet accept autoescape.
            scope.append(
                Project["name"]().icontains(query, autoescape=True)
                | Project["description"]().icontains(query, autoescape=True)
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
        async with asyncio.TaskGroup() as tasks:
            for project in items:
                tasks.create_task(self.volumes.resolve(await project.volume))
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
            for root in [(await self.volumes.resolve(await project.volume)).path]
        ]
        roots.sort(key=lambda pair: len(pair[0].parts), reverse=True)
        for root, project in roots:
            if resolved.is_relative_to(root):
                return project
        return None
