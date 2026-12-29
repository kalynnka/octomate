"""Session resolution shared by MCP tools and resource providers."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token, get_http_headers

from octomate.managers.gateway import GatewayManager, OctomateSession
from octomate.mcp.gateway import CLIENT_HEADER, CONVERSATION_HEADER
from octomate.tentacles.agent import AgentDeps, AgentTentacle
from octomate.tentacles.base import Tentacle
from octomate.tentacles.channel import ChannelTentacle

if TYPE_CHECKING:
    from octomate.managers.files import FileManager
    from octomate.managers.invocation import InvocationManager
    from octomate.managers.project import ProjectManager
    from octomate.managers.thread import ThreadManager
    from octomate.managers.user import UserManager


type SessionResolver = Callable[[], Awaitable[OctomateSession]]


class InactiveTurn(ToolError):
    """A driven client has no active turn authorizing gateway operations."""


class MissingIdentity(ToolError):
    """A client has not named a driven conversation or native agent."""


async def resolve_session(
    *,
    tentacles: dict[str, Tentacle],
    files: FileManager,
    gateway: GatewayManager,
    invocations: InvocationManager,
    projects: ProjectManager,
    threads: ThreadManager,
    users: UserManager,
) -> OctomateSession:
    """Verify the bearer and bind it to a driven turn or a configured native agent."""
    headers = get_http_headers()
    access = get_access_token()
    principal = access.subject if access is not None else None
    conversation_header = headers.get(CONVERSATION_HEADER.lower())
    if conversation_header is not None:
        return await driven_session(gateway, users, conversation_header, principal)

    client = headers.get(CLIENT_HEADER.lower())
    if client is None:
        raise MissingIdentity(
            "This call names no identity: a driven turn names its conversation "
            f"with {CONVERSATION_HEADER}, a native session its agent with "
            f"{CLIENT_HEADER}. Both are written by config, so a call carrying "
            "neither has nothing the gateway may answer for."
        )
    if principal is None:
        raise ToolError(
            "A native session speaks for a registered user, and this call's "
            "bearer names none. Run `octomate configure --token` with "
            "their API token on their machine, then re-run the harness's "
            "`mcp install` command."
        )
    return await native_session(
        tentacles,
        client,
        principal,
        files=files,
        invocations=invocations,
        projects=projects,
        threads=threads,
        users=users,
    )


async def driven_session(
    gateway: GatewayManager,
    users: UserManager,
    conversation_header: str,
    username: str | None,
) -> OctomateSession:
    try:
        conversation_id = uuid.UUID(conversation_header)
    except ValueError:
        raise ToolError(
            f"{CONVERSATION_HEADER} is not a conversation id: {conversation_header!r}."
        ) from None
    session = gateway.get(conversation_id)
    if session is None or session.native:
        raise InactiveTurn(
            f"No turn of conversation {conversation_header} is at the gateway; a session "
            "reaches it only while the run that opened it is in flight.",
            log_level=logging.INFO,
        )
    kicker = await users.get(session.owner_id)
    if kicker is None or kicker.username != username:
        raise ToolError(
            f"Conversation {conversation_header}'s turn is not this bearer's to drive: "
            "a driven session speaks with its kicker's own credential, "
            "which its launch config carries."
        )
    return session


async def native_session(
    tentacles: dict[str, Tentacle],
    agent_tentacle_id: str,
    username: str,
    *,
    files: FileManager,
    invocations: InvocationManager,
    projects: ProjectManager,
    threads: ThreadManager,
    users: UserManager,
) -> OctomateSession:
    agents: dict[str, AgentTentacle[Any, AgentDeps]] = {
        id: tentacle
        for id, tentacle in tentacles.items()
        if isinstance(tentacle, AgentTentacle)
    }
    agent = agents.get(agent_tentacle_id)
    if agent is None:
        raise ToolError(
            f"{CLIENT_HEADER} names no configured agent: {agent_tentacle_id!r}."
        )
    profile = await users.native_profile(agent.id, username)
    if profile is None:
        raise RuntimeError(
            f"the bearer verified as {username!r} but the registry holds no such user"
        )
    return OctomateSession(
        channel_routes=None,
        preferences=await invocations.prepare(profile.user_id, agents, {}),
        current_agent_id=agent.id,
        channels={
            id: tentacle
            for id, tentacle in tentacles.items()
            if isinstance(tentacle, ChannelTentacle)
        },
        agents=agents,
        files=files,
        invocations=invocations,
        projects=projects,
        threads=threads,
        users=users,
        user_profile=profile,
        native=True,
        nerves=agent.deps.nerves,
    )
