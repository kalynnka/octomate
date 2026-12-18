"""Multiplex authorized thread activity without sending their message content."""

from __future__ import annotations

import asyncio
from time import monotonic
from typing import TYPE_CHECKING, Annotated

from fastapi import WebSocket, WebSocketDisconnect
from pydantic import UUID7, AwareDatetime, BaseModel, Field, ValidationError
from pydantic_ai.messages import (
    FunctionToolResultEvent,
    OutputToolResultEvent,
    PartEndEvent,
)
from starlette.websockets import WebSocketState

from octomate.events import (
    ActionBatchEvent,
    RunActivityChangedEvent,
    RunEndedEvent,
    WireEvent,
)
from octomate.managers.thread import ThreadManager
from octomate.nerve import ThreadTopic
from octomate.schemas.thread import ThreadKey
from octomate.tentacles.feelers.status import StatusNarrator

if TYPE_CHECKING:
    from octomate.base import Octomate
    from octomate.nerve import Nerve


class ActivityWatch(BaseModel):
    """Replace this socket's watched set; keys belong to its signed-in user."""

    thread_ids: list[UUID7] = Field(default_factory=list)
    thread_keys: list[str] = Field(default_factory=list)


class ActivityUpdate(BaseModel):
    """A bounded status projection, never thoughts, arguments, results or prompts."""

    key: str = Field(description="The client's id:UUID or key:thread-key identity.")
    event: Annotated[
        RunActivityChangedEvent | RunEndedEvent,
        Field(
            discriminator="event_kind",
            description="The canonical activity with its narrated line as "
            "`display_text`, or the end of what was running.",
        ),
    ]
    attention: bool = False
    started_at: AwareDatetime | None = Field(
        default=None,
        description="When the kick behind this status woke, for an elapsed "
        "timer; None when nothing runs or the thread's own reflex is not awake.",
    )

    @classmethod
    def from_event(
        cls,
        key: str,
        event: WireEvent,
        narrator: StatusNarrator,
        started_at: AwareDatetime | None = None,
    ) -> ActivityUpdate | None:
        text = narrator.narrate(event)
        if text is None:
            return None
        if not text:
            return cls(key=key, event=RunEndedEvent())
        return cls(
            key=key,
            event=RunActivityChangedEvent(
                activity=narrator.activity, display_text=text
            ),
            attention=isinstance(event, ActionBatchEvent),
            started_at=started_at,
        )


async def watch_activity(
    websocket: WebSocket,
    octomate: Octomate,
    nerve: Nerve,
    threads: ThreadManager,
    user_id: UUID7,
    channel_id: str,
) -> None:
    """Keep one socket while its authorized subscriptions change in place.

    Repeated activity is sent at most every 30 seconds to refresh the client's
    inactivity deadline. Changed states and terminal events are sent immediately.
    Each authorized watch starts with current runtime activity, then new events.
    Each reader is cancelled on removal or disconnect; no state outlives the socket.
    """
    watching: dict[str, asyncio.Task[None]] = {}
    sending = asyncio.Lock()

    async def send_activity(
        identity: str, key: ThreadKey, ready: asyncio.Event
    ) -> None:
        async with nerve.subscribe(ThreadTopic(key), backlog=4096) as impulses:
            active = octomate.active_reflexes.get(key)
            narrator = StatusNarrator()
            previous = ActivityUpdate(
                key=identity,
                event=RunActivityChangedEvent(
                    activity="working", display_text=narrator.say("working")
                )
                if active is not None
                else RunEndedEvent(),
                started_at=active.started_at if active is not None else None,
            )
            async with sending:
                await websocket.send_text(previous.model_dump_json(exclude_none=True))
            sent_at = monotonic()
            ready.set()
            async for impulse in impulses:
                if impulse.replay:
                    continue
                active = octomate.active_reflexes.get(key)
                update = ActivityUpdate.from_event(
                    identity,
                    impulse.event,
                    narrator,
                    active.started_at if active is not None else None,
                )
                heartbeat = isinstance(
                    impulse.event,
                    (PartEndEvent, FunctionToolResultEvent, OutputToolResultEvent),
                )
                if update is None and heartbeat:
                    update = previous
                if update is None:
                    continue
                if update == previous and monotonic() - sent_at < 30:
                    continue
                async with sending:
                    await websocket.send_text(update.model_dump_json(exclude_none=True))
                previous, sent_at = update, monotonic()
            await websocket.close(code=1013, reason="activity reader fell behind")

    async def replace_watches(request: ActivityWatch, tasks: asyncio.TaskGroup) -> None:
        wanted = {f"id:{id}" for id in request.thread_ids} | {
            f"key:{key}" for key in request.thread_keys
        }
        additions: dict[str, ThreadKey] = {}
        for thread_id in request.thread_ids:
            identity = f"id:{thread_id}"
            if identity in watching:
                continue
            thread = await threads.get(thread_id, with_messages=False, user_id=user_id)
            if thread is None:
                await websocket.close(code=1008, reason="no accessible thread")
                return
            if thread.status == "active":
                additions[identity] = thread.key
        keys = [key for key in request.thread_keys if f"key:{key}" not in watching]
        archived = await threads.archived_in_chat(
            channel_id, "thread", str(user_id), keys
        )
        for key in keys:
            if key in archived:
                continue
            additions[f"key:{key}"] = ThreadKey(
                channel_tentacle_id=channel_id,
                chat_type="thread",
                chat_id=str(user_id),
                channel_thread_id=key or None,
            )
        removed = [watching.pop(key) for key in list(watching) if key not in wanted]
        for task in removed:
            task.cancel()
        await asyncio.gather(*removed, return_exceptions=True)
        for identity, key in additions.items():
            ready = asyncio.Event()
            watching[identity] = tasks.create_task(send_activity(identity, key, ready))
            await ready.wait()

    await websocket.accept()
    try:
        async with asyncio.TaskGroup() as tasks:
            try:
                while True:
                    request = ActivityWatch.model_validate_json(
                        await websocket.receive_text()
                    )
                    await replace_watches(request, tasks)
                    if websocket.application_state == WebSocketState.DISCONNECTED:
                        break
            except ValidationError:
                await websocket.close(code=1008, reason="invalid activity subscription")
            except WebSocketDisconnect:
                pass
            finally:
                for task in watching.values():
                    task.cancel()
    except* (WebSocketDisconnect, OSError):
        pass
