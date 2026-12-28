"""Resolve agent execution preferences and manage the lifetime of each invocation."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from pydantic import UUID7
from uuid_utils.compat import uuid7

from octomate.habitat import Habitat, ManagedHabitat, NativeHabitat
from octomate.managers.base import Manager
from octomate.managers.habitat import HabitatManager
from octomate.managers.user import UserManager
from octomate.providers import EMPTY_CATALOG, ProviderRegistry
from octomate.schemas.agent import (
    AgentCatalog,
    AgentChoice,
    AgentOptions,
    UnavailableChoice,
)
from octomate.schemas.conversation import Conversation
from octomate.schemas.project import Project
from octomate.schemas.thread import Thread
from octomate.schemas.user import (
    AgentPreferenceMap,
    AgentPreferences,
    HabitatPreferences,
)
from octomate.schemas.volumes import Volume
from octomate.schemas.workspaces import Workspace
from octomate.types.model import AgentRouteModelName, ModelCatalog

if TYPE_CHECKING:
    from pydantic_ai.models import Model

    from octomate.inference.base import Provider
    from octomate.managers.conversation import ConversationManager
    from octomate.tentacles.agent import AgentDeps, AgentTentacle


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
    provider: Provider[Any] | None = field(default=None, repr=False)
    model: Model | str | None = field(default=None, repr=False)
    effort: str | None = None
    permission_mode: str | None = None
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
    def model_name(self) -> str | None:
        if self.model is None or isinstance(self.model, str):
            return self.model
        return self.model.model_name

    @property
    def owner_id(self) -> UUID7 | None:
        return self.workspace.owner_id

    @property
    def workspace_home(self) -> Path | None:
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
        return self.workspace_home or self.habitat.mounts["home"]

    @property
    def environment(self) -> dict[str, str]:
        """Only the executor uses the guest's home and dependency caches."""
        if home := self.workspace_home:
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
        return self.conversation.thread_id

    @property
    def project(self) -> Project | None:
        return self.workspace.project

    @property
    def volume(self) -> Volume:
        return self.workspace.volume


@dataclass
class ResolvedPreferences:
    agent: str | None
    agents: dict[str, AgentPreferences | str]  # Settings or a per-agent error.
    catalogs: dict[str, ModelCatalog]  # Rejected agents have an empty catalog.


@dataclass(kw_only=True)
class InvocationManager(Manager):
    """Prepare execution choices before dispatch and reject stale selections per agent."""

    users: UserManager
    conversations: ConversationManager
    habitats: dict[str, HabitatManager]
    providers: ProviderRegistry
    interruptions: dict[tuple[str, UUID7], Interruption] = field(
        default_factory=dict, init=False, repr=False
    )

    def register(self, agent: AgentTentacle[Any, Any]) -> None:
        """Derive in-memory defaults when the agent connects."""
        manager, mode = HabitatManager.resolve(
            self.habitats, agent, agent.config.habitat
        )
        defaults = AgentPreferences(
            habitat=HabitatPreferences(name=manager.name, mode=mode),
            **agent.catalog.defaults,
        )
        if permission := agent.default_permission_mode:
            defaults["permission_mode"] = permission
        self.users.defaults["agents"][agent.id] = defaults

    def options(self, agent: AgentTentacle[Any, Any]) -> AgentOptions:
        """Report valid choices and explain disabled modes using the dispatch checks."""
        default = self.users.defaults["agents"][agent.id]
        providers = [None, *(entry.name for entry in self.providers.config)]
        catalogs: dict[str | None, AgentCatalog] = {}
        unavailable: set[UnavailableChoice] = set()
        habitats = {
            HabitatPreferences(name=name, mode=mode)
            for name, manager in self.habitats.items()
            for mode in manager.config.modes
        }
        for habitat in habitats:
            for provider in providers:
                choice = AgentPreferences(habitat=habitat)
                if provider is not None:
                    choice["provider"] = provider
                try:
                    _, catalog = self.validate(agent, choice, saved=False)
                except ValueError as error:
                    unavailable.add(
                        UnavailableChoice(
                            habitat=habitat, provider=provider, reason=str(error)
                        )
                    )
                    if provider is None:
                        break
                    continue
                if catalog.namespace not in catalogs:
                    catalogs[catalog.namespace] = AgentCatalog(
                        choices=set(),
                        unavailable=set(),
                        default_model=None if agent.closing else catalog.default_model,
                        routes=agent.routes(catalog),
                    )
                catalogs[catalog.namespace]["choices"].add(
                    AgentChoice(habitat=habitat, provider=provider)
                )
        for group in catalogs.values():
            offered = {choice.provider for choice in group["choices"]}
            group["unavailable"].update(
                item
                for item in unavailable
                if item.provider is None or item.provider in offered
            )
        options = AgentOptions(default=default, catalogs=list(catalogs.values()))
        if (detected := self.providers.host_provider(agent.id)) and detected.name:
            options["agent_provider"] = detected.name
        if (names := agent.config.model_providers) is not None:
            options["model_providers"] = list(
                dict.fromkeys(self.providers.resolve(name).name for name in names)
            )
        return options

    def preferences(self, *layers: AgentPreferenceMap) -> AgentPreferenceMap:
        """Replace inherited model choices only when a layer switches catalogs."""
        effective = self.users.preference()["agents"]
        catalogs = self.providers.configured_models
        for layer in layers:
            for agent_id, changes in layer.items():
                if "provider" not in changes or agent_id not in effective:
                    continue
                current = effective[agent_id]
                previous = catalogs.get(current.get("provider", ""))
                catalog = catalogs.get(changes["provider"])
                if catalog is previous:
                    continue
                current.pop("model", None)
                current.pop("efforts", None)
                defaults = (catalog or self.providers.models(agent_id)).defaults
                effective[agent_id] = {**current, **defaults}
            self.users.overlay(effective, layer)
        return effective

    async def resolve(
        self,
        agent: AgentTentacle[Any, Any],
        owner_id: UUID7 | None,
        *,
        overrides: AgentPreferenceMap | None = None,
    ) -> AgentPreferences:
        prepared = await self.prepare(owner_id, {agent.id: agent}, overrides or {})
        preferences = prepared.agents[agent.id]
        if isinstance(preferences, str):
            raise ValueError(preferences)
        return preferences

    async def prepare(
        self,
        owner_id: UUID7 | None,
        agents: dict[str, AgentTentacle[Any, Any]],
        overrides: AgentPreferenceMap,
    ) -> ResolvedPreferences:
        """Prepare each possible route, retaining a rejection only for the agent it affects."""
        saved = await self.users.saved_preferences(owner_id)
        settings = saved.get("agents", {})
        baseline = self.preferences(settings)
        if owner_id is None:
            overrides = {}
        effective = self.preferences(settings, overrides) if overrides else baseline
        resolved = ResolvedPreferences(agent=saved.get("agent"), agents={}, catalogs={})
        for agent in agents.values():
            try:
                _, catalog = self.validate(agent, baseline[agent.id])
                if agent.id in overrides:
                    _, catalog = self.validate(agent, effective[agent.id], saved=False)
            except ValueError as error:
                resolved.agents[agent.id] = str(error)
                resolved.catalogs[agent.id] = EMPTY_CATALOG
            else:
                resolved.agents[agent.id] = effective[agent.id]
                resolved.catalogs[agent.id] = catalog
        return resolved

    def habitat(self, prepared: ResolvedPreferences, agent_id: str) -> HabitatManager:
        preferences = prepared.agents[agent_id]
        if isinstance(preferences, str):
            raise ValueError(preferences)
        return self.habitats[preferences["habitat"].name]

    async def resolve_effort(
        self,
        agent: AgentTentacle[Any, Any],
        conversation: Conversation | None,
        *,
        model: AgentRouteModelName | None = None,
        effort: str | None = None,
        preferences: AgentPreferences | None = None,
        catalog: ModelCatalog | None = None,
    ) -> str | None:
        """Use an explicit effort, then the conversation's, then the per-model default."""
        if effort is None and conversation is not None:
            effort = conversation.effort
        defaults = preferences.get("efforts", {}) if preferences else {}
        if effort is None and not defaults:
            return None
        if model is None and conversation is not None:
            model = await self.conversations.latest_model(conversation.id)
        if catalog is None:
            catalog = agent.deps.providers.models(
                agent.id, provider=preferences.get("provider") if preferences else None
            )
        model = model or catalog.default_model
        if effort is None:
            return defaults.get(catalog.resolve(model) or model) if model else None

        route = catalog.select(agent.id, model)
        if route is None:
            raise ValueError(
                "The runtime's model is unknown; select a model to set effort"
            )
        catalog.models[route].check_effort(agent.id, route, effort)
        return effort

    @asynccontextmanager
    async def invoke(
        self,
        agent: AgentTentacle[Any, Any],
        *,
        thread: Thread,
        conversation: Conversation,
        owner_id: UUID7 | None,
        preferences: AgentPreferences,
        catalog: ModelCatalog | None = None,
        model: AgentRouteModelName | None = None,
        effort: str | None = None,
        interruption: Interruption | None = None,
    ) -> AsyncGenerator[Invocation]:
        """Own the selected agent's resources and stop control for one run."""
        control = interruption or Interruption()
        control.check()
        agent.check_permission_mode(conversation.permission_mode)
        selected = model or conversation.model or preferences.get("model")
        if catalog is None:
            catalog = agent.deps.providers.models(
                agent.id, provider=preferences.get("provider")
            )
        if selected is not None:
            model = catalog.select(agent.id, selected)
        effort = await self.resolve_effort(
            agent,
            conversation,
            model=model,
            effort=effort,
            preferences=preferences,
            catalog=catalog,
        )
        runtime_model = agent.runtime_model(model) if model is not None else None
        selection = preferences["habitat"]
        manager = self.habitats[selection.name]
        provider = self.providers.get(preferences.get("provider"))
        invocation_id = uuid7()
        async with manager.acquire(
            invocation_id=invocation_id,
            thread=thread,
            conversation_id=conversation.id,
            owner_id=owner_id,
            mode=selection.mode,
        ) as (workspace, habitat):
            if isinstance(habitat, NativeHabitat) and habitat.host_profiles:
                profile = habitat.host_profiles.get(agent.id)
                habitat.host_profiles = (
                    {agent.id: profile}
                    if provider is None and profile is not None
                    else {}
                )
            invocation = Invocation(
                id=invocation_id,
                conversation=conversation,
                workspace=workspace,
                habitat=habitat,
                provider=provider,
                model=runtime_model,
                effort=effort,
                permission_mode=conversation.permission_mode
                or preferences.get("permission_mode"),
                interruption=control,
            )
            control.check()
            key = (agent.id, invocation.id)
            self.interruptions[key] = control
            try:
                yield invocation
            finally:
                del self.interruptions[key]

    async def interrupt(self, agent_id: str, invocation_id: UUID7) -> None:
        if control := self.interruptions.get((agent_id, invocation_id)):
            await control.request()

    def validate[OutputT, DepsT: AgentDeps](
        self,
        agent: AgentTentacle[OutputT, DepsT],
        preferences: AgentPreferences,
        *,
        saved: bool = True,
    ) -> tuple[HabitatManager, ModelCatalog]:
        try:
            manager, mode = HabitatManager.resolve(
                self.habitats, agent, preferences["habitat"]
            )
            catalog = agent.deps.providers.models(
                agent.id, provider=preferences.get("provider")
            )
            if (model := preferences.get("model")) and model not in catalog.models:
                raise ValueError(f"{agent.id} no longer serves model {model!r}.")
            agent.check_permission_mode(preferences.get("permission_mode"))
            for route, effort in preferences.get("efforts", {}).items():
                if (meta := catalog.models.get(route)) is None:
                    raise ValueError(f"{agent.id} no longer serves model {route!r}.")
                meta.check_effort(agent.id, route, effort)
            if (provider := preferences.get("provider")) is not None:
                agent.check_provider(provider, mode)
        except ValueError as error:
            if not saved:
                raise
            raise ValueError(
                f"{error} Update or clear your saved preferences for {agent.id!r}."
            ) from error
        return manager, catalog
