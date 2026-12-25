"""Resolve agent execution preferences against the current deployment."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import product
from typing import TYPE_CHECKING, Any

from pydantic import UUID7

from octomate.config.acp import AcpAgentConfig
from octomate.config.agents.codex import CodexConfig
from octomate.config.agents.inkling import InklingConfig
from octomate.managers.base import Manager
from octomate.managers.habitat import HabitatManager
from octomate.managers.user import UserManager
from octomate.providers import ProviderRegistry
from octomate.schemas.agent import AgentOptions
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
        if isinstance(agent.config, CodexConfig) and agent.config.provider:
            defaults["provider"] = agent.config.provider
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
        """Offer only combinations accepted by the same checks used at dispatch."""
        default = self.users.defaults["agents"][agent.id]
        providers = [default.get("provider")]
        if isinstance(agent.config, (CodexConfig, AcpAgentConfig)):
            providers.extend(
                entry.name
                for entry in self.providers.config.root
                if entry.name != default.get("provider")
            )
        choices: list[AgentPreferences] = []
        for (name, manager), provider in product(self.habitats.items(), providers):
            for mode in dict.fromkeys(manager.config.modes):
                choice = AgentPreferences(
                    habitat=HabitatPreferences(name=name, mode=mode)
                )
                if provider is not None:
                    choice["provider"] = provider
                try:
                    self.validate(agent, choice, saved=False)
                except ValueError:
                    continue
                choices.append(choice)
        options = AgentOptions(default=default, choices=choices)
        if detected := self.providers.discovered.get(agent.id):
            options["agent_provider"] = detected.name
        if isinstance(agent.config, InklingConfig):
            options["model_providers"] = list(
                dict.fromkeys(
                    self.providers.resolve(model.provider).name
                    for model in agent.config.models
                    if model.provider is not None
                )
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
            provider = preferences.get("provider")
            if provider is None:
                return manager
            configured = self.providers.resolve(provider, configured_only=True)
            if isinstance(agent.config, CodexConfig):
                agent.config.validate_provider(configured, manager.config, mode)
            elif isinstance(agent.config, AcpAgentConfig):
                # Keep the ACP SDK out of deployments without an ACP agent.
                from octomate.tentacles.acp.base import AcpAgentTentacle

                if not isinstance(agent, AcpAgentTentacle):
                    raise ValueError(
                        f"Agent {agent.id!r} cannot negotiate ACP providers"
                    )
                agent.config.validate_provider(configured, mode, agent.provider_routes)
            else:
                raise ValueError(
                    f"Agent {agent.id!r} cannot use provider {provider!r} in {mode} mode."
                )
        except ValueError as error:
            if not saved:
                raise
            raise ValueError(
                f"{error} Update or clear your saved preferences for {agent.id!r}."
            ) from error
        return manager
