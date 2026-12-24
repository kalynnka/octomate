"""Registered agents, providers, routable models, and approval permission postures."""

from typing import Annotated

from fastapi import APIRouter, Depends, Security
from pydantic import BaseModel, Field

from octomate.auth import current_user
from octomate.base import Octomate
from octomate.config.agents import AgentRouteModelName
from octomate.config.providers import AnthropicProviderConfig, OpenAIProviderConfig
from octomate.dependencies import application
from octomate.providers import ProviderOption
from octomate.schemas.agent import AgentInfo, AgentOptions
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

    @router.get("/routes", dependencies=[Security(current_user, scopes=["api:read"])])
    async def routes() -> list[RouteInfo]:
        return [
            RouteInfo(
                id=f"{agent_config.agent}{ROUTE_SEP}{agent_config.model or ''}",
                agent=agent_config.agent,
                model=agent_config.model,
            )
            for agent_config in channel.routable_agents()
        ]

    @router.get(
        "/permissions", dependencies=[Security(current_user, scopes=["api:read"])]
    )
    async def permission_modes(
        app: Annotated[Octomate, Depends(application)],
    ) -> dict[str, AgentPostures]:
        """Return approval modes and defaults for agents this instance runs.

        Each provider defines its own modes. Tailed runtimes are read-only.
        """
        postures: dict[str, AgentPostures] = {}
        for agent_id, agent in app.agents.items():
            configured = agent.default_permission_mode
            # An agent that failed to start has no catalog, only its configuration.
            if configured is None or not agent.permission_modes:
                continue
            agent.check_permission_mode(configured)
            postures[agent_id] = AgentPostures(
                modes=agent.permission_modes, default=configured
            )
        return postures

    @router.get("/options", dependencies=[Security(current_user, scopes=["api:read"])])
    async def options(
        app: Annotated[Octomate, Depends(application)],
    ) -> dict[str, AgentOptions]:
        """List deployment choices before applying the user's saved preferences."""
        return {
            name: app.invocations.options(agent) for name, agent in app.agents.items()
        }

    @router.get(
        "/providers", dependencies=[Security(current_user, scopes=["api:read"])]
    )
    async def list_providers(
        app: Annotated[Octomate, Depends(application)],
    ) -> list[ProviderOption]:
        return [
            ProviderOption(
                name=provider.name,
                type=provider.type,
                api_format=provider.api_format,
                source="operator",
                description=provider.description,
                auth_type=provider.auth.type if provider.auth else None,
                base_url=provider.base_url
                if isinstance(provider, OpenAIProviderConfig | AnthropicProviderConfig)
                else None,
            )
            for provider in app.config.providers.root
        ] + app.host_providers

    @router.get("", dependencies=[Security(current_user, scopes=["api:read"])])
    async def list_agents(
        app: Annotated[Octomate, Depends(application)],
    ) -> list[AgentInfo]:
        """List registered agents, their full model catalogs and live session counts.

        Each catalog includes model descriptions and supported effort levels.
        `GET /agents/routes` lists only the route IDs a directive may name.
        """
        return [agent.info for agent in app.agents.values()]

    return router
