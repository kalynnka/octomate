"""Resolve agent execution preferences against the current deployment."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import UUID7

from octomate.managers.base import Manager
from octomate.managers.habitat import HabitatManager
from octomate.managers.user import UserManager
from octomate.providers import ProviderRegistry
from octomate.schemas.agent import AgentChoice, AgentOptions, UnavailableChoice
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
        providers = [None, *(entry.name for entry in self.providers.config.root)]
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
            if permission := preferences.get("permission_mode"):
                agent.check_permission_mode(permission)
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
