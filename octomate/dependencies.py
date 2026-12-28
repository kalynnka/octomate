from typing import Annotated, Any

import httpx2
from fastapi import Depends, HTTPException
from starlette.requests import HTTPConnection

from octomate.base import Octomate
from octomate.managers.artifacts import ArtifactManager
from octomate.managers.auth import AuthManager
from octomate.managers.conversation import ConversationManager
from octomate.managers.deferred import DeferredActionManager
from octomate.managers.files import FileManager
from octomate.managers.gateway import GatewayManager
from octomate.managers.habitat import HabitatManager
from octomate.managers.invocation import InvocationManager
from octomate.managers.mcp import McpManager
from octomate.managers.oauth import OAuthManager
from octomate.managers.project import ProjectManager
from octomate.managers.skills import SkillManager
from octomate.managers.thread import ThreadManager
from octomate.managers.user import UserManager
from octomate.managers.workspaces import WorkspaceManager
from octomate.nerve import Nerves
from octomate.tentacles.agent import AgentDeps, AgentTentacle
from octomate.tentacles.base import Tentacle
from octomate.tentacles.channel import ChannelTentacle


def application(connection: HTTPConnection) -> Octomate:
    return connection.app  # ty: ignore[unsound-return]


def registered_tentacles(
    app: Annotated[Octomate, Depends(application)],
) -> dict[str, Tentacle]:
    return app.tentacles


def agent_tentacles(
    app: Annotated[Octomate, Depends(application)],
) -> dict[str, AgentTentacle[Any, Any]]:
    return app.agents


def channel_tentacles(
    app: Annotated[Octomate, Depends(application)],
) -> dict[str, ChannelTentacle[Any, Any]]:
    return app.channels


def http_client(app: Annotated[Octomate, Depends(application)]) -> httpx2.AsyncClient:
    return app.http_client


def managers(app: Annotated[Octomate, Depends(application)]) -> AgentDeps:
    return app.managers


def user_manager(app: Annotated[Octomate, Depends(application)]) -> UserManager:
    return app.users


def auth_manager(app: Annotated[Octomate, Depends(application)]) -> AuthManager:
    if app.auth is None:
        raise HTTPException(
            status_code=503, detail="Local account authentication is not configured"
        )
    return app.auth


def thread_manager(app: Annotated[Octomate, Depends(application)]) -> ThreadManager:
    return app.threads


def file_manager(app: Annotated[Octomate, Depends(application)]) -> FileManager:
    return app.files


def oauth_manager(app: Annotated[Octomate, Depends(application)]) -> OAuthManager:
    return app.oauth


def mcp_manager(app: Annotated[Octomate, Depends(application)]) -> McpManager:
    return app.mcp


def skill_manager(app: Annotated[Octomate, Depends(application)]) -> SkillManager:
    return app.skills


def artifact_manager(app: Annotated[Octomate, Depends(application)]) -> ArtifactManager:
    return app.artifacts


def workspace_manager(
    app: Annotated[Octomate, Depends(application)],
) -> WorkspaceManager:
    return app.workspaces


def invocation_manager(
    app: Annotated[Octomate, Depends(application)],
) -> InvocationManager:
    return app.invocations


def habitat_managers(
    app: Annotated[Octomate, Depends(application)],
) -> dict[str, HabitatManager]:
    return app.habitats


def agent_habitat_managers(
    app: Annotated[Octomate, Depends(application)],
) -> dict[str, HabitatManager]:
    """Habitat managers keyed by the registered agent that uses them."""
    return {
        agent_id: app.habitats[app.users.defaults["agents"][agent_id]["habitat"].name]
        for agent_id in app.agents
    }


def project_manager(app: Annotated[Octomate, Depends(application)]) -> ProjectManager:
    return app.projects


def conversation_manager(
    app: Annotated[Octomate, Depends(application)],
) -> ConversationManager:
    return app.conversations


def deferred_action_manager(
    app: Annotated[Octomate, Depends(application)],
) -> DeferredActionManager:
    return app.deferred_actions


def gateway_manager(app: Annotated[Octomate, Depends(application)]) -> GatewayManager:
    return app.gateway


def nerves(app: Annotated[Octomate, Depends(application)]) -> Nerves:
    return app.nerves
