"""Workspace acquisition and each registered user's persistent habitat."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncGenerator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from copy import copy
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, ClassVar, Literal

import anyio
from anyio.abc import ByteStream
from octomate_protocol.config import HabitatType
from pydantic import UUID7
from pydantic_ai.workspaces import WorkspaceUnavailableError
from uuid_utils.compat import uuid7

from octomate.config.agents.common import AgentHabitatConfig
from octomate.config.habitat import (
    HabitatConfig,
    HabitatMode,
    NativeHabitatConfig,
)
from octomate.events import HabitatEvent, HabitatFailedEvent, HabitatProgressEvent
from octomate.habitat import HabitatError as HabitatError
from octomate.habitat import (
    ManagedHabitat,
    NativeHabitat,
    PublishedHabitat,
)
from octomate.habitat.base import Habitat
from octomate.habitat.sbx import SbxHabitat
from octomate.habitat.srt import SrtHabitat
from octomate.managers.volumes import VolumeManager
from octomate.nerve import (
    HabitatTopic,
    Impulse,
    Nerve,
    UserTopic,
)
from octomate.schemas.habitat import HabitatScope, InvocationScope
from octomate.schemas.project import Project
from octomate.schemas.thread import Thread
from octomate.schemas.user import HabitatPreferences
from octomate.schemas.volumes import UnregisteredProjectError, Volume
from octomate.schemas.workspaces import Workspace
from octomate.telemetry import habitat_logfire

if TYPE_CHECKING:
    from octomate.managers.user import UserManager
    from octomate.managers.workspaces import WorkspaceManager
    from octomate.tentacles.agent import AgentTentacle
    from octomate.tentacles.base import Tentacle


@dataclass
class Residence:
    user_id: UUID7
    habitat: Habitat
    status: HabitatEvent
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    invocations: set[UUID7] = field(default_factory=set)
    connections: set[UUID7] = field(
        default_factory=set
    )  # Open workspace RPC and stdio connections.
    # How many of the invocations inside belong to each conversation.
    conversations: Counter[UUID7] = field(default_factory=Counter)
    needs_cleanup: bool = False  # Preparation began and shutdown has not completed.
    idle: asyncio.TimerHandle | None = None
    stopping: asyncio.Task[None] | None = None


@dataclass
class HabitatManager:
    managed_types: ClassVar[dict[HabitatType, type[ManagedHabitat]]] = {
        SrtHabitat.type: SrtHabitat,
        SbxHabitat.type: SbxHabitat,
    }

    config: HabitatConfig
    nerve: Nerve
    workspaces: WorkspaceManager
    volumes: VolumeManager
    name: str = "default"  # Separates named habitats for the same user.
    residences: dict[UUID7, Residence] = field(default_factory=dict, init=False)
    closed: bool = field(default=False, init=False)

    @classmethod
    def resolve(
        cls,
        managers: dict[str, HabitatManager],
        agent: AgentTentacle[Any, Any],
        selection: AgentHabitatConfig | HabitatPreferences,
    ) -> tuple[HabitatManager, HabitatMode]:
        manager = managers.get(selection.name)
        if manager is None:
            raise ValueError(
                f"Agent {agent.id!r} selects unknown habitat {selection.name!r}"
            )
        requested = selection.mode
        modes = manager.config.modes
        requirement = None
        for mode in modes:
            if mode not in agent.habitable or (
                requested is not None and requested != mode
            ):
                continue
            if mode != "hosted":
                return manager, mode
            implementation = cls.managed_types[manager.config.type]
            if agent.requires_os_sandbox and not implementation.os_sandbox:
                requirement = "nested OS sandbox support"
            elif agent.requires_publishing and not issubclass(
                implementation, PublishedHabitat
            ):
                requirement = "TCP port publishing"
            else:
                return manager, mode
        if requirement:
            raise ValueError(
                f"Hosted {agent.id} requires {requirement} in {manager.name!r}"
            )
        if requested in modes:
            raise ValueError(f"Agent {agent.id!r} does not support {requested} mode.")
        raise ValueError(
            f"Agent {agent.id!r} supports {agent.habitable}, "
            f"habitat {manager.name!r} enables {modes}, requested {requested!r}"
        )

    @classmethod
    def for_volume(
        cls, managers: dict[str, HabitatManager], volume: Volume
    ) -> HabitatManager:
        """Prefer a ready mount, then the first configured provider that can map the volume."""
        if volume.owner_id is None or volume.usage not in (
            None,
            "tree",
            "attachments",
            "tmp",
        ):
            raise PermissionError("File delivery requires an owned workspace volume")
        available = [manager for manager in managers.values() if not manager.closed]
        for manager in available:
            residence = manager.residences.get(volume.owner_id)
            if residence is None or residence.status.phase != "ready":
                continue
            mounts = residence.habitat.mounts
            if volume.id in mounts["working"] or (
                volume.usage in ("attachments", "tmp")
                and mounts.get(volume.usage) is not None
            ):
                return manager

        for manager in available:
            residence = manager.residences.get(volume.owner_id)
            try:
                if residence is None:
                    manager.path(volume)
                else:
                    residence.habitat.path(volume)
            except HabitatError:
                continue
            return manager
        raise HabitatError("No habitat can mount the source volume")

    @classmethod
    async def for_workspace(
        cls,
        managers: dict[str, HabitatManager],
        target: Thread | Project,
        users: UserManager,
        agents: Mapping[str, Tentacle],
        *,
        entry_agent: str | None = None,
    ) -> HabitatManager:
        """Use the active thread agent or the project owner's preferred entry agent."""
        # AgentTentacle imports the habitat and workspace managers.
        from octomate.tentacles.agent import AgentTentacle

        preferences = users.preference(await users.saved_preferences(target.owner_id))
        if isinstance(target, Thread):
            if target.kind == "native_thread":
                raise WorkspaceUnavailableError(
                    "Files from external sessions are not available in Trunkline."
                )
            agent_id = target.active_agent_tentacle_id
            if agent_id is None:
                raise WorkspaceUnavailableError("This thread has no workspace agent.")
            agent = agents.get(agent_id)
            if not isinstance(agent, AgentTentacle):
                raise HabitatError(
                    "The workspace agent for this thread is unavailable."
                )
        else:
            agent_id = (
                preferences.get("agent")
                or entry_agent
                or next(iter(users.defaults["agents"]), None)
            )
            agent = agents.get(agent_id) if agent_id else None
            if not isinstance(agent, AgentTentacle):
                raise HabitatError(
                    "The default agent is unavailable. Check your agent settings."
                )
        try:
            manager, _ = cls.resolve(
                managers, agent, preferences["agents"][agent.id]["habitat"]
            )
        except ValueError as error:
            raise HabitatError(
                "The selected habitat is unavailable. Check your agent settings."
            ) from error
        return manager

    @asynccontextmanager
    async def acquire(
        self,
        *,
        invocation_id: UUID7,
        thread: Thread,
        conversation_id: UUID7,
        owner_id: UUID7 | None,
        mode: HabitatMode,
    ) -> AsyncGenerator[Workspace]:
        """Hold the workspace and selected habitat for one invocation."""
        if mode not in self.config.modes:
            raise HabitatError(f"Habitat {self.name!r} does not enable mode {mode!r}")
        async with AsyncExitStack() as resources:
            resources.enter_context(
                habitat_logfire.span(
                    "habitat.invoke",
                    invocation_id=invocation_id,
                    thread_id=thread.id,
                    conversation_id=conversation_id,
                    user_id=owner_id,
                    provider=self.config.type,
                    mode=mode,
                )
            )
            selected = (
                await self.workspaces.projects_for(thread, owner_id)
                if owner_id is not None
                else []
            )
            project = selected[0] if selected else None
            if thread.project_id is not None and owner_id is None:
                raise UnregisteredProjectError(
                    "A project workspace requires a registered user"
                )
            habitat: Habitat
            if isinstance(self.config, NativeHabitatConfig) and owner_id is None:
                habitat = NativeHabitat(config=self.config, mode=mode)
                resources.push_async_callback(habitat.stop)
                await resources.enter_async_context(habitat.resources)
                scope = None
            elif owner_id is None:
                raise HabitatError("Running in a sandbox requires a registered user")
            else:
                scope = InvocationScope(
                    user_id=owner_id,
                    conversation_id=conversation_id,
                    thread_id=thread.id,
                )
                habitat = self.residence(scope).habitat
            storage = await resources.enter_async_context(
                self.workspaces.open(
                    thread.id,
                    project,
                    owner_id,
                    habitat=self.config.type,
                    additional_projects=selected[1:],
                    worktree=thread.worktree,
                )
            )
            if scope is None:
                await habitat.prepare(*storage.volumes)
            else:
                await resources.enter_async_context(
                    self.enter(scope, invocation_id, *storage.volumes)
                )
                # Copy after preparation so both modes borrow the same live runtime.
                habitat = copy(habitat)
                habitat.mode = mode
            async with asyncio.TaskGroup() as tasks:
                for volume in (
                    [storage.volume, *storage.additional_volumes]
                    if storage.worktree
                    else []
                ):
                    tasks.create_task(
                        self.workspaces.worktree(habitat, volume, thread.id)
                    )
            workspace = Workspace.from_volumes(storage, habitat)
            if storage.tmp is not None and storage.tmp.id in workspace.mounts:
                habitat.tmp_dir = workspace.mounts[storage.tmp.id].root
            yield workspace

    def residenced(self, user_id: UUID7, conversation_id: UUID7) -> bool:
        """Whether an invocation of the conversation is inside the user's sandbox now."""
        residence = self.residences.get(user_id)
        return residence is not None and conversation_id in residence.conversations

    @asynccontextmanager
    async def connect(
        self, target: Thread | Project, owner_id: UUID7
    ) -> AsyncGenerator[Workspace]:
        """Hold the owner's workspace and habitat for the lifetime of a connection."""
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
            selected = await self.workspaces.projects_for(target, owner_id)
            if target.project_id is not None and not selected:
                raise FileNotFoundError("Project not found")
            worktree = target.worktree
        async with (
            self.workspaces.open(
                thread_id,
                selected[0] if selected else None,
                owner_id,
                habitat=self.config.type,
                additional_projects=selected[1:],
                worktree=worktree,
            ) as storage,
            self.enter(
                HabitatScope(user_id=owner_id, thread_id=thread_id),
                uuid7(),
                *storage.volumes,
            ) as residence,
        ):
            habitat = residence.habitat
            async with asyncio.TaskGroup() as tasks:
                for volume in (
                    [storage.volume, *storage.additional_volumes]
                    if storage.worktree
                    else []
                ):
                    tasks.create_task(
                        self.workspaces.worktree(habitat, volume, target.id)
                    )
            yield Workspace.from_volumes(storage, habitat)

    @asynccontextmanager
    async def connect_volume(self, volume: Volume) -> AsyncGenerator[Habitat]:
        """Hold existing file storage and the profile required by a managed runtime."""
        if volume.owner_id is None:
            raise PermissionError("File delivery requires an owned volume")
        scope = HabitatScope(user_id=volume.owner_id)
        async with (
            volume.storage.acquire(ephemeral=volume.ephemeral, existing_only=True),
            AsyncExitStack() as stack,
        ):
            volumes = [volume]
            if not isinstance(self.config, NativeHabitatConfig):
                home = await self.volumes.slot(volume.owner_id, self.config.type)
                await stack.enter_async_context(home())
                volumes.append(home)
            async with self.enter(scope, uuid7(), *volumes) as residence:
                yield residence.habitat

    @asynccontextmanager
    async def connect_profile(
        self,
        scope: HabitatScope,
        mode: HabitatMode,
        *,
        agent_id: str | None = None,
    ) -> AsyncGenerator[Habitat | None]:
        """Open an existing owner profile for discovery without preparing a worktree."""
        profile = await self.volumes.find_profile(scope.user_id, self.config.type)
        if profile is None:
            yield None
            return
        async with profile(), self.enter(scope, uuid7(), profile) as residence:
            habitat = copy(residence.habitat)
            habitat.mode = mode
            if isinstance(habitat, NativeHabitat) and habitat.host_profiles:
                granted = (
                    habitat.host_profiles.get(agent_id)
                    if agent_id is not None
                    else None
                )
                habitat.host_profiles = (
                    {agent_id: granted}
                    if agent_id is not None and granted is not None
                    else {}
                )
            yield habitat

    @asynccontextmanager
    async def connect_stdio(
        self, thread: Thread, owner_id: UUID7, executable: str, *args: str
    ) -> AsyncGenerator[ByteStream]:
        """Run a core-selected transport helper in the owner's primary workspace."""
        if isinstance(self.config, NativeHabitatConfig):
            raise HabitatError("Workspace stdio requires a managed habitat")
        async with self.connect(thread, owner_id) as workspace:
            habitat = workspace.habitat
            # TODO: Support detached habitats via REH RPC when core cannot open provider stdio.
            async with habitat.bootstrap(
                executable,
                *args,
                workdir=str(habitat.path(workspace.volume) / workspace.directory),
                env=habitat.environment,
            ) as stream:
                yield stream

    @asynccontextmanager
    async def connect_ssh(
        self, thread: Thread, owner_id: UUID7, public_key: str
    ) -> AsyncGenerator[ByteStream]:
        """Authorize one public key for the lifetime of this SSH connection."""
        helper = anyio.Path(__file__).parents[1] / "habitat" / "ssh.py"
        async with self.connect_stdio(
            thread, owner_id, "python", "-I", "-c", await helper.read_text(), public_key
        ) as stream:
            yield stream

    def residence(self, scope: HabitatScope) -> Residence:
        """Internal lookup; callers must supply a core-authorized owner."""
        if scope.user_id not in self.residences:
            habitat = self.create_habitat(scope.user_id)
            self.residences[scope.user_id] = Residence(
                user_id=scope.user_id,
                habitat=habitat,
                status=HabitatProgressEvent(
                    user_id=scope.user_id,
                    habitat=habitat.id,
                    name=self.name,
                    sequence=0,
                    phase="unknown",
                ),
            )
        return self.residences[scope.user_id]

    def create_habitat(self, owner_id: UUID7 | None) -> Habitat:
        mode = self.config.modes[0]
        if isinstance(self.config, NativeHabitatConfig):
            return NativeHabitat(
                config=self.config,
                mode=mode,
                host_path=self.workspaces.root(owner_id)
                if owner_id is not None
                else Path.cwd(),
            )
        if owner_id is None:
            raise HabitatError("Running in a sandbox requires a registered user")
        return self.managed_types[self.config.type](
            config=self.config,
            mode=mode,
            user_id=owner_id,
            host_path=self.workspaces.root(owner_id),
            name=self.name,
        )

    def path(self, volume: Volume) -> Path | PurePosixPath:
        return self.create_habitat(volume.owner_id).path(volume)

    def status(self, scope: InvocationScope) -> HabitatEvent:
        return self.residence(scope).status

    def report(
        self,
        residence: Residence,
        phase: Literal[
            "unknown", "preparing", "starting", "ready", "stopping", "stopped", "failed"
        ],
        *,
        scope: HabitatScope | None = None,
        invocation_id: UUID7 | None = None,
        error: HabitatError | None = None,
    ) -> None:
        if error is not None:
            if phase != "failed":
                raise ValueError("Habitat errors require the failed phase")
            residence.status = HabitatFailedEvent(
                user_id=residence.user_id,
                habitat=residence.habitat.id,
                name=self.name,
                sequence=residence.status.sequence + 1,
                invocation_id=invocation_id,
                thread_id=scope.thread_id if scope else None,
                message=str(error),
            )
        else:
            if phase == "failed":
                raise ValueError("Failed habitat reports require an error")
            residence.status = HabitatProgressEvent(
                user_id=residence.user_id,
                habitat=residence.habitat.id,
                name=self.name,
                sequence=residence.status.sequence + 1,
                invocation_id=invocation_id,
                thread_id=scope.thread_id if scope else None,
                phase=phase,
            )
        self.nerve.deliver(HabitatTopic(residence.user_id), Impulse(residence.status))
        self.nerve.deliver(UserTopic(residence.user_id), Impulse(residence.status))
        habitat_logfire.log(
            "error" if error is not None else "info",
            "Habitat {habitat} {phase}",
            attributes={
                "habitat": residence.habitat.id,
                "phase": phase,
                "invocation_id": invocation_id,
                "thread_id": scope.thread_id if scope else None,
                "conversation_id": scope.conversation_id
                if isinstance(scope, InvocationScope)
                else None,
                "error": str(error) if error is not None else None,
            },
        )

    async def protect_home(self, residence: Residence, *volumes: Volume) -> None:
        """Apply retained paths under the residence lock before admitting a new use."""
        habitat = residence.habitat
        if not isinstance(habitat, ManagedHabitat) or habitat.protected_paths is None:
            return
        paths = frozenset(
            PurePosixPath(path)
            for volume in volumes
            if volume.usage == habitat.type
            for path in volume.protected_paths
        )
        if paths.issubset(habitat.protected_paths):
            return
        if residence.invocations or residence.connections:
            raise HabitatError(
                "Profile protections changed. Retry after active runs and workspace connections finish."
            )
        if residence.status.phase == "ready":
            with anyio.CancelScope(shield=True):
                await self.stop_runtime(residence)
        habitat.protected_paths |= paths

    @asynccontextmanager
    async def enter(
        self, scope: HabitatScope, use_id: UUID7, *volumes: Volume
    ) -> AsyncGenerator[Residence]:
        residence = self.residence(scope)
        uses = (
            residence.invocations
            if isinstance(scope, InvocationScope)
            else residence.connections
        )
        async with residence.lock:
            if self.closed:
                raise HabitatError("Habitat manager is shutting down")
            if use_id in uses:
                raise HabitatError("Use is already inside this habitat")
            if residence.idle is not None:
                residence.idle.cancel()
                residence.idle = None
            await self.protect_home(residence, *volumes)
            ready = residence.status.phase == "ready"
            if not ready:
                await self.prepare(
                    residence,
                    scope,
                    use_id if isinstance(scope, InvocationScope) else None,
                    *volumes,
                )
            uses.add(use_id)
            if isinstance(scope, InvocationScope):
                residence.conversations[scope.conversation_id] += 1
        try:
            if ready and volumes:
                await residence.habitat.prepare(*volumes)
            tmp = residence.habitat.mounts.get("tmp")
            if scope.thread_id is not None and tmp is not None:
                await residence.habitat.mkdir(tmp / str(scope.thread_id), exist_ok=True)
            yield residence
        finally:
            with anyio.CancelScope(shield=True):
                async with residence.lock:
                    uses.discard(use_id)
                    if isinstance(scope, InvocationScope):
                        residence.conversations[scope.conversation_id] -= 1
                    if (
                        isinstance(scope, InvocationScope)
                        and not residence.conversations[scope.conversation_id]
                    ):
                        del residence.conversations[scope.conversation_id]
                    if not (
                        residence.invocations or residence.connections or self.closed
                    ):
                        residence.idle = asyncio.get_running_loop().call_later(
                            residence.habitat.idle_timeout, self.idle_out, residence
                        )

    @habitat_logfire.instrument(
        "habitat.prepare", extract_args=["scope", "invocation_id"]
    )
    async def prepare(
        self,
        residence: Residence,
        scope: HabitatScope,
        invocation_id: UUID7 | None,
        *volumes: Volume,
    ) -> None:
        if residence.needs_cleanup:
            raise HabitatError(
                "Previous habitat cleanup is incomplete; stop it before retrying"
            )
        residence.needs_cleanup = True
        try:
            self.report(
                residence, "preparing", scope=scope, invocation_id=invocation_id
            )
            await residence.habitat.prepare(*volumes)
            self.report(residence, "ready", scope=scope, invocation_id=invocation_id)
        except BaseException as error:
            failure = (
                error
                if isinstance(error, HabitatError)
                else HabitatError(
                    "Habitat preparation was cancelled"
                    if isinstance(error, asyncio.CancelledError)
                    else "Habitat preparation failed"
                )
            )
            try:
                with anyio.CancelScope(shield=True):
                    await self.halt(residence)
            finally:
                self.report(
                    residence,
                    "failed",
                    scope=scope,
                    invocation_id=invocation_id,
                    error=failure,
                )
            raise

    def idle_out(self, residence: Residence) -> None:
        residence.idle = None
        residence.stopping = asyncio.create_task(self.stop(residence))
        residence.stopping.add_done_callback(self.halted)

    @staticmethod
    def halted(task: asyncio.Task[None]) -> None:
        if not task.cancelled():
            error = task.exception()
            if error is not None and not isinstance(error, HabitatError):
                task.get_loop().call_exception_handler(
                    {
                        "message": "Unexpected habitat shutdown failure",
                        "exception": error,
                    }
                )

    @habitat_logfire.instrument("habitat.stop", extract_args=False)
    async def halt(self, residence: Residence) -> None:
        await residence.habitat.resources.aclose()
        await residence.habitat.stop()
        residence.needs_cleanup = False

    async def stop(
        self,
        residence: Residence,
        *,
        reason: Literal["idle", "shutdown", "release"] = "idle",
    ) -> None:
        async with residence.lock:
            if (
                residence.invocations or residence.connections
            ) and reason != "shutdown":
                if reason == "release":
                    raise HabitatError(
                        "Wait for active runs to finish and close open workspace connections before retrying."
                    )
                return
            if residence.idle is not None:
                residence.idle.cancel()
                residence.idle = None
            if residence.needs_cleanup or reason == "release":
                await self.stop_runtime(residence, release=reason == "release")

    async def stop_runtime(
        self, residence: Residence, *, release: bool = False
    ) -> None:
        self.report(residence, "stopping")
        try:
            if residence.needs_cleanup:
                await self.halt(residence)
            if release and isinstance(residence.habitat, ManagedHabitat):
                await residence.habitat.remove()
        except HabitatError as error:
            self.report(residence, "failed", error=error)
            raise
        self.report(residence, "stopped")

    async def close(self) -> None:
        self.closed = True
        for residence in self.residences.values():
            if residence.idle is not None:
                residence.idle.cancel()
        results = await asyncio.gather(
            *(
                self.stop(residence, reason="shutdown")
                for residence in self.residences.values()
            ),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
