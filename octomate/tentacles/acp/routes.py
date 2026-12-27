"""ACP v1 at `WS /api/acp`, exposing Octomate as one agent.

The Authorization header carries an `acp`-scoped bearer. Send one JSON-RPC object
per text frame; this is a custom WebSocket transport, not Streamable HTTP.
Initialize, create or reopen a session, and select a returned model option using
`session/set_config_option` with `configId: "model"`. Provider names never occur
in the URL. See `AcpBroker` for session ownership, workspace and MCP contracts.
"""

from typing import Annotated

from anyio import CancelScope
from fastapi import APIRouter, Depends, WebSocket
from pydantic import JsonValue

from octomate.dependencies import (
    conversation_manager,
    deferred_action_manager,
    invocation_manager,
    project_manager,
    registered_tentacles,
    thread_manager,
    user_manager,
    workspace_manager,
)
from octomate.dependencies import nerves as nervous_system
from octomate.managers.conversation import ConversationManager
from octomate.managers.deferred import DeferredActionManager
from octomate.managers.invocation import InvocationManager
from octomate.managers.project import ProjectManager
from octomate.managers.thread import ThreadManager
from octomate.managers.user import UserManager
from octomate.managers.workspaces import WorkspaceManager
from octomate.nerve import Nerves
from octomate.schemas.user import UserProfile
from octomate.tentacles.acp.auth import acp_sender
from octomate.tentacles.acp.broker import AcpBroker
from octomate.tentacles.acp.channel import AcpChannelTentacle
from octomate.tentacles.acp.transport import websocket_connection
from octomate.tentacles.base import Tentacle


def build_acp_router(tentacle: AcpChannelTentacle) -> APIRouter:
    """Bind authentication and connections to the registered ACP instance."""
    router = APIRouter(prefix="/api/acp", tags=[tentacle.type])

    @router.websocket("")
    async def acp_connection(
        websocket: WebSocket,
        nerves: Annotated[Nerves, Depends(nervous_system)],
        tentacles: Annotated[dict[str, Tentacle], Depends(registered_tentacles)],
        invocations: Annotated[InvocationManager, Depends(invocation_manager)],
        threads: Annotated[ThreadManager, Depends(thread_manager)],
        conversations: Annotated[ConversationManager, Depends(conversation_manager)],
        projects: Annotated[ProjectManager, Depends(project_manager)],
        workspaces: Annotated[WorkspaceManager, Depends(workspace_manager)],
        users: Annotated[UserManager, Depends(user_manager)],
        deferred_actions: Annotated[
            DeferredActionManager, Depends(deferred_action_manager)
        ],
        sender: Annotated[UserProfile, Depends(acp_sender(tentacle))],
    ) -> None:
        """Serve the authenticated caller through registered agents and the reflex."""

        async def handle(
            method: str, params: JsonValue | None, notification: bool
        ) -> JsonValue | None:
            return await broker.handle(method, params, notification)

        await websocket.accept()
        async with websocket_connection(websocket, handle) as connection:
            broker = AcpBroker(
                tentacle,
                sender,
                connection,
                nerves,
                tentacles=tentacles,
                invocations=invocations,
                threads=threads,
                conversations=conversations,
                projects=projects,
                workspace_manager=workspaces,
                users=users,
                deferred_actions=deferred_actions,
            )

            async def shutdown() -> None:
                broker.disconnected = True
                with CancelScope(shield=True):
                    try:
                        await connection.close()
                    finally:
                        await broker.close()

            try:
                await connection.main_loop()
            finally:
                await shutdown()

    return router
