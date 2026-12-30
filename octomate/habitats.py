"""Authorized habitat observations, independent of channel connections."""

import asyncio
from contextlib import suppress
from typing import Annotated

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from octomate_protocol.config import HabitatType
from pydantic import BaseModel, Field

from octomate.auth import current_user
from octomate.dependencies import habitat_manager
from octomate.dependencies import nerves as nervous_system
from octomate.events import HabitatEvent, HabitatFailedEvent, HabitatProgressEvent
from octomate.managers.habitat import HabitatError, HabitatManager
from octomate.nerve import HabitatTopic, Nerves
from octomate.schemas.habitat import HabitatScope
from octomate.schemas.user import User

habitat_router = APIRouter(prefix="/api/habitats", tags=["habitats"])

ALL_HABITAT_TYPES: tuple[HabitatType, ...] = ("native", "srt", "sbx")


class HabitatStatus(BaseModel):
    name: str
    type: HabitatType
    event: HabitatEvent | None = Field(
        description="Latest observation for this user; null before the first invocation or workspace connection."
    )
    configured: bool = Field(
        default=True,
        description="Whether this habitat is configured and enabled on this instance.",
    )


@habitat_router.get("", response_model=list[HabitatStatus])
async def list_habitats(
    user: Annotated[User, Depends(current_user)],
    habitats: Annotated[HabitatManager, Depends(habitat_manager)],
    response: Response,
) -> list[HabitatStatus]:
    response.headers["Cache-Control"] = "no-store"
    statuses = [
        HabitatStatus(
            name=pool.name,
            type=pool.type,
            event=(
                residence.status
                if (residence := pool.residences.get(user.id)) is not None
                else None
            ),
            configured=True,
        )
        for pool in habitats.pools.values()
    ]
    present_types = {pool.type for pool in habitats.pools.values()}
    for habitat_type in ALL_HABITAT_TYPES:
        if habitat_type not in present_types:
            statuses.append(
                HabitatStatus(
                    name=habitat_type,
                    type=habitat_type,
                    event=None,
                    configured=False,
                )
            )
    return statuses


@habitat_router.delete("/{name}/runtime")
async def release_habitat(
    name: str,
    user: Annotated[User, Depends(current_user)],
    habitats: Annotated[HabitatManager, Depends(habitat_manager)],
) -> HabitatEvent:
    """Release this user's idle workspace or delete their hosted sandbox."""
    pool = habitats.pools.get(name)
    if pool is None:
        raise HTTPException(404, "Habitat not found")
    if not pool.managed:
        raise HTTPException(409, "Native execution has no sandbox to release.")
    residence = pool.residence(HabitatScope(user_id=user.id))
    try:
        await pool.stop(residence, reason="release")
    except HabitatError as error:
        raise HTTPException(409, str(error)) from error
    return residence.status


@habitat_router.websocket("/live")
async def watch_habitats(
    websocket: WebSocket,
    user: Annotated[User, Depends(current_user)],
    nerves: Annotated[Nerves, Depends(nervous_system)],
) -> None:
    """Subscribe before accepting; the client then reads `/api/habitats`.

    Send plain lifecycle events without replay. The client folds events received
    during the snapshot read by sequence. Slow readers reconnect and read again;
    disconnecting has no effect on invocations or habitat references.
    """
    async with nerves.events.subscribe(HabitatTopic(user.id), backlog=256) as events:
        await websocket.accept()

        async def send() -> None:
            async for impulse in events:
                event = impulse.event
                if not isinstance(event, (HabitatProgressEvent, HabitatFailedEvent)):
                    continue
                await websocket.send_text(event.model_dump_json())
            await websocket.close(code=1013, reason="habitat reader fell behind")

        sending = asyncio.create_task(send())
        try:
            while (await websocket.receive())["type"] != "websocket.disconnect":
                pass
        finally:
            sending.cancel()
            with suppress(asyncio.CancelledError, WebSocketDisconnect):
                await sending
