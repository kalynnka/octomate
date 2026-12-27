"""Registered agents, providers, routable models, and approval permission postures."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Security
from pydantic import BaseModel, Field

from octomate.auth import current_user
from octomate.base import Octomate
from octomate.config.agents import AgentRouteModelName
from octomate.config.providers import AnthropicProviderConfig, OpenAIProviderConfig
from octomate.dependencies import agent_tentacles, application, invocation_manager
from octomate.managers.invocation import InvocationManager
from octomate.providers import ProviderOption
from octomate.schemas.agent import AgentInfo, AgentOptions
from octomate.schemas.user import User
from octomate.tentacles.agent import AgentTentacle
from octomate.tentacles.fastapi.base import ROUTE_SEP, FastapiTentacle
from octomate.types.permissions import AgentPermissionMode, PermissionMode


class RouteInfo(BaseModel):
    """One route a directive may name, as `GET /agents/routes` lists it."""

    id: str = Field(description="The route id a directive's `model` field names.")
    agent: str
    model: AgentRouteModelName | None


class AgentPostures(BaseModel):
    """An agent's approval modes and default, as `GET /agents/permissions` lists them."""

    modes: tuple[PermissionMode, ...] = Field(
        description="Approval modes in the order defined by this agent."
    )
    default: AgentPermissionMode = Field(
        description="What a conversation of this agent's runs under when it declares "
        "nothing of its own — the configured default, which is what a NULL "
        "`permission_mode` means rather than 'no posture'."
    )


def build_agents_router(channel: FastapiTentacle) -> APIRouter:
    """Build agent, provider, route picker, and permission posture routes."""
    router = APIRouter(prefix="/agents")

    @router.get("/routes")
    async def routes(
        user: Annotated[User, Security(current_user, scopes=["api:read"])],
        invocations: Annotated[InvocationManager, Depends(invocation_manager)],
    ) -> list[RouteInfo]:
        preferences = await invocations.prepare(user.id, channel.agents, {})
        return [
            RouteInfo(
                id=f"{agent_config.agent}{ROUTE_SEP}{agent_config.model or ''}",
                agent=agent_config.agent,
                model=agent_config.model,
            )
            for agent_config in channel.routable_agents(preferences)
        ]

    @router.get(
        "/permissions", dependencies=[Security(current_user, scopes=["api:read"])]
    )
    async def permission_modes(
        agents: Annotated[dict[str, AgentTentacle[Any, Any]], Depends(agent_tentacles)],
    ) -> dict[str, AgentPostures]:
        """Return approval modes and defaults for agents this instance runs.

        Each provider defines its own modes. Tailed runtimes are read-only.
        """
        postures: dict[str, AgentPostures] = {}
        for agent_id, agent in agents.items():
            configured = agent.default_permission_mode
            # An agent that failed to start has no catalog, only its configuration.
            if configured is None or not agent.permission_modes:
                continue
            postures[agent_id] = AgentPostures(
                modes=agent.permission_modes, default=configured
            )
        return postures

    @router.get("/options", dependencies=[Security(current_user, scopes=["api:read"])])
    async def options(
        agents: Annotated[dict[str, AgentTentacle[Any, Any]], Depends(agent_tentacles)],
        invocations: Annotated[InvocationManager, Depends(invocation_manager)],
    ) -> dict[str, AgentOptions]:
        """List deployment choices before applying the user's saved preferences."""
        return {name: invocations.options(agent) for name, agent in agents.items()}

    @router.get(
        "/providers", dependencies=[Security(current_user, scopes=["api:read"])]
    )
    async def list_providers(
        app: Annotated[Octomate, Depends(application)],
    ) -> list[ProviderOption]:
        providers = [
            ProviderOption(
                name=provider.name,
                type=provider.type,
                api_format=provider.api_format,
                source="operator",
                description=provider.description,
                auth_type=provider.auth.method if provider.auth else None,
                base_url=provider.base_url
                if isinstance(provider, OpenAIProviderConfig | AnthropicProviderConfig)
                else None,
            )
            for provider in app.config.providers
        ]
        for agent_id, name in app.providers.host_providers.items():
            detected = app.providers.discovered[agent_id]
            providers.append(
                ProviderOption(
                    name=name,
                    agent_id=agent_id,
                    display_name=detected.name,
                    type="host",
                    source="operator",
                    description=f"Detected on the server host for {agent_id}.",
                    api_format=detected.api_format,
                    auth_type=detected.auth_type,
                    base_url=str(detected.base_url) if detected.base_url else None,
                )
            )
        return providers

    @router.get("")
    async def list_agents(
        user: Annotated[User, Security(current_user, scopes=["api:read"])],
        invocations: Annotated[InvocationManager, Depends(invocation_manager)],
        agents: Annotated[dict[str, AgentTentacle[Any, Any]], Depends(agent_tentacles)],
    ) -> list[AgentInfo]:
        """List registered agents, their selected provider catalogs and live session counts.

        Each catalog includes model descriptions and supported effort levels.
        `GET /agents/routes` lists only the route IDs a directive may name.
        """
        preferences = await invocations.prepare(user.id, agents, {})
        return [agent.info(preferences.catalogs[agent.id]) for agent in agents.values()]

    return router
