"""Named habitat pools and each registered user's persistent runtime."""

from __future__ import annotations

import asyncio
import builtins
from collections import Counter
from collections.abc import AsyncGenerator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from copy import copy
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal

import anyio
from anyio.abc import ByteStream
from octomate_protocol.config import HabitatType
from pydantic import UUID7
from uuid_utils.compat import uuid7

from octomate.config.agents.common import AgentHabitatConfig
from octomate.config.habitat import (
    HabitatConfig,
    HabitatMode,
    NativeHabitatConfig,
    SbxHabitatConfig,
    SrtHabitatConfig,
)
from octomate.events import HabitatEvent, HabitatFailedEvent, HabitatProgressEvent
from octomate.habitat import (
    Habitat,
    ManagedHabitat,
    NativeHabitat,
    PublishedHabitat,
)
from octomate.habitat import HabitatError as HabitatError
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
    from octomate.managers.workspaces import WorkspaceManager
    from octomate.tentacles.agent import AgentTentacle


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
class HabitatPool:
    """One named habitat pool yielding dedicated Habitat runtimes."""

    name: str
    config: HabitatConfig
    nerve: Nerve
    workspaces: WorkspaceManager
    volumes: VolumeManager
    habitat_type: builtins.type[Habitat] = field(init=False, repr=False)
    residences: dict[UUID7, Residence] = field(default_factory=dict, init=False)
    closed: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        match self.config:
            case NativeHabitatConfig():
                self.habitat_type = NativeHabitat
            case SrtHabitatConfig():
                self.habitat_type = SrtHabitat
            case SbxHabitatConfig():
                self.habitat_type = SbxHabitat

    @property
    def type(self) -> HabitatType:
        return self.habitat_type.type

    @property
    def managed(self) -> bool:
        return issubclass(self.habitat_type, ManagedHabitat)

    @property
    def os_sandbox(self) -> bool:
        return self.habitat_type.os_sandbox

    def create(
        self,
        *,
        owner_id: UUID7 | None,
        owner_root: Path | None,
        mode: HabitatMode | None = None,
    ) -> Habitat:
        """Instantiate one concrete Habitat runtime for this pool's backend."""
        selected = mode or self.config.modes[0]
        match self.config:
            case NativeHabitatConfig() as config:
                return NativeHabitat(
                    config=config,
                    mode=selected,
                    host_path=owner_root if owner_root is not None else Path.cwd(),
                )
            case SrtHabitatConfig() as config:
                if owner_id is None or owner_root is None:
                    raise HabitatError(
                        "Running in a sandbox requires a registered user"
                    )
                return SrtHabitat(
                    config=config,
                    mode=selected,
                    user_id=owner_id,
                    host_path=owner_root,
                    name=self.name,
                )
            case SbxHabitatConfig() as config:
                if owner_id is None or owner_root is None:
                    raise HabitatError(
                        "Running in a sandbox requires a registered user"
                    )
                return SbxHabitat(
                    config=config,
                    mode=selected,
                    user_id=owner_id,
                    host_path=owner_root,
                    name=self.name,
                )

    def select_mode(
        self,
        agent_id: str,
        *,
        habitable: tuple[HabitatMode, ...],
        requires_os_sandbox: bool = False,
        requires_publishing: bool = False,
        requested: HabitatMode | None = None,
    ) -> HabitatMode:
        """Select a permitted execution mode matching the agent's runtime requirements."""
        modes = self.config.modes
        requirement: str | None = None
        for mode in modes:
            if mode not in habitable or (requested is not None and requested != mode):
                continue
            if mode != "hosted":
                return mode
            if requires_os_sandbox and not self.os_sandbox:
                requirement = "nested OS sandbox support"
            elif requires_publishing and not issubclass(
                self.habitat_type, PublishedHabitat
            ):
                requirement = "TCP port publishing"
            else:
                return mode
        if requirement:
            raise ValueError(
                f"Hosted {agent_id} requires {requirement} in {self.name!r}"
            )
        if requested in modes:
            raise ValueError(f"Agent {agent_id!r} does not support {requested} mode.")
        raise ValueError(
            f"Agent {agent_id!r} supports {habitable}, "
            f"habitat {self.name!r} enables {modes}, requested {requested!r}"
        )

    def path(self, volume: Volume) -> Path | PurePosixPath:
        """Compute `volume`'s location in this pool without creating a residence."""
        if volume.is_profile and volume.usage != self.type:
            raise HabitatError("Profile belongs to another habitat provider")
        match self.config:
            case NativeHabitatConfig():
                return volume.path
            case SrtHabitatConfig():
                if volume.owner_id is None:
                    raise HabitatError(
                        "Running in a sandbox requires a registered user"
                    )
                root = self.workspaces.root(volume.owner_id).resolve()
                if not volume.path.resolve().is_relative_to(root):
                    raise HabitatError(
                        "Only the owner's volumes are visible in their habitat"
                    )
                return PurePosixPath(volume.path)
            case SbxHabitatConfig():
                if volume.owner_id is None:
                    raise HabitatError(
                        "Running in a sandbox requires a registered user"
                    )
                root = self.workspaces.root(volume.owner_id).resolve()
                source = volume.path.resolve()
                if not source.is_relative_to(root):
                    raise HabitatError(
                        "Only the owner's own volumes are visible in their sandbox"
                    )
                return SbxHabitat.mount_path / source.relative_to(root)

    def residence(self, scope: HabitatScope) -> Residence:
        """Internal lookup; callers must supply a core-authorized owner."""
        if scope.user_id not in self.residences:
            habitat = self.create(
                owner_id=scope.user_id,
                owner_root=self.workspaces.root(scope.user_id),
            )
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

    def status(self, scope: HabitatScope) -> HabitatEvent:
        return self.residence(scope).status

    def residenced(self, user_id: UUID7, conversation_id: UUID7) -> bool:
        """Whether an invocation of the conversation is inside this pool now."""
        residence = self.residences.get(user_id)
        return residence is not None and conversation_id in residence.conversations

    def grant_host_profiles(self, user_id: UUID7, profiles: Mapping[str, Path]) -> None:
        """Grant host CLI directories to one owner's native habitat residence."""
        if self.habitat_type is not NativeHabitat:
            return
        habitat = self.residence(HabitatScope(user_id=user_id)).habitat
        if isinstance(habitat, NativeHabitat):
            habitat.host_profiles = dict(profiles)

    @asynccontextmanager
    async def acquire(
        self,
        *volumes: Volume,
        owner_id: UUID7 | None,
        mode: HabitatMode | None = None,
        invocation_id: UUID7 | None = None,
        conversation_id: UUID7 | None = None,
        thread_id: UUID7 | None = None,
        agent_id: str | None = None,
    ) -> AsyncGenerator[Habitat]:
        """Acquire a dedicated Habitat instance from this pool."""
        if mode is not None and mode not in self.config.modes:
            raise HabitatError(f"Habitat {self.name!r} does not enable mode {mode!r}")
        if owner_id is None:
            if self.managed:
                raise HabitatError("Running in a sandbox requires a registered user")
            habitat = self.create(owner_id=None, owner_root=None, mode=mode)
            async with AsyncExitStack() as resources:
                resources.push_async_callback(habitat.stop)
                await resources.enter_async_context(habitat.resources)
                await habitat.prepare(*volumes)
                yield habitat
            return
        scope = (
            InvocationScope(
                user_id=owner_id,
                conversation_id=conversation_id,
                thread_id=thread_id,
            )
            if conversation_id is not None
            else HabitatScope(user_id=owner_id, thread_id=thread_id)
        )
        async with self.enter(scope, invocation_id or uuid7(), *volumes) as residence:
            if mode is None:
                yield residence.habitat
                return
            # Copy after preparation so concurrent modes borrow the same live runtime.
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


@dataclass
class HabitatManager:
    """Own all configured habitat pools and cross-pool selection and lifecycle."""

    config: Mapping[str, HabitatConfig]
    nerve: Nerve
    workspaces: WorkspaceManager
    volumes: VolumeManager
    pools: dict[str, HabitatPool] = field(default_factory=dict, init=False)
    closed: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        self.pools = {
            name: HabitatPool(
                name=name,
                config=config,
                nerve=self.nerve,
                workspaces=self.workspaces,
                volumes=self.volumes,
            )
            for name, config in self.config.items()
        }

    def pool(self, name: str) -> HabitatPool:
        """Return one configured habitat pool by name."""
        pool = self.pools.get(name)
        if pool is None:
            raise HabitatError(f"Unknown habitat {name!r}")
        return pool

    def resolve(
        self,
        agent: AgentTentacle[Any, Any],
        selection: AgentHabitatConfig | HabitatPreferences,
    ) -> tuple[HabitatPool, HabitatMode]:
        pool = self.pools.get(selection.name)
        if pool is None:
            raise ValueError(
                f"Agent {agent.id!r} selects unknown habitat {selection.name!r}"
            )
        return pool, pool.select_mode(
            agent.id,
            habitable=agent.habitable,
            requires_os_sandbox=agent.requires_os_sandbox,
            requires_publishing=agent.requires_publishing,
            requested=selection.mode,
        )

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
        pool = self.pool(name)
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
                await pool.workspaces.projects_for(thread, owner_id)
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
                pool.workspaces.open(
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
            async with asyncio.TaskGroup() as tasks:
                for volume in (
                    [storage.volume, *storage.additional_volumes]
                    if storage.worktree
                    else []
                ):
                    tasks.create_task(
                        pool.workspaces.worktree(habitat, volume, thread.id)
                    )
            workspace = Workspace.from_volumes(storage, habitat)
            if storage.tmp is not None and storage.tmp.id in workspace.mounts:
                habitat.tmp_dir = workspace.mounts[storage.tmp.id].root
            yield workspace

    def residenced(self, user_id: UUID7, conversation_id: UUID7) -> bool:
        """Whether an invocation of the conversation is inside any user sandbox now."""
        return any(
            pool.residenced(user_id, conversation_id) for pool in self.pools.values()
        )

    def grant_host_profiles(
        self,
        user_id: UUID7,
        profiles: Mapping[str, Path],
        *,
        name: str = "native",
    ) -> None:
        """Grant host CLI directories to one owner's native habitat pool."""
        if (pool := self.pools.get(name)) is not None:
            pool.grant_host_profiles(user_id, profiles)

    @asynccontextmanager
    async def connect(
        self, name: str, target: Thread | Project, owner_id: UUID7
    ) -> AsyncGenerator[Workspace]:
        """Hold the owner's workspace and habitat for the lifetime of a connection."""
        pool = self.pool(name)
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
            selected = await pool.workspaces.projects_for(target, owner_id)
            if target.project_id is not None and not selected:
                raise FileNotFoundError("Project not found")
            worktree = target.worktree
        async with (
            pool.workspaces.open(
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
            async with asyncio.TaskGroup() as tasks:
                for volume in (
                    [storage.volume, *storage.additional_volumes]
                    if storage.worktree
                    else []
                ):
                    tasks.create_task(
                        pool.workspaces.worktree(habitat, volume, target.id)
                    )
            yield Workspace.from_volumes(storage, habitat)

    @asynccontextmanager
    async def open_volume(self, volume: Volume) -> AsyncGenerator[Habitat]:
        """Hold existing file storage and acquire a habitat that can mount it."""
        if volume.owner_id is None or volume.usage not in (
            None,
            "tree",
            "attachments",
            "tmp",
        ):
            raise PermissionError("File delivery requires an owned workspace volume")
        if self.closed:
            raise HabitatError("No habitat can mount the source volume")
        open_pools = [pool for pool in self.pools.values() if not pool.closed]
        selected = next(
            (
                pool
                for pool in open_pools
                if (residence := pool.residences.get(volume.owner_id)) is not None
                and residence.status.phase == "ready"
                and (
                    volume.id in residence.habitat.mounts["working"]
                    or (
                        volume.usage in ("attachments", "tmp")
                        and residence.habitat.mounts.get(volume.usage) is not None
                    )
                )
            ),
            None,
        )
        if selected is None:
            for pool in open_pools:
                residence = pool.residences.get(volume.owner_id)
                try:
                    (
                        residence.habitat.path(volume)
                        if residence is not None
                        else pool.path(volume)
                    )
                except HabitatError:
                    continue
                selected = pool
                break
        if selected is None:
            raise HabitatError("No habitat can mount the source volume")
        async with (
            volume.storage.acquire(ephemeral=volume.ephemeral, existing_only=True),
            AsyncExitStack() as stack,
        ):
            volumes = [volume]
            if selected.managed:
                home = await self.volumes.slot(volume.owner_id, selected.type)
                await stack.enter_async_context(home())
                volumes.append(home)
            async with selected.acquire(*volumes, owner_id=volume.owner_id) as habitat:
                yield habitat

    @asynccontextmanager
    async def connect_stdio(
        self, name: str, thread: Thread, owner_id: UUID7, executable: str, *args: str
    ) -> AsyncGenerator[ByteStream]:
        """Run a core-selected transport helper in the owner's primary workspace."""
        pool = self.pool(name)
        if not pool.managed:
            raise HabitatError("Workspace stdio requires a managed habitat")
        async with self.connect(pool.name, thread, owner_id) as workspace:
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
        self, name: str, thread: Thread, owner_id: UUID7, public_key: str
    ) -> AsyncGenerator[ByteStream]:
        """Authorize one public key for the lifetime of this SSH connection."""
        helper = anyio.Path(__file__).parents[1] / "habitat" / "ssh.py"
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

    async def close(self) -> None:
        self.closed = True
        results = await asyncio.gather(
            *(pool.close() for pool in self.pools.values()),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
