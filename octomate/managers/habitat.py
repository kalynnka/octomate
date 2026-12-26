"""Invocation resources and each registered user's persistent habitat."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from copy import copy
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, ClassVar, Literal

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
from octomate.managers.workspaces import WorkspaceManager
from octomate.nerve import (
    HabitatTopic,
    Impulse,
    Nerve,
    UserTopic,
)
from octomate.schemas.conversation import Conversation
from octomate.schemas.habitat import HabitatScope, InvocationScope
from octomate.schemas.project import Project
from octomate.schemas.thread import Thread
from octomate.schemas.user import AgentPreferences, HabitatPreferences
from octomate.schemas.volumes import UnregisteredProjectError, Volume
from octomate.schemas.workspaces import Workspace
from octomate.telemetry import habitat_logfire

if TYPE_CHECKING:
    from octomate.tentacles.agent import AgentTentacle


class RunInterrupted(Exception):
    """A requested stop reached a boundary before starting or after settling a run."""


@dataclass
class Interruption:
    """A run-owned stop request, retained until its harness is ready to handle it."""

    requested: bool = False
    handler: Callable[[], Awaitable[None]] | None = None

    async def request(self) -> None:
        if self.requested:
            return
        self.requested = True
        if self.handler is not None:
            await self.handler()

    def check(self) -> None:
        if self.requested:
            raise RunInterrupted

    @asynccontextmanager
    async def handling(
        self, handler: Callable[[], Awaitable[None]]
    ) -> AsyncGenerator[None]:
        self.handler = handler
        try:
            if self.requested:
                await handler()
            yield
        finally:
            self.handler = None


@dataclass(frozen=True, kw_only=True)
class Invocation:
    """Core-authorized resources, valid only inside the core's owning contexts.

    Core prepares the storage and acquires any habitat before yielding this
    value. Adapters borrow them for the call; core owns their lifetime and the
    cleanup required on completion, failure, or cancellation.
    """

    id: UUID7  # Allocated by core before acquisition, shared with lifecycle events.
    conversation: Conversation  # Resolved by core; the run's history and settings.
    workspace: Workspace  # Prepared volume composition, owned by core for this call.
    habitat: Habitat  # Prepared environment, owned by core for this call.
    preferences: AgentPreferences = field(repr=False)
    interruption: Interruption = field(default_factory=Interruption)
    parent_run_id: str | None = None  # The parent turn commissioning this invocation.
    parent_tool_call_id: str | None = None  # The commission or whisper call it answers.

    def __post_init__(self) -> None:
        if isinstance(self.habitat, ManagedHabitat):
            if self.owner_id is None:
                raise ValueError("Habitat execution requires a registered user")
            if self.habitat.user_id != self.owner_id:
                raise ValueError("Habitat and volume owners do not match")

    @property
    def owner_id(self) -> UUID7 | None:
        return self.workspace.owner_id

    @property
    def host_profile(self) -> Path | None:
        """Local agent state when the executor uses a separate filesystem."""
        habitat = self.habitat
        if (
            isinstance(habitat, ManagedHabitat)
            and habitat.mode == "workspace"
            and not habitat.host_executables
        ):
            return habitat.workspace_home
        return None

    @property
    def home(self) -> Path | PurePosixPath | None:
        return self.host_profile or self.habitat.mounts["home"]

    @property
    def environment(self) -> dict[str, str]:
        """Only the executor uses the guest's home and dependency caches."""
        if home := self.host_profile:
            return {"HOME": str(home)}
        return self.habitat.environment

    @property
    def attachments(self) -> PurePosixPath | None:
        """Writable attachment copies belonging to this thread inside the habitat."""
        root = self.habitat.mounts["attachments"]
        return root / str(self.thread_id) if root is not None else None

    @property
    def writable_dirs(self) -> list[Path | PurePosixPath]:
        """Extra projects, shared dependencies and this thread's attachment copies."""
        attachments = self.attachments
        return [
            *self.additional_dirs,
            *self.habitat.writable_dirs,
            *([attachments] if attachments is not None else []),
        ]

    @property
    def cwd(self) -> Path | PurePosixPath:
        """The harness's working directory; `workspace.path` remains host-side."""
        return self.habitat.path(self.volume) / self.workspace.directory

    @property
    def additional_dirs(self) -> list[Path | PurePosixPath]:
        """Additional project volumes, resolved inside this invocation's habitat."""
        return [
            self.habitat.path(volume) / self.workspace.directory
            for volume in self.workspace.additional_volumes
        ]

    @property
    def project_context(self) -> str:
        """Selected project names and guest paths, primary first, for the harness."""
        if not self.additional_dirs:
            return ""
        return (
            "Workspace projects (the first is the primary working directory):\n"
            + json.dumps(
                [
                    {"name": project.name, "path": str(path)}
                    for project, path in zip(
                        self.workspace.projects,
                        [self.cwd, *self.additional_dirs],
                        strict=True,
                    )
                ]
            )
        )

    @property
    def thread_id(self) -> UUID7:
        return self.workspace.thread_id

    @property
    def project(self) -> Project | None:
        return self.workspace.project

    @property
    def volume(self) -> Volume:
        return self.workspace.volume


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

    @asynccontextmanager
    async def invoke(
        self,
        *,
        thread: Thread,
        conversation: Conversation,
        owner_id: UUID7 | None,
        preferences: AgentPreferences,
        interruption: Interruption | None = None,
    ) -> AsyncGenerator[Invocation]:
        """Own one call's resources for the full consumption of its events.

        A sandbox runs for a registered user; an unregistered sender is refused
        before anything is prepared.
        """
        mode = preferences["habitat"].mode
        if mode not in self.config.modes:
            raise HabitatError(f"Habitat {self.name!r} does not enable mode {mode!r}")
        invocation_id = uuid7()
        control = interruption or Interruption()
        async with AsyncExitStack() as resources:
            resources.enter_context(
                habitat_logfire.span(
                    "habitat.invoke",
                    invocation_id=invocation_id,
                    thread_id=thread.id,
                    conversation_id=conversation.id,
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
                    conversation_id=conversation.id,
                    thread_id=thread.id,
                )
                habitat = self.residence(scope).habitat
            workspace = await resources.enter_async_context(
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
                await habitat.prepare(*workspace.volumes)
            else:
                await resources.enter_async_context(
                    self.enter(scope, invocation_id, *workspace.volumes)
                )
                # Copy after preparation so both modes borrow the same live runtime.
                habitat = copy(habitat)
                habitat.mode = mode
            async with asyncio.TaskGroup() as tasks:
                for volume in (
                    [workspace.volume, *workspace.additional_volumes]
                    if workspace.worktree
                    else []
                ):
                    tasks.create_task(
                        self.workspaces.worktree(habitat, volume, thread.id)
                    )
            yield Invocation(
                id=invocation_id,
                conversation=conversation,
                workspace=workspace,
                habitat=habitat,
                preferences=preferences,
                interruption=control,
            )

    def residenced(self, user_id: UUID7, conversation_id: UUID7) -> bool:
        """Whether an invocation of the conversation is inside the user's sandbox now."""
        residence = self.residences.get(user_id)
        return residence is not None and conversation_id in residence.conversations

    @asynccontextmanager
    async def connect(
        self, thread: Thread, owner_id: UUID7
    ) -> AsyncGenerator[tuple[Workspace, Habitat]]:
        """Hold a thread's workspace and habitat for the lifetime of a connection."""
        if thread.owner_id != owner_id:
            raise PermissionError("Only the thread owner may connect to its workspace")
        if thread.kind == "native_thread":
            raise HabitatError(
                "External native session files are not available on core"
            )
        selected = await self.workspaces.projects_for(thread, owner_id)
        if thread.project_id is not None and not selected:
            raise FileNotFoundError("Project not found")
        async with AsyncExitStack() as resources:
            workspace = await resources.enter_async_context(
                self.workspaces.open(
                    thread.id,
                    selected[0] if selected else None,
                    owner_id,
                    habitat=self.config.type,
                    additional_projects=selected[1:],
                    worktree=thread.worktree,
                )
            )
            residence = await resources.enter_async_context(
                self.enter(
                    HabitatScope(user_id=owner_id, thread_id=thread.id),
                    uuid7(),
                    *workspace.volumes,
                )
            )
            habitat = residence.habitat
            async with asyncio.TaskGroup() as tasks:
                for volume in (
                    [workspace.volume, *workspace.additional_volumes]
                    if workspace.worktree
                    else []
                ):
                    tasks.create_task(
                        self.workspaces.worktree(habitat, volume, thread.id)
                    )
            yield workspace, habitat

    @asynccontextmanager
    async def connect_profile(
        self, scope: HabitatScope, mode: HabitatMode
    ) -> AsyncGenerator[Habitat | None]:
        """Open an existing owner profile for discovery without preparing a worktree."""
        profile = await self.volumes.find_profile(scope.user_id, self.config.type)
        if profile is None:
            yield None
            return
        async with profile(), self.enter(scope, uuid7(), profile) as residence:
            habitat = copy(residence.habitat)
            habitat.mode = mode
            yield habitat

    @asynccontextmanager
    async def connect_stdio(
        self, thread: Thread, owner_id: UUID7, executable: str, *args: str
    ) -> AsyncGenerator[ByteStream]:
        """Run a core-selected transport helper in the owner's primary workspace."""
        if isinstance(self.config, NativeHabitatConfig):
            raise HabitatError("Workspace stdio requires a managed habitat")
        async with self.connect(thread, owner_id) as (workspace, habitat):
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
