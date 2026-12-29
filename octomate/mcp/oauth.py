"""Link the current channel profile and authorize the user's installed MCPs.

Authorization links and device codes go to the user's direct messages.
The model receives status only; device flows finish through `confirm`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastmcp import FastMCP
from fastmcp.dependencies import Depends
from fastmcp.exceptions import ToolError
from pydantic import Field

from octomate.events import (
    LinkProfileAuthorizationEvent,
    OAuthAuthorizationEvent,
    OAuthDeviceAuthorizationEvent,
)
from octomate.managers.gateway import OctomateSession
from octomate.managers.mcp import McpManager, McpUnavailable
from octomate.managers.user import (
    InvalidLinkProfile,
    LinkProfileUnavailable,
    ProfileAlreadyLinked,
    UserManager,
)
from octomate.mcp.base import REFRESH_MCP_CATALOG
from octomate.schemas.mcp import (
    McpAuthorizationStatus,
    McpBrowserAuthorizationPending,
    McpDeviceAuthorizationPending,
    OAuthMcp,
)
from octomate.schemas.oauth import (
    AuthorizationLink,
)
from octomate.schemas.user import User
from octomate.types.oauth import OAuthFlowKind

# The family's namespace on the server, and its tools' served names under it.
OAUTH_NAMESPACE = "oauth"
CONNECT_TOOL = f"{OAUTH_NAMESPACE}_connect"
CONFIRM_TOOL = f"{OAUTH_NAMESPACE}_confirm"
LINK_PROFILE_TOOL = f"{OAUTH_NAMESPACE}_link_profile"

ProviderId = Annotated[str, Field(description="The user's installed MCP namespace.")]


def mount_oauth(
    mcp: FastMCP,
    resolve_session: Callable[[], Awaitable[OctomateSession]],
    manager: McpManager,
    *,
    users: UserManager,
    resolve_owner: Callable[[], Awaitable[User]],
) -> None:
    """Link profiles and authorize MCPs for the person driving the current turn."""

    async def personal(provider: str, user: User) -> OAuthMcp:
        try:
            return await manager.authorizable(user_id=user.id, namespace=provider)
        except McpUnavailable as error:
            raise ToolError("This OAuth MCP is unavailable") from error

    @mcp.tool(
        name="connect",
        description=(
            "Send this user a link that authorizes their own account with a "
            "provider identified by its installed MCP namespace. The link, and a code where the provider asks "
            "for one, go to their direct messages, never to the conversation, and "
            "are not returned here."
        ),
    )
    async def connect(
        provider: ProviderId,
        # Depends declares injection; FastMCP resolves it separately for each call.
        session: OctomateSession = Depends(resolve_session),  # noqa: B008
        user: User = Depends(resolve_owner),  # noqa: B008
        *,
        flow: OAuthFlowKind | None = None,
    ) -> str:
        profile = session.user_profile
        address = session.conversation_address
        channel = (
            session.channels.get(address.channel_tentacle_id)
            if address is not None
            else None
        )
        if address is None or channel is None:
            raise ToolError(
                "The link goes to the person's direct messages on the channel "
                "this turn is on, and this call has no turn on a channel."
            )
        instance = await personal(provider, user)
        try:
            authorization = await manager.connect(
                user, instance.id, profile=profile, flow=flow
            )
        except McpUnavailable as error:
            raise ToolError(str(error)) from error
        label = instance.name
        # The authorization goes to the channel as an event of its own, for the
        # channel to present — never through this return value, which the model
        # reads and could repeat into a reply.
        if isinstance(authorization, AuthorizationLink):
            event = OAuthAuthorizationEvent(
                connector_id=provider,
                label=label,
                authorization_uri=str(authorization.authorization_uri),
            )
            sent = "The authorization link is on its way"
        else:
            event = OAuthDeviceAuthorizationEvent(
                connector_id=provider,
                label=label,
                authorization_uri=str(
                    authorization.verification_uri_complete
                    or authorization.verification_uri
                ),
                user_code=authorization.user_code.get_secret_value(),
            )
            sent = "The authorization link and code are on their way"
        # Settled here, so the link is heard only where the channel will show it.
        private = await channel.feelers.oauth.deliver_to(address)
        await session.publish(private, event, private=True)
        return f"{sent} to this user's direct messages."

    @mcp.tool(
        name="confirm",
        description="Check authorization for a user's installed MCP namespace, polling when required.",
    )
    async def confirm(
        provider: ProviderId,
        session: OctomateSession = Depends(resolve_session),  # noqa: B008
        user: User = Depends(resolve_owner),  # noqa: B008
    ) -> str:
        profile = session.user_profile
        instance = await personal(provider, user)
        status = await manager.confirm(user, instance.id, profile=profile)
        match status:
            case McpAuthorizationStatus(status="active"):
                return (
                    f"Authorization for {provider} is active. Check the current tool catalog. "
                    f"If it is stale, call `{REFRESH_MCP_CATALOG}` with `namespace={provider!r}`."
                )
            case McpDeviceAuthorizationPending(retry_after_seconds=delay):
                return f"{provider} is waiting for approval; confirm again in {delay} seconds."
            case McpBrowserAuthorizationPending():
                return f"{provider} is waiting for approval in the browser. Confirm after approval."
            case _:
                return f"{provider} needs authorization. Call `{CONNECT_TOOL}` with `{provider}`."

    @mcp.tool(
        name="link_profile",
        description=(
            "Request authorization from the Octomate host to link the channel profile "
            "driving this turn to the signed-in user's account. The host authorization "
            "card is sent privately through the channel. Use this when the "
            "user asks to link their current channel profile. The profile and "
            "destination come from the current turn, never tool arguments; the "
            "link goes to that user's direct messages and is not returned here. "
            "Trunkline already uses the signed-in Octomate identity and cannot link profiles."
        ),
    )
    async def link_profile(
        session: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> str:
        # The FastAPI channel's routers import Octomate, which mounts this MCP module.
        from octomate.tentacles.fastapi.base import FastapiTentacle

        profile = session.user_profile
        address = session.conversation_address
        channel = (
            session.channels.get(address.channel_tentacle_id)
            if address is not None
            else None
        )
        if isinstance(channel, FastapiTentacle):
            raise ToolError(
                "Trunkline already uses your signed-in Octomate identity; "
                "profile linking is not needed."
            )
        if address is None or channel is None:
            raise ToolError(
                "Linking a profile requires a turn from a user on a channel."
            )
        if (
            profile.channel_tentacle_id != address.channel_tentacle_id
            or profile.channel_user_id != address.user_id
        ):
            raise ToolError(
                "The current channel profile does not match the user who drove this turn."
            )
        try:
            private_address = await channel.feelers.oauth.deliver_to(address)
        except RuntimeError as error:
            raise ToolError(
                "This channel has no private surface for a profile link."
            ) from error
        try:
            authorization = await users.start_link_profile(profile)
        except (
            InvalidLinkProfile,
            ProfileAlreadyLinked,
            LinkProfileUnavailable,
        ) as error:
            raise ToolError(str(error)) from error
        message_id = await channel.feelers.oauth.present(
            private_address,
            LinkProfileAuthorizationEvent(
                host=channel.octomate.title,
                authorization=authorization,
            ),
        )
        if message_id is None:
            raise ToolError("The channel could not deliver the private profile link.")
        return "The profile link was sent privately to this user."
