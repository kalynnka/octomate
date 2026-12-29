"""Compose gateway, history and installed integrations on one MCP server."""

from __future__ import annotations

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
from pydantic import UUID7, Field, WithJsonSchema

from octomate.managers.artifacts import ArtifactManager
from octomate.managers.auth import AuthManager
from octomate.managers.conversation import ConversationManager
from octomate.managers.files import FileManager
from octomate.managers.gateway import OctomateSession
from octomate.managers.mcp import McpCatalogChanged, McpManager, McpUnavailable
from octomate.managers.project import ProjectManager
from octomate.managers.skills import SkillManager
from octomate.managers.thread import ThreadManager
from octomate.managers.user import UserManager
from octomate.managers.volumes import VolumeManager
from octomate.mcp.artifacts import artifacts_mcp
from octomate.mcp.base import OCTOMATE_MCP_PATH as OCTOMATE_MCP_PATH
from octomate.mcp.base import OCTOMATE_SERVER_NAME, REFRESH_MCP_CATALOG, KnownBearers
from octomate.mcp.dependencies import SessionResolver
from octomate.mcp.gateway import (
    gateway_instructions,
    gateway_mcp,
    handoff_instructions,
)
from octomate.mcp.history import (
    HISTORY_NAMESPACE,
    HISTORY_TOOL_NAMES,
    history_instructions,
    history_mcp,
)
from octomate.mcp.oauth import OAUTH_NAMESPACE, mount_oauth
from octomate.mcp.projects import project_instructions, projects_mcp
from octomate.mcp.proxy import SEARCH_MCP_TOOLS, InstalledMcpProvider, ToolSearch
from octomate.mcp.skills import skills_mcp
from octomate.nerve import Nerves
from octomate.schemas.mcp import (
    McpCatalogSummary,
    McpInstallRequest,
    McpServerSummary,
    McpTentacleInfo,
    McpToolCatalog,
    NoAuth,
    OAuth,
)
from octomate.schemas.user import User
from octomate.types.oauth import HttpsUrl

TENTACLES_SERVER_NAME = "tentacles"
LIST_MCP_TOOLS = "mcp_list_tools"
LIST_MCPS = "mcp_list_servers"
LIST_MCP_TENTACLES = "mcp_list_tentacles"
INSTALL_MCP = "mcp_install"
UNINSTALL_MCP = "mcp_uninstall"
ENABLE_MCP = "mcp_enable"
DISABLE_MCP = "mcp_disable"


def history_tool(name: str) -> str:
    """A history tool's namespaced MCP name."""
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
        f"Use `{SEARCH_MCP_TOOLS}` with a natural language `query`, a regex "
        "`pattern`, or both to filter by pattern before ranking by query. "
        "Search does not load tools. Use the callable name in your active tool list, "
        "including the installation prefix for proxied tools. "
        f"Use `{LIST_MCP_TOOLS}` to read an installation's upstream instructions "
        "and original definitions. Upstream names may lack the installation prefix. "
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
            gateway_instructions(),
            project_instructions(),
            handoff_instructions(),
            history_instructions(history_tool),
            tentacle_instructions(),
        ]
    )


def proxy_mcp(
    resolve_session: SessionResolver,
    *,
    manager: McpManager,
    users: UserManager,
) -> FastMCP:
    """Serve Octomate's installation management and authorization tools."""
    mcp = FastMCP(
        name=TENTACLES_SERVER_NAME,
        instructions=tentacle_instructions(),
    )

    async def resolve_owner(
        # Depends declares injection; FastMCP resolves it separately for each call.
        scope: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> User:
        return await scope.owner()

    oauth = FastMCP(OAUTH_NAMESPACE)
    mount_oauth(
        oauth,
        resolve_session,
        manager=manager,
        users=users,
        resolve_owner=resolve_owner,
    )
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
            "choose none or oauth. Namespace is a unique local name with an optional domain prefix. "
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
                description="Choose a unique name such as slack or work/slack. Each part is 1-64 characters, starting with a lowercase letter, then lowercase letters, digits, hyphens or underscores. No domain is added automatically. Use the returned namespace for discovery and OAuth."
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
        name=REFRESH_MCP_CATALOG,
        description=(
            "Refresh an installed MCP's default tool and UI resource catalogs and "
            "any client capability profiles already in use. Returns catalog availability and each refresh outcome. "
            "An upstream failure keeps a previously usable catalog."
        ),
        annotations={"destructiveHint": False},
    )
    async def refresh_catalog(
        namespace: str,
        user: User = Depends(resolve_owner),  # noqa: B008
    ) -> McpCatalogSummary:
        try:
            _, instance = await manager.resolve(user, namespace)
            return await manager.refresh_catalogs(user, instance.id)
        except (McpUnavailable, McpCatalogChanged) as error:
            raise ToolError(str(error)) from error

    @mcp.tool(
        name=LIST_MCP_TOOLS,
        description=(
            "Read an installation's upstream instructions and original tool schemas. "
            "Use the names in your active tool list when calling them."
        ),
        annotations={"readOnlyHint": True},
    )
    async def list_tools(
        namespace: str,
        user: User = Depends(resolve_owner),  # noqa: B008
    ) -> McpToolCatalog:
        try:
            return await manager.catalog(user, namespace)
        except McpUnavailable as error:
            raise ToolError(str(error)) from error
        except (httpx2.HTTPError, MCPError, TimeoutError) as error:
            raise ToolError("MCP upstream request failed") from error

    return mcp


def octomate_mcp(
    resolve_session: SessionResolver,
    thread_manager: ThreadManager,
    nerves: Nerves,
    *,
    artifacts: ArtifactManager,
    conversations: ConversationManager,
    files: FileManager,
    manager: McpManager,
    projects: ProjectManager,
    skills: SkillManager,
    users: UserManager,
    volumes: VolumeManager,
    auth: AuthManager | None = None,
    bearers: KnownBearers | None = None,
) -> FastMCP:
    """Expose internal Octomate tools and owned MCP installations through one gateway."""
    provider: AuthProvider | None = bearers
    if bearers is not None and auth is not None:
        issuer = auth.config.oauth_issuer_url
        if issuer is not None:
            provider = RemoteAuthProvider(
                token_verifier=bearers,
                authorization_servers=[issuer],
                base_url=issuer,
                scopes_supported=["mcp"],
            )
    mcp = FastMCP(
        name=OCTOMATE_SERVER_NAME,
        instructions=octomate_instructions(),
        auth=provider,
    )
    mcp.provider_error_strategy = "raise"
    mcp.mount(
        gateway_mcp(
            resolve_session, thread_manager, nerves, conversations=conversations
        ),
    )
    mcp.mount(projects_mcp(resolve_session, projects=projects, volumes=volumes))
    mcp.mount(history_mcp(resolve_session, thread_manager))
    mcp.mount(proxy_mcp(resolve_session, manager=manager, users=users))
    mcp.mount(skills_mcp(resolve_session, manager=skills))
    mcp.mount(artifacts_mcp(resolve_session, manager=artifacts, files=files))
    mcp.add_provider(InstalledMcpProvider(manager, resolve_session))
    mcp.add_transform(ToolSearch())
    return mcp
