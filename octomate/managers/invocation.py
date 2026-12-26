"""Resolve agent execution preferences against the current deployment."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pydantic import UUID7
from uuid_utils.compat import uuid7

from octomate.config.agents.common import AgentRouteModelName
from octomate.managers.base import Manager
from octomate.managers.habitat import HabitatManager, Interruption, Invocation
from octomate.managers.user import UserManager
from octomate.providers import ProviderRegistry
from octomate.schemas.agent import AgentChoice, AgentOptions, UnavailableChoice
from octomate.schemas.conversation import Conversation
from octomate.schemas.thread import Thread
from octomate.schemas.user import (
    AgentPreferenceMap,
    AgentPreferences,
    HabitatPreferences,
)

if TYPE_CHECKING:
    from octomate.tentacles.agent import AgentTentacle


@dataclass
class ResolvedPreferences:
    agent: str | None
    agents: dict[str, AgentPreferences | str]  # Settings or a per-agent error.


@dataclass(kw_only=True)
class InvocationManager(Manager):
    """Prepare execution choices before dispatch and reject stale selections per agent."""

    users: UserManager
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
            habitat=HabitatPreferences(name=manager.name, mode=mode)
        )
        if permission := agent.default_permission_mode:
            defaults["permission_mode"] = permission
        # Discovery can report a default even when the harness should choose at runtime.
        if agent.models and (model := agent.resolve_model()):
            defaults["model"] = model
        efforts = {
            name: meta.default_effort
            for name, meta in agent.model_meta.items()
            if meta.default_effort is not None
        }
        if efforts:
            defaults["efforts"] = efforts
        self.users.defaults["agents"][agent.id] = defaults

    def options(self, agent: AgentTentacle[Any, Any]) -> AgentOptions:
        """Report valid choices and explain disabled modes using the dispatch checks."""
        default = self.users.defaults["agents"][agent.id]
        providers = [None, *(entry.name for entry in self.providers.config)]
        choices: set[AgentChoice] = set()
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
                    self.validate(agent, choice, saved=False)
                except ValueError as error:
                    unavailable.add(
                        UnavailableChoice(
                            habitat=habitat, provider=provider, reason=str(error)
                        )
                    )
                else:
                    choices.add(AgentChoice(habitat=habitat, provider=provider))
                    continue
                if provider is None:
                    break
        # Only providers offered on at least one route have a card in Settings.
        offered = {choice.provider for choice in choices}
        options = AgentOptions(
            default=default,
            choices=choices,
            unavailable={item for item in unavailable if item.provider in offered},
        )
        if detected := self.providers.discovered.get(agent.id):
            options["agent_provider"] = detected.name
        if (names := agent.config.model_providers) is not None:
            options["model_providers"] = list(
                dict.fromkeys(self.providers.resolve(name).name for name in names)
            )
        return options

    async def resolve(
        self, agent: AgentTentacle[Any, Any], owner_id: UUID7 | None
    ) -> AgentPreferences:
        saved = await self.users.saved_preferences(owner_id)
        preferences = self.users.preference(saved)["agents"][agent.id]
        self.validate(agent, preferences)
        return preferences

    async def prepare(
        self,
        owner_id: UUID7 | None,
        agents: dict[str, AgentTentacle[Any, Any]],
        overrides: AgentPreferenceMap,
    ) -> ResolvedPreferences:
        """Prepare each possible route, retaining a rejection only for the agent it affects."""
        saved = await self.users.saved_preferences(owner_id)
        baseline = self.users.preference(saved)["agents"]
        if owner_id is None:
            overrides = {}
        effective = (
            self.users.preference(saved, {"agents": overrides})["agents"]
            if overrides
            else baseline
        )
        resolved = ResolvedPreferences(agent=saved.get("agent"), agents={})
        for agent in agents.values():
            try:
                self.validate(agent, baseline[agent.id])
                if agent.id in overrides:
                    self.validate(agent, effective[agent.id], saved=False)
            except ValueError as error:
                resolved.agents[agent.id] = str(error)
            else:
                resolved.agents[agent.id] = effective[agent.id]
        return resolved

    async def resolve_habitats(
        self, owner_id: UUID7 | None, *agents: AgentTentacle[Any, Any]
    ) -> dict[str, HabitatManager]:
        preferences = self.users.preference(
            await self.users.saved_preferences(owner_id)
        )
        return {
            agent.id: self.validate(agent, preferences["agents"][agent.id])
            for agent in agents
        }

    @asynccontextmanager
    async def invoke(
        self,
        agent: AgentTentacle[Any, Any],
        *,
        thread: Thread,
        conversation: Conversation,
        owner_id: UUID7 | None,
        preferences: AgentPreferences,
        model: AgentRouteModelName | None = None,
        effort: str | None = None,
        interruption: Interruption | None = None,
    ) -> AsyncGenerator[Invocation]:
        """Own the selected agent's resources and stop control for one run."""
        control = interruption or Interruption()
        control.check()
        agent.check_permission_mode(conversation.permission_mode)
        selected = model or conversation.model or preferences.get("model")
        model = agent.resolve_model(selected) if selected is not None else None
        effort = await agent.resolve_effort(
            conversation, model=model, effort=effort, preferences=preferences
        )
        runtime_model = agent.models[model] if model is not None else None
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

    def validate(
        self,
        agent: AgentTentacle[Any, Any],
        preferences: AgentPreferences,
        *,
        saved: bool = True,
    ) -> HabitatManager:
        try:
            manager, mode = HabitatManager.resolve(
                self.habitats, agent, preferences["habitat"]
            )
            if (model := preferences.get("model")) and model not in agent.models:
                raise ValueError(f"{agent.id} no longer serves model {model!r}.")
            agent.check_permission_mode(preferences.get("permission_mode"))
            for route, effort in preferences.get("efforts", {}).items():
                if route not in agent.models:
                    raise ValueError(f"{agent.id} no longer serves model {route!r}.")
                agent.check_effort(route, effort)
            if (provider := preferences.get("provider")) is not None:
                configured = self.providers.resolve(provider, configured_only=True)
                agent.config.validate_provider(configured, mode)
        except ValueError as error:
            if not saved:
                raise
            raise ValueError(
                f"{error} Update or clear your saved preferences for {agent.id!r}."
            ) from error
        return manager
