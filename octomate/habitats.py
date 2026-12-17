"""Authorized habitat observations, independent of channel connections."""

import asyncio
from contextlib import suppress
from typing import Annotated, Self

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from octomate_protocol.config import HabitatType
from pydantic import UUID7, BaseModel, Field

from octomate.auth import current_user
from octomate.dependencies import habitat_managers
from octomate.dependencies import nerves as nervous_system
from octomate.events import HabitatEvent, HabitatFailedEvent, HabitatProgressEvent
from octomate.managers.habitat import HabitatError, HabitatManager
from octomate.nerve import HabitatTopic, Nerves
from octomate.schemas.habitat import HabitatScope
from octomate.schemas.user import User
from octomate.types.volumes import HabitatUsage

habitat_router = APIRouter(prefix="/api/habitats", tags=["habitats"])


class HabitatStatus(BaseModel):
    name: str
    type: HabitatType
    provider: HabitatUsage
    project_scoped: bool = Field(
        default=False,
        description="Selected at project creation and shared by its threads.",
    )
    device_access: bool = Field(
        default=False,
        description="The habitat grants access to additional host devices.",
    )
    project_name: str | None = Field(
        default=None, description="Project holding this runtime."
    )
    event: HabitatEvent | None = Field(
        description="Latest observation for this user; null before the first invocation or workspace connection."
    )

    @classmethod
    def of(cls, manager: HabitatManager, user_id: UUID7) -> Self:
        """Read without creating a residence, touching storage or starting a runtime."""
        residence = manager.residences.get(user_id)
        return cls(
            name=manager.name,
            type=manager.config.type,
            provider=manager.config.provider,
            project_scoped=manager.config.project_scoped,
            device_access=manager.config.device_access,
            project_name=manager.project_name,
            event=residence.status if residence is not None else None,
        )


@habitat_router.get("", response_model=list[HabitatStatus])
async def list_habitats(
    user: Annotated[User, Depends(current_user)],
    managers: Annotated[dict[str, HabitatManager], Depends(habitat_managers)],
    response: Response,
) -> list[HabitatStatus]:
    response.headers["Cache-Control"] = "no-store"
    return [
        HabitatStatus.of(item, user.id)
        for manager in managers.values()
        for item in (manager, *manager.runtimes.values())
        if item.project_id is None or user.id in item.residences
    ]


@habitat_router.delete("/{name}/runtime")
async def release_habitat(
    name: str,
    user: Annotated[User, Depends(current_user)],
    managers: Annotated[dict[str, HabitatManager], Depends(habitat_managers)],
) -> HabitatEvent:
    """Release this user's idle workspace or delete their hosted sandbox."""
    manager = managers.get(name.split("@", 1)[0])
    if manager is not None and manager.config.project_scoped:
        manager = next(
            (
                runtime
                for runtime in manager.runtimes.values()
                if runtime.name == name and user.id in runtime.residences
            ),
            None,
        )
    elif manager is not None and name != manager.name:
        manager = None
    if manager is None:
        raise HTTPException(404, "Habitat not found")
    if manager.config.type == HabitatType.native:
        raise HTTPException(409, "Native execution has no sandbox to release.")
    residence = manager.residence(HabitatScope(user_id=user.id))
    try:
        await manager.stop(residence, reason="release")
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
