"""Compose project storage and owner home/cache volumes for a run."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from pydantic import UUID7

from octomate.habitat.base import Habitat, HabitatError
from octomate.managers.base import Manager
from octomate.managers.project import ProjectManager
from octomate.managers.storages import HostStorageManager
from octomate.managers.volumes import VolumeManager
from octomate.schemas.project import Project
from octomate.schemas.thread import Thread
from octomate.schemas.volumes import UnregisteredProjectError, Volume
from octomate.schemas.workspaces import Workspace


class WorkspaceManager(Manager):
    """Mount persistent project volumes directly; only projectless chats are temporary."""

    def __init__(self, *, projects: ProjectManager, volumes: VolumeManager) -> None:
        self.projects: ProjectManager = projects
        self.volumes: VolumeManager = volumes

    @property
    def host_storage(self) -> HostStorageManager:
        return self.volumes.host_storage

    @property
    def volumes_dir(self) -> Path:
        return self.host_storage.volumes_dir

    def root(self, owner_id: UUID7) -> Path:
        return self.volumes_dir / str(owner_id)

    async def resolve(
        self,
        thread_id: UUID7,
        project: Project | None,
        owner_id: UUID7 | None,
        *,
        additional_projects: list[Project] | None = None,
    ) -> Workspace:
        """Resolve storage without cloning, checking out, or changing project files."""
        additional_projects = additional_projects or []
        if additional_projects and project is None:
            raise ValueError("Additional projects require a primary project")
        if owner_id is None:
            if project is not None:
                raise UnregisteredProjectError("Projects require a registered user")
            return Workspace(
                thread_id=thread_id,
                volume=Volume(
                    storage=self.host_storage.temporary(thread_id),
                    ephemeral=True,
                ),
            )
        selected = [project, *additional_projects] if project is not None else []
        if any(item.owner_id != owner_id for item in selected):
            raise FileNotFoundError("Project not found")
        if len({item.id for item in selected}) != len(selected):
            raise ValueError("Project selection contains duplicates")
        async with asyncio.TaskGroup() as tasks:
            cache = tasks.create_task(self.volumes.slot(owner_id, "cache"))
            home = tasks.create_task(self.volumes.slot(owner_id, "home"))
            project_tasks = [
                tasks.create_task(self.volumes.resolve(await item.volume))
                for item in selected
            ]
            chat = (
                tasks.create_task(self.volumes.tree(owner_id, thread_id))
                if project is None
                else None
            )
        project_volumes = [item.result() for item in project_tasks]
        work = chat.result() if chat is not None else project_volumes[0]
        return Workspace(
            thread_id=thread_id,
            project=project,
            additional_projects=additional_projects,
            volume=work,
            additional_volumes=project_volumes[1:],
            cache=cache.result(),
            home=home.result(),
        )

    @asynccontextmanager
    async def open(
        self,
        thread_id: UUID7,
        project: Project | None,
        owner_id: UUID7 | None,
        *,
        additional_projects: list[Project] | None = None,
    ) -> AsyncGenerator[Workspace]:
        workspace = await self.resolve(
            thread_id, project, owner_id, additional_projects=additional_projects
        )
        async with workspace():
            yield workspace

    async def prepare(self, workspace: Workspace) -> Path:
        """Prepare persistent project storage before a handoff binds its thread."""
        if workspace.project is None:
            raise ValueError("A project handoff requires a project")
        async with workspace():
            return workspace.path

    async def worktree(
        self,
        habitat: Habitat,
        source: Volume,
        destination: Volume,
        *,
        ref: str = "HEAD",
    ) -> None:
        """Create or reuse a detached Git worktree in a mounted persistent volume.

        Both volumes must belong to the same registered owner and stay mounted
        during use. Git 2.48+ is required for links that survive habitat mount
        roots changing. A reused checkout keeps its current branch and files;
        `ref` chooses the starting commit only when creating it.
        """
        if source.owner_id is None or destination.owner_id != source.owner_id:
            raise ValueError("Worktree volumes require the same registered owner")
        if source.ephemeral or destination.ephemeral:
            raise ValueError(
                "Worktrees require persistent source and destination volumes"
            )
        mounted = habitat.mounts["working"]
        if source.id not in mounted or destination.id not in mounted:
            raise ValueError(
                "Mount both worktree volumes before preparing the checkout"
            )
        source_path = habitat.path(source)
        destination_path = habitat.path(destination)
        if source_path == destination_path:
            raise ValueError("A worktree requires a separate destination volume")
        home = habitat.mounts["home"]
        if home is None:
            raise ValueError("Worktree preparation requires the owner's mounted home")
        script = Path(__file__).with_name("worktree.sh").read_text()
        async with self.volumes.lock(destination.id):
            result = await habitat.run(
                [
                    "/bin/sh",
                    "-c",
                    script,
                    "worktree",
                    str(source_path),
                    str(destination_path),
                    ref,
                ],
                workdir=str(source_path),
                env={"HOME": str(home)},
            )
        if result.exit_code:
            raise HabitatError(
                f"Could not prepare Git worktree: {result.stderr.strip()}"
            )

    async def projects_for(self, thread: Thread, owner_id: UUID7) -> list[Project]:
        """Read the enabled selection in primary-first order, checking every owner."""
        project = await self.projects.get(owner_id, thread=thread)
        if project is None:
            return []
        projects = [project]
        async with asyncio.TaskGroup() as tasks:
            selections = [
                tasks.create_task(self.projects.get(owner_id, project_id=additional.id))
                for additional in await thread.additional_projects
            ]
        for selection in selections:
            selected = selection.result()
            if selected is None:
                raise FileNotFoundError("Project not found")
            if selected.enabled:
                projects.append(selected)
        return projects
