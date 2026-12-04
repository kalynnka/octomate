"""Compose gateway, history, todos and installed integrations on one MCP server."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, Literal

import httpx2
from fastmcp import FastMCP
from fastmcp.dependencies import Depends
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AuthProvider, RemoteAuthProvider
from fastmcp.server.dependencies import get_context
from mcp.shared.exceptions import MCPError
from mcp.types import ToolListChangedNotification
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS
from octomate_protocol.gateway import GATEWAY_NAMESPACE, gateway_tool
from pydantic import UUID7, Field, WithJsonSchema

from octomate.capabilities.history import history_instructions
from octomate.managers.conversation import ConversationManager
from octomate.managers.gateway import OctomateSession
from octomate.managers.mcp import McpManager, McpUnavailable
from octomate.managers.skills import SkillManager
from octomate.managers.thread import ThreadManager
from octomate.mcp.base import OCTOMATE_MCP_PATH as OCTOMATE_MCP_PATH
from octomate.mcp.base import OCTOMATE_SERVER_NAME, KnownBearers
from octomate.mcp.gateway import (
    gateway_instructions,
    handoff_instructions,
    mount_gateway,
)
from octomate.mcp.history import HISTORY_TOOL_NAMES, mount_history
from octomate.mcp.oauth import OAUTH_NAMESPACE, mount_oauth
from octomate.mcp.projects import project_instructions, projects_mcp
from octomate.mcp.proxy import SEARCH_MCP_TOOLS, InstalledMcpProvider, ToolSearch
from octomate.mcp.skills import skills_mcp
from octomate.mcp.todos import mount_todos, todo_instructions
from octomate.nerve import Nerves
from octomate.schemas.mcp import (
    McpInstallRequest,
    McpServerSummary,
    McpTentacleInfo,
    McpToolCatalog,
    NoAuth,
    OAuth,
)
from octomate.schemas.user import User
from octomate.types.oauth import HttpsUrl

HISTORY_NAMESPACE = "history"
TENTACLES_SERVER_NAME = "tentacles"
LIST_MCP_TOOLS = "mcp_list_tools"
LIST_MCPS = "mcp_list_servers"
LIST_MCP_TENTACLES = "mcp_list_tentacles"
INSTALL_MCP = "mcp_install"
UNINSTALL_MCP = "mcp_uninstall"
ENABLE_MCP = "mcp_enable"
DISABLE_MCP = "mcp_disable"


def history_tool(name: str) -> str:
    """A history tool's served name, from the capability's own."""
    return f"{HISTORY_NAMESPACE}_{HISTORY_TOOL_NAMES[name]}"


async def notify_tools_changed() -> None:
    """Notify the calling client when its protocol supports request-stream updates.

    Newer protocol versions require subscriptions, which FastMCP does not serve.
    The stateless endpoint always exposes current availability through tools/list.
    """
    context = get_context()
    request = context.request_context
    if request is not None and request.protocol_version in HANDSHAKE_PROTOCOL_VERSIONS:
        await context.send_notification(ToolListChangedNotification())


def tentacle_instructions() -> str:
    return (
        "When searching for tools, also check the MCP servers proxied by Octomate "
        "before concluding that a needed tool is unavailable. "
        f"Call `{LIST_MCPS}` to discover the current user's installed MCPs. "
        f"Use `{SEARCH_MCP_TOOLS}` to find matching tool definitions, or use the "
        "MCP tools/list catalog. Call each discovered tool directly by its exact "
        "name. Search does not change the catalog. "
        f"Use `{LIST_MCP_TOOLS}` to read an installation's upstream instructions "
        "and original tool definitions. "
        f"When the user asks to install an MCP, use `{LIST_MCP_TENTACLES}` to find "
        f"configured offerings, then `{INSTALL_MCP}`. Remote MCPs can also be "
        "installed by HTTPS URL with no authentication or dynamic OAuth. "
        f"Use `{ENABLE_MCP}`, `{DISABLE_MCP}`, and `{UNINSTALL_MCP}` with an "
        "installation's id when the user requests those changes. "
        "If authorization is required, use `oauth_connect` with that namespace "
        "and an available OAuth flow to send the user a private authorization "
        "link, then `oauth_confirm`. Installing does not authorize an MCP. "
        "OAuth links require a channel with private delivery. Enter personal "
        "bearer tokens through the authenticated MCP HTTP API, never tool arguments. "
        "When an unregistered channel user asks to link the profile driving the "
        "current turn to an Octomate account, use `oauth_link_profile`; it privately "
        "delivers the browser flow without accepting or returning an identity."
    )


def octomate_instructions() -> str:
    return "\n".join(
        [
            todo_instructions(),
            gateway_instructions(gateway_tool),
            project_instructions(),
            handoff_instructions(),
            history_instructions(history_tool),
            tentacle_instructions(),
        ]
    )


def tentacles_mcp(
    resolve_session: Callable[[], Awaitable[OctomateSession]],
    *,
    manager: McpManager,
) -> FastMCP:
    """Serve discovery, calls, and authorization for the current user's MCPs."""
    mcp = FastMCP(
        name=TENTACLES_SERVER_NAME,
        instructions=tentacle_instructions(),
    )
    mcp.add_provider(InstalledMcpProvider(manager, resolve_session))
    mcp.add_transform(ToolSearch())

    async def resolve_owner(
        # Depends declares injection; FastMCP resolves it separately for each call.
        scope: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> User:
        return await scope.owner()

    oauth = FastMCP(OAUTH_NAMESPACE)
    mount_oauth(oauth, resolve_session, manager=manager, resolve_owner=resolve_owner)
    mcp.mount(oauth, namespace=OAUTH_NAMESPACE)

    @mcp.tool(
        name=LIST_MCP_TENTACLES,
        description="List configured MCP tentacles the current user can install.",
        annotations={"readOnlyHint": True},
    )
    async def list_tentacles(
        scope: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> list[McpTentacleInfo]:
        return manager.available()

    @mcp.tool(
        name=LIST_MCPS,
        description=(
            "List the current user's installed MCPs, including disabled ones, "
            "stored OAuth status, and available authorization flows. Does not poll providers."
        ),
        annotations={"readOnlyHint": True},
    )
    async def list_servers(
        owner: User = Depends(resolve_owner),  # noqa: B008
    ) -> list[McpServerSummary]:
        return [
            await manager.summary(owner, instance)
            for instance in await manager.list(user_id=owner.id)
        ]

    @mcp.tool(
        name=INSTALL_MCP,
        description=(
            "Install an MCP for the current user. For a configured tentacle, pass its "
            "id as tentacle_id and its URL from mcp_list_tentacles; omit auth. For a remote URL, "
            "choose none or oauth. Namespace is a unique local name without personal/. "
            "Installation enables the MCP; OAuth authorization is a separate step."
        ),
        annotations={"destructiveHint": False},
    )
    async def install(
        name: Annotated[
            str, Field(description="Human-readable display name for this installation.")
        ],
        namespace: Annotated[
            str,
            Field(
                description="Choose a unique local name: 1-64 characters, starting with a lowercase letter, then lowercase letters, digits, hyphens or underscores. Omit personal/; the returned namespace includes that prefix. Use the returned namespace for discovery and OAuth."
            ),
        ],
        url: Annotated[
            HttpsUrl,
            Field(
                description="MCP server's HTTPS endpoint. For a configured offering, copy url from mcp_list_tentacles. url is required even when tentacle_id is supplied."
            ),
        ],
        *,
        tentacle_id: Annotated[
            str | None,
            Field(
                description="For a configured offering, copy its id from mcp_list_tentacles. Omit for an arbitrary remote URL; this is not an installation id or namespace."
            ),
        ] = None,
        auth: Annotated[
            Literal["none", "oauth"] | None,
            Field(
                description="Omit for a configured offering so its authentication settings apply. For an arbitrary remote URL, choose none or oauth; authorization happens separately after installation."
            ),
        ] = None,
        user: User = Depends(resolve_owner),  # noqa: B008
    ) -> McpServerSummary:
        match auth:
            case "none":
                authentication = NoAuth()
            case "oauth":
                authentication = OAuth()
            case None:
                authentication = None
        try:
            instance = await manager.install(
                user_id=user.id,
                request=McpInstallRequest(
                    name=name,
                    namespace=namespace,
                    url=url,
                    tentacle_id=tentacle_id,
                    auth=authentication,
                ),
            )
        except (McpUnavailable, ValueError) as error:
            raise ToolError(str(error)) from error
        await notify_tools_changed()
        return await manager.summary(user, instance)

    @mcp.tool(
        name=ENABLE_MCP,
        description="Enable one of the current user's installed MCPs, keeping its saved authorization.",
        annotations={"destructiveHint": False, "idempotentHint": True},
    )
    async def enable(
        # OpenAI strict mode needs the standard format; UUID7 still validates values.
        mcp_id: Annotated[UUID7, WithJsonSchema({"type": "string", "format": "uuid"})],
        user: User = Depends(resolve_owner),  # noqa: B008
    ) -> McpServerSummary:
        try:
            instance = await manager.enable(user_id=user.id, mcp_id=mcp_id)
        except McpUnavailable as error:
            raise ToolError(str(error)) from error
        await notify_tools_changed()
        return await manager.summary(user, instance)

    @mcp.tool(
        name=DISABLE_MCP,
        description=(
            "Disable one of the current user's MCPs and close its cached client "
            "immediately. Keeps the installation and saved authorization."
        ),
        annotations={"destructiveHint": False, "idempotentHint": True},
    )
    async def disable(
        mcp_id: Annotated[UUID7, WithJsonSchema({"type": "string", "format": "uuid"})],
        user: User = Depends(resolve_owner),  # noqa: B008
    ) -> McpServerSummary:
        try:
            instance = await manager.disable(user_id=user.id, mcp_id=mcp_id)
        except McpUnavailable as error:
            raise ToolError(str(error)) from error
        await notify_tools_changed()
        return await manager.summary(user, instance)

    @mcp.tool(
        name=UNINSTALL_MCP,
        description=(
            "Remove one of the current user's MCP installations and its saved "
            "credentials, closing its cached client immediately. Does not revoke "
            "authorization at the provider."
        ),
        annotations={"destructiveHint": True},
    )
    async def uninstall(
        mcp_id: Annotated[UUID7, WithJsonSchema({"type": "string", "format": "uuid"})],
        scope: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> str:
        try:
            await manager.uninstall(user_id=scope.owner_id, mcp_id=mcp_id)
        except McpUnavailable as error:
            raise ToolError(str(error)) from error
        await notify_tools_changed()
        return "MCP uninstalled."

    @mcp.tool(
        name=LIST_MCP_TOOLS,
        description="Load tool schemas for one of the current user's installed MCPs.",
        annotations={"readOnlyHint": True},
    )
    async def list_tools(
        namespace: str,
        user: User = Depends(resolve_owner),  # noqa: B008
    ) -> McpToolCatalog:
        try:
            return await manager.catalog(user, namespace, refresh=True)
        except McpUnavailable as error:
            raise ToolError(str(error)) from error
        except (httpx2.HTTPError, MCPError, TimeoutError) as error:
            raise ToolError("MCP upstream request failed") from error

    return mcp


def octomate_mcp(
    resolve_session: Callable[[], Awaitable[OctomateSession]],
    thread_manager: ThreadManager,
    nerves: Nerves,
    *,
    bearers: KnownBearers | None = None,
    manager: McpManager,
    conversations: ConversationManager,
    skills: SkillManager,
) -> FastMCP:
    """Compose the gateway, history, and user-scoped MCP tools over one session resolver."""
    auth: AuthProvider | None = bearers
    if bearers is not None and bearers.auth is not None:
        issuer = bearers.auth.config.oauth_issuer_url
        if issuer is not None:
            auth = RemoteAuthProvider(
                token_verifier=bearers,
                authorization_servers=[issuer],
                base_url=issuer,
                resource_base_url=f"{str(issuer).rstrip('/')}/{OCTOMATE_SERVER_NAME}",
                scopes_supported=["mcp"],
            )
    mcp = FastMCP(
        name=OCTOMATE_SERVER_NAME,
        instructions=octomate_instructions(),
        auth=auth,
    )
    gateway = FastMCP(GATEWAY_NAMESPACE)
    mount_gateway(
        gateway, resolve_session, thread_manager, nerves, conversations=conversations
    )
    mcp.mount(gateway, namespace=GATEWAY_NAMESPACE)
    mcp.mount(projects_mcp(resolve_session), namespace="projects")
    history = FastMCP(HISTORY_NAMESPACE)
    mount_history(history, resolve_session, thread_manager)
    mcp.mount(history, namespace=HISTORY_NAMESPACE)
    todos = FastMCP("todos")
    mount_todos(todos, resolve_session)
    mcp.mount(todos)
    # Installed tools and management helpers already carry their served names.
    mcp.mount(tentacles_mcp(resolve_session, manager=manager))
    mcp.mount(skills_mcp(resolve_session, manager=skills))
    return mcp
