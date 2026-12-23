"""Instance health, profile, connected channels, and selectable projects."""

from typing import Annotated

from fastapi import APIRouter, Depends, Security
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from octomate.auth import current_user
from octomate.base import Octomate
from octomate.dependencies import application, user_manager
from octomate.managers.user import UserManager
from octomate.schemas.user import ProfileInfo, User, UserPreferences


class ChannelInfo(BaseModel):
    """One connected channel tentacle, as `GET /system/channels` lists it."""

    id: str = Field(description="The connected channel tentacle's id.")
    kind: str = Field(description="The tentacle class name — SlackTentacle, …")


system_router = APIRouter(prefix="/system")


@system_router.get(
    "/health",
    include_in_schema=False,
    dependencies=[Security(current_user, scopes=["api:read"])],
)
async def health() -> JSONResponse:
    return JSONResponse({"ok": True})


@system_router.get(
    "/channels", dependencies=[Security(current_user, scopes=["api:read"])]
)
async def list_channels(
    app: Annotated[Octomate, Depends(application)],
) -> list[ChannelInfo]:
    """List the channels connected to this instance."""
    return [
        ChannelInfo(id=channel_id, kind=type(tentacle).__name__)
        for channel_id, tentacle in app.channels.items()
    ]


@system_router.get("/profile")
async def profile(
    app: Annotated[Octomate, Depends(application)],
    user: Annotated[User, Security(current_user, scopes=["api:read"])],
) -> ProfileInfo:
    """The signed-in user, linked channel profiles, and OAuth MCP authorizations."""
    return await app.profile(user)


@system_router.get("/profile/preferences")
async def preferences(
    user: Annotated[User, Security(current_user, scopes=["api:read"])],
    users: Annotated[UserManager, Depends(user_manager)],
) -> UserPreferences:
    """Read the signed-in user's client preferences."""
    return await users.saved_preferences(user.id)


@system_router.put("/profile/preferences", status_code=204, response_model=None)
async def update_preferences(
    preferences: UserPreferences,
    user: Annotated[User, Security(current_user, scopes=["api:write"])],
    users: Annotated[UserManager, Depends(user_manager)],
) -> None:
    """Replace the signed-in user's preference backup. Send an empty object to clear it."""
    await users.update_preferences(user.id, preferences)
