"""Instance health, profile, connected channels, and selectable projects."""

from typing import Annotated

from fastapi import APIRouter, Depends, Security
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from octomate.auth import current_user
from octomate.base import Octomate
from octomate.dependencies import application
from octomate.schemas.user import ProfileInfo, User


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
