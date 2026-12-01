"""Invocation resources and each registered user's persistent habitat."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Literal

import anyio
from pydantic import UUID7
from uuid_utils.compat import uuid7

from octomate.config.habitat import (
    HabitatConfig,
    NativeHabitatConfig,
    SbxHabitatConfig,
    SrtHabitatConfig,
)
from octomate.events import HabitatEvent, HabitatFailedEvent, HabitatProgressEvent
from octomate.habitat import Habitat, ManagedHabitat, NativeHabitat
from octomate.habitat import HabitatError as HabitatError
from octomate.habitat.sbx import SbxHabitat
from octomate.habitat.srt import SrtHabitat
from octomate.managers.workspaces import WorkspaceManager
from octomate.nerve import (
    HabitatTopic,
    Impulse,
    Nerve,
    UserTopic,
)
from octomate.schemas.conversation import Conversation
from octomate.schemas.habitat import InvocationScope
from octomate.schemas.project import Project
from octomate.schemas.thread import Thread
from octomate.schemas.volumes import UnregisteredProjectError, Volume
from octomate.schemas.workspaces import Workspace
from octomate.telemetry import habitat_logfire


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
    def environment(self) -> dict[str, str]:
        """Settings that point the harness at the owner's own volumes, as the
        habitat shows them.

        Package managers keep their stores beneath the cache. Codex keeps its
        memory-bearing home in the home volume in every runtime; the other
        native CLIs retain their host configuration and login.
        """
        settings: dict[str, str] = {}
        cache = self.workspace.cache
        if cache is not None:
            path = self.habitat.path(cache)
            settings.update(
                UV_CACHE_DIR=str(path / "uv"),
                npm_config_cache=str(path / "npm"),
                npm_config_store_dir=str(path / "pnpm"),
            )
        home = self.workspace.home
        if home is not None and isinstance(self.habitat, NativeHabitat):
            settings["CODEX_HOME"] = str(self.habitat.path(home) / ".codex")
        if home is not None and isinstance(self.habitat, ManagedHabitat):
            path = self.habitat.path(home)
            settings.update(
                CLAUDE_CONFIG_DIR=str(path / ".claude"),
                CODEX_HOME=str(path / ".codex"),
                DSH_HOME=str(path / ".dsh"),
            )
        return settings

    @property
    def cwd(self) -> Path | PurePosixPath:
        """The harness's working directory; `workspace.path` remains host-side."""
        return self.habitat.path(self.volume)

    @property
    def additional_dirs(self) -> list[Path | PurePosixPath]:
        """Additional project checkouts, resolved inside this invocation's habitat."""
        return [
            self.habitat.path(volume) for volume in self.workspace.additional_checkouts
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
    habitat: ManagedHabitat
    status: HabitatEvent
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    invocations: set[UUID7] = field(default_factory=set)
    # How many of the invocations inside belong to each conversation.
    conversations: Counter[UUID7] = field(default_factory=Counter)
    needs_cleanup: bool = False  # Preparation began and shutdown has not completed.
    idle: asyncio.TimerHandle | None = None
    stopping: asyncio.Task[None] | None = None


@dataclass
class HabitatManager:
    config: HabitatConfig
    nerve: Nerve
    workspaces: WorkspaceManager
    name: str = "default"  # Separates named habitats for the same user.
    residences: dict[UUID7, Residence] = field(default_factory=dict, init=False)
    closed: bool = field(default=False, init=False)

    @asynccontextmanager
    async def invoke(
        self,
        *,
        thread: Thread,
        conversation: Conversation,
        owner_id: UUID7 | None,
        interruption: Interruption | None = None,
    ) -> AsyncGenerator[Invocation]:
        """Own one call's resources for the full consumption of its events.

        A sandbox runs for a registered user; an unregistered sender is refused
        before anything is prepared.
        """
        invocation_id = uuid7()
        control = interruption or Interruption()
        with habitat_logfire.span(
            "habitat.invoke",
            invocation_id=invocation_id,
            thread_id=thread.id,
            conversation_id=conversation.id,
            user_id=owner_id,
            provider=self.config.provider,
        ):
            selected = (
                await self.workspaces.projects_for(thread, owner_id)
                if owner_id is not None
                else []
            )
            project = selected[0] if selected else None
            if isinstance(self.config, NativeHabitatConfig):
                if thread.project_id is not None and owner_id is None:
                    raise UnregisteredProjectError(
                        "A project workspace requires a registered user"
                    )
                habitat = NativeHabitat(config=self.config)
                await habitat.prepare()
                try:
                    async with (
                        habitat.resources,
                        self.workspaces.open(
                            thread.id,
                            project,
                            owner_id,
                            additional_projects=selected[1:],
                        ) as workspace,
                    ):
                        yield Invocation(
                            id=invocation_id,
                            conversation=conversation,
                            workspace=workspace,
                            habitat=habitat,
                            interruption=control,
                        )
                finally:
                    await habitat.stop()
                return
            if owner_id is None:
                raise HabitatError("Running in a sandbox requires a registered user")
            scope = InvocationScope(
                user_id=owner_id, conversation_id=conversation.id, thread_id=thread.id
            )
            # Release the sandbox lease before the workspace it mounts.
            async with (
                self.workspaces.open(
                    thread.id, project, owner_id, additional_projects=selected[1:]
                ) as workspace,
                self.enter(scope, invocation_id) as residence,
            ):
                yield Invocation(
                    id=invocation_id,
                    conversation=conversation,
                    workspace=workspace,
                    habitat=residence.habitat,
                    interruption=control,
                )

    def residenced(self, user_id: UUID7, conversation_id: UUID7) -> bool:
        """Whether an invocation of the conversation is inside the user's sandbox now."""
        residence = self.residences.get(user_id)
        return residence is not None and conversation_id in residence.conversations

    def residence(self, scope: InvocationScope) -> Residence:
        """Internal lookup; callers must supply a core-authorized owner."""
        if scope.user_id not in self.residences:
            habitat: ManagedHabitat
            match self.config:
                case SrtHabitatConfig() as config:
                    habitat = SrtHabitat(
                        config=config,
                        user_id=scope.user_id,
                        root=self.workspaces.root(scope.user_id),
                        name=self.name,
                    )
                case SbxHabitatConfig() as config:
                    habitat = SbxHabitat(
                        config=config,
                        user_id=scope.user_id,
                        root=self.workspaces.root(scope.user_id),
                        name=self.name,
                        home_dir=self.workspaces.host_storage.slot(
                            scope.user_id, "home"
                        ),
                    )
                case NativeHabitatConfig():
                    raise HabitatError("Habitat provider is 'native'; no habitat runs")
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

    def status(self, scope: InvocationScope) -> HabitatEvent:
        return self.residence(scope).status

    def report(
        self,
        residence: Residence,
        phase: Literal[
            "unknown", "preparing", "starting", "ready", "stopping", "stopped", "failed"
        ],
        *,
        scope: InvocationScope | None = None,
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
                "conversation_id": scope.conversation_id if scope else None,
                "error": str(error) if error is not None else None,
            },
        )

    @asynccontextmanager
    async def enter(
        self, scope: InvocationScope, invocation_id: UUID7
    ) -> AsyncGenerator[Residence]:
        residence = self.residence(scope)
        async with residence.lock:
            if self.closed:
                raise HabitatError("Habitat manager is shutting down")
            if invocation_id in residence.invocations:
                raise HabitatError("Invocation is already inside this habitat")
            if residence.idle is not None:
                residence.idle.cancel()
                residence.idle = None
            if residence.status.phase != "ready":
                await self.prepare(residence, scope, invocation_id)
            residence.invocations.add(invocation_id)
            residence.conversations[scope.conversation_id] += 1
        try:
            yield residence
        finally:
            with anyio.CancelScope(shield=True):
                async with residence.lock:
                    residence.invocations.discard(invocation_id)
                    residence.conversations[scope.conversation_id] -= 1
                    if not residence.conversations[scope.conversation_id]:
                        del residence.conversations[scope.conversation_id]
                    if not residence.invocations and not self.closed:
                        residence.idle = asyncio.get_running_loop().call_later(
                            residence.habitat.idle_timeout, self.idle_out, residence
                        )

    @habitat_logfire.instrument(
        "habitat.prepare", extract_args=["scope", "invocation_id"]
    )
    async def prepare(
        self, residence: Residence, scope: InvocationScope, invocation_id: UUID7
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
            await residence.habitat.prepare()
            self.report(residence, "ready", scope=scope, invocation_id=invocation_id)
        except BaseException as error:
            failure = (
                error
                if isinstance(error, HabitatError)
                else HabitatError(
                    "Habitat preparation was interrupted; no agent was dispatched"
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

    async def stop(self, residence: Residence, *, shutdown: bool = False) -> None:
        async with residence.lock:
            if residence.invocations and not shutdown:
                return
            if residence.idle is not None:
                residence.idle.cancel()
                residence.idle = None
            if not residence.needs_cleanup:
                return
            self.report(residence, "stopping")
            try:
                await self.halt(residence)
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
                self.stop(residence, shutdown=True)
                for residence in self.residences.values()
            ),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
