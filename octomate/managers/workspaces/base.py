"""Compose project storage and owner home, environments and attachment volumes for a run."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
from anyio.abc import ByteStream
from pydantic import UUID7

from octomate.config.habitat import HabitatMode
from octomate.habitat.base import Habitat, HabitatError
from octomate.managers.base import Manager
from octomate.managers.habitat import HabitatManager
from octomate.managers.project import ProjectManager
from octomate.managers.storages import HostStorageManager
from octomate.managers.volumes import VolumeManager
from octomate.schemas.project import Project
from octomate.schemas.thread import Thread
from octomate.schemas.volumes import UnregisteredProjectError, Volume
from octomate.schemas.workspaces import Workspace, WorkspaceVolumes
from octomate.telemetry import habitat_logfire
from octomate.types.volumes import HabitatUsage

if TYPE_CHECKING:
    from octomate.managers.thread import ThreadManager


class WorkspaceManager(Manager):
    """Compose direct project volumes or retained worktrees; projectless chats are temporary."""

    def __init__(
        self,
        *,
        projects: ProjectManager,
        volumes: VolumeManager,
        threads: ThreadManager | None = None,
        habitats: HabitatManager | None = None,
    ) -> None:
        self.projects: ProjectManager = projects
        self.volumes: VolumeManager = volumes
        self.threads: ThreadManager | None = threads
        self.habitats: HabitatManager | None = habitats

    @property
    def host_storage(self) -> HostStorageManager:
        return self.volumes.host_storage

    @property
    def volumes_dir(self) -> Path:
        return self.host_storage.volumes_dir

    def root(self, owner_id: UUID7) -> Path:
        return self.host_storage.owner_root(owner_id)

    async def target(
        self,
        owner_id: UUID7,
        *,
        thread_id: UUID7 | None = None,
        project_id: UUID7 | None = None,
    ) -> Thread | Project:
        """Authorize the root of a connection or an attached session independently."""
        if project_id is not None:
            project = await self.projects.get(
                owner_id, project_id=project_id, enabled=True
            )
            if project is None:
                raise FileNotFoundError("Project not found")
            return project
        if thread_id is None:
            raise ValueError("A workspace requires a thread or project")
        return await self.owned_thread(owner_id, thread_id)

    async def owned_thread(self, owner_id: UUID7, thread_id: UUID7) -> Thread:
        if self.threads is None:
            raise HabitatError("Thread access is unavailable")
        thread = await self.threads.get(
            thread_id, with_messages=False, user_id=owner_id
        )
        if thread is None:
            raise FileNotFoundError("Thread not found")
        if thread.owner_id != owner_id:
            raise PermissionError("Only the thread owner may connect to its workspace")
        return thread

    @asynccontextmanager
    async def acquire(
        self,
        name: str,
        *,
        invocation_id: UUID7,
        thread: Thread,
        conversation_id: UUID7,
        owner_id: UUID7 | None,
        mode: HabitatMode,
        agent_id: str | None = None,
    ) -> AsyncGenerator[Workspace]:
        """Hold the workspace and dedicated habitat instance for one invocation."""
        if self.habitats is None:
            raise HabitatError("Habitat manager is unavailable")
        pool = self.habitats.pool(name)
        if mode not in pool.config.modes:
            raise HabitatError(f"Habitat {pool.name!r} does not enable mode {mode!r}")
        async with AsyncExitStack() as resources:
            resources.enter_context(
                habitat_logfire.span(
                    "habitat.invoke",
                    invocation_id=invocation_id,
                    thread_id=thread.id,
                    conversation_id=conversation_id,
                    user_id=owner_id,
                    provider=pool.type,
                    mode=mode,
                )
            )
            selected = (
                await self.projects_for(thread, owner_id)
                if owner_id is not None
                else []
            )
            project = selected[0] if selected else None
            if thread.project_id is not None and owner_id is None:
                raise UnregisteredProjectError(
                    "A project workspace requires a registered user"
                )
            if owner_id is None and pool.managed:
                raise HabitatError("Running in a sandbox requires a registered user")
            storage = await resources.enter_async_context(
                self.open(
                    thread.id,
                    project,
                    owner_id,
                    habitat=pool.type,
                    additional_projects=selected[1:],
                    worktree=thread.worktree,
                )
            )
            habitat = await resources.enter_async_context(
                pool.acquire(
                    *storage.volumes,
                    invocation_id=invocation_id,
                    owner_id=owner_id,
                    mode=mode,
                    conversation_id=conversation_id,
                    thread_id=thread.id,
                    agent_id=agent_id,
                )
            )
            workspace = Workspace(storage, habitat)
            async with asyncio.TaskGroup() as tasks:
                for volume in (
                    [storage.volume, *storage.additional_volumes]
                    if storage.worktree
                    else []
                ):
                    tasks.create_task(self.worktree(habitat, volume, thread.id))
                if workspace.tmp_dir is not None:
                    tasks.create_task(habitat.mkdir(workspace.tmp_dir, exist_ok=True))
            yield workspace

    @asynccontextmanager
    async def connect(
        self, name: str, target: Thread | Project, owner_id: UUID7
    ) -> AsyncGenerator[Workspace]:
        """Hold the owner's workspace and habitat for the lifetime of a connection."""
        if self.habitats is None:
            raise HabitatError("Habitat manager is unavailable")
        pool = self.habitats.pool(name)
        if target.owner_id != owner_id:
            raise PermissionError("Only the owner may connect to this workspace")
        if isinstance(target, Project):
            thread_id = None
            selected = [target]
            worktree = False
        else:
            if target.kind == "native_thread":
                raise HabitatError(
                    "External native session files are not available on core"
                )
            thread_id = target.id
            selected = await self.projects_for(target, owner_id)
            if target.project_id is not None and not selected:
                raise FileNotFoundError("Project not found")
            worktree = target.worktree
        async with (
            self.open(
                thread_id,
                selected[0] if selected else None,
                owner_id,
                habitat=pool.type,
                additional_projects=selected[1:],
                worktree=worktree,
            ) as storage,
            pool.acquire(
                *storage.volumes,
                owner_id=owner_id,
                thread_id=thread_id,
            ) as habitat,
        ):
            workspace = Workspace(storage, habitat)
            async with asyncio.TaskGroup() as tasks:
                for volume in (
                    [storage.volume, *storage.additional_volumes]
                    if storage.worktree
                    else []
                ):
                    tasks.create_task(self.worktree(habitat, volume, target.id))
                if workspace.tmp_dir is not None:
                    tasks.create_task(habitat.mkdir(workspace.tmp_dir, exist_ok=True))
            yield workspace

    @asynccontextmanager
    async def connect_stdio(
        self, name: str, thread: Thread, owner_id: UUID7, executable: str, *args: str
    ) -> AsyncGenerator[ByteStream]:
        """Run a core-selected transport helper in the owner's primary workspace."""
        if self.habitats is None:
            raise HabitatError("Habitat manager is unavailable")
        pool = self.habitats.pool(name)
        if not pool.managed:
            raise HabitatError("Workspace stdio requires a managed habitat")
        async with self.connect(pool.name, thread, owner_id) as workspace:
            habitat = workspace.habitat
            # TODO: Support detached habitats via REH RPC when core cannot open provider stdio.
            async with habitat.bootstrap(
                executable,
                *args,
                workdir=str(workspace.cwd),
                env=habitat.environment,
            ) as stream:
                yield stream

    @asynccontextmanager
    async def connect_ssh(
        self, name: str, thread: Thread, owner_id: UUID7, public_key: str
    ) -> AsyncGenerator[ByteStream]:
        """Authorize one public key for the lifetime of this SSH connection."""
        helper = anyio.Path(__file__).parents[2] / "habitat" / "ssh.py"
        async with self.connect_stdio(
            name,
            thread,
            owner_id,
            "python",
            "-I",
            "-c",
            await helper.read_text(),
            public_key,
        ) as stream:
            yield stream

    @asynccontextmanager
    async def mount(
        self, thread_id: UUID7, *, owner_id: UUID7, volume_id: UUID7
    ) -> AsyncGenerator[Workspace]:
        """Authorize one source volume as a single-volume workspace."""
        thread = await self.owned_thread(owner_id, thread_id)
        if thread.kind == "native_thread":
            raise HabitatError(
                "External native session files are not available on core"
            )
        primary = thread.project.value
        if thread.project_id is not None and (
            primary is None or primary.owner_id != owner_id or not primary.enabled
        ):
            raise FileNotFoundError("Project not found")
        volume = await self.volumes.get(owner_id, volume_id)
        if volume is None:
            raise FileNotFoundError("Volume not found")
        if volume.usage not in ("tmp", "attachments"):
            chat = (
                thread.project_id is None
                and volume.usage == "tree"
                and volume.thread_id == thread_id
            )
            if not chat and not any(
                project.volume_id == volume_id
                and project.owner_id == owner_id
                and project.enabled
                for project in thread.selected_projects
            ):
                raise PermissionError("Volume is not selected by this workspace")
        if self.habitats is None:
            raise HabitatError("No habitat can mount the source volume")
        async with self.habitats.acquire(volume) as habitat:
            yield Workspace(
                WorkspaceVolumes(
                    thread_id=thread_id,
                    volume=volume,
                    worktree=thread.worktree,
                ),
                habitat,
            )

    async def resolve(
        self,
        thread_id: UUID7 | None,
        project: Project | None,
        owner_id: UUID7 | None,
        *,
        habitat: HabitatUsage = "native",
        additional_projects: list[Project] | None = None,
        worktree: bool = False,
    ) -> WorkspaceVolumes:
        """Resolve storage without cloning, checking out, or changing project files."""
        additional_projects = additional_projects or []
        if additional_projects and project is None:
            raise ValueError("Additional projects require a primary project")
        if worktree and project is None:
            raise ValueError("Worktree mode requires an available project")
        if owner_id is None:
            if project is not None:
                raise UnregisteredProjectError("Projects require a registered user")
            if thread_id is None:
                raise ValueError("Temporary workspaces require a thread")
            return WorkspaceVolumes(
                thread_id=thread_id,
                volume=Volume(
                    storage=self.host_storage.temporary(thread_id),
                    ephemeral=True,
                ),
            )
        if project is None and thread_id is None:
            raise ValueError("A workspace requires a thread or project")
        selected = [project, *additional_projects] if project is not None else []
        if any(item.owner_id != owner_id for item in selected):
            raise FileNotFoundError("Project not found")
        if len({item.id for item in selected}) != len(selected):
            raise ValueError("Project selection contains duplicates")
        async with asyncio.TaskGroup() as tasks:
            environments = tasks.create_task(
                self.volumes.slot(owner_id, "environments")
            )
            attachments = tasks.create_task(self.volumes.slot(owner_id, "attachments"))
            tmp = (
                tasks.create_task(self.volumes.slot(owner_id, "tmp"))
                if thread_id is not None
                else None
            )
            home = tasks.create_task(self.volumes.slot(owner_id, habitat))
            project_tasks = [
                tasks.create_task(self.volumes.resolve(await item.volume))
                for item in selected
            ]
            chat = (
                tasks.create_task(self.volumes.tree(owner_id, thread_id))
                if project is None and thread_id is not None
                else None
            )
        project_volumes = [item.result() for item in project_tasks]
        work = chat.result() if chat is not None else project_volumes[0]
        return WorkspaceVolumes(
            thread_id=thread_id,
            project=project,
            additional_projects=additional_projects,
            volume=work,
            additional_volumes=project_volumes[1:],
            worktree=worktree,
            environments=environments.result(),
            attachments=attachments.result(),
            tmp=tmp.result() if tmp is not None else None,
            home=home.result(),
        )

    @asynccontextmanager
    async def open(
        self,
        thread_id: UUID7 | None,
        project: Project | None,
        owner_id: UUID7 | None,
        *,
        habitat: HabitatUsage = "native",
        additional_projects: list[Project] | None = None,
        worktree: bool = False,
    ) -> AsyncGenerator[WorkspaceVolumes]:
        workspace = await self.resolve(
            thread_id,
            project,
            owner_id,
            habitat=habitat,
            additional_projects=additional_projects,
            worktree=worktree,
        )
        async with workspace():
            yield workspace

    async def prepare(self, project: Project) -> Path:
        """Prepare only the project's persistent storage for a handoff."""
        volume = await self.volumes.resolve(await project.volume)
        if volume.owner_id != project.owner_id:
            raise PermissionError("Project and volume owners do not match")
        async with volume() as path:
            return path

    async def worktree(
        self,
        habitat: Habitat,
        volume: Volume,
        thread_id: UUID7,
        *,
        ref: str = "HEAD",
    ) -> None:
        """Create or reuse a detached Git worktree in a mounted persistent volume.

        The checkout lives under `.worktrees/<thread_id>` in the project volume.
        Git 2.48+ is required for links that survive habitat mount roots changing.
        A reused checkout keeps its current branch and files;
        `ref` chooses the starting commit only when creating it.
        """
        if volume.owner_id is None or volume.ephemeral:
            raise ValueError("Worktrees require a persistent owned project volume")
        if volume.id not in habitat.mounts["working"]:
            raise ValueError("Mount the project volume before preparing its worktree")
        source_path = habitat.path(volume)
        home = habitat.mounts["home"]
        if home is None:
            raise ValueError("Worktree preparation requires the owner's mounted home")
        script = Path(__file__).with_name("worktree.sh").read_text()
        async with self.volumes.lock(volume.id):
            result = await habitat.run(
                [
                    "/bin/sh",
                    "-c",
                    script,
                    "worktree",
                    str(source_path),
                    str(thread_id),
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
