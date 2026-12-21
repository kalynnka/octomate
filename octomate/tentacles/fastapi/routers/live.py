"""Live WebSocket subscriptions for user updates, thread activity, and run streams."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Security, WebSocket
from pydantic import UUID7

from octomate.auth import current_user
from octomate.dependencies import thread_manager
from octomate.managers.thread import ThreadManager
from octomate.nerve import ThreadTopic, UserTopic
from octomate.schemas.thread import ThreadKey
from octomate.schemas.user import User
from octomate.tentacles.fastapi.activity import watch_activity
from octomate.tentacles.fastapi.base import (
    FastapiSiphon,
    FastapiTentacle,
    ReplayMode,
)


def build_live_router(channel: FastapiTentacle) -> APIRouter:
    """Build live WebSocket subscriptions with the same read permission as HTTP reads."""
    siphon = channel.siphon
    if not isinstance(siphon, FastapiSiphon):
        raise TypeError("FastAPI live routes require a FastapiSiphon")
    router = APIRouter(prefix="/live")

    @router.websocket("/activity")
    async def live_activity(
        websocket: WebSocket,
        user: Annotated[User, Security(current_user, scopes=["api:read"])],
        threads: Annotated[ThreadManager, Depends(thread_manager)],
    ) -> None:
        await watch_activity(
            websocket, channel.octomate, channel.nerve, threads, user.id, channel.id
        )

    @router.websocket("/user")
    async def watch_user(
        websocket: WebSocket,
        user: Annotated[User, Security(current_user, scopes=["api:read"])],
    ) -> None:
        """Subscribe to the authenticated user's topic, without replay.

        The subscription precedes acceptance. Read the thread list after the
        handshake, then apply the events received while that read was pending.
        """
        await siphon.watch(websocket, UserTopic(user.id))

    @router.websocket("")
    async def watch_thread(
        websocket: WebSocket,
        user: Annotated[User, Security(current_user, scopes=["api:read"])],
        threads: Annotated[ThreadManager, Depends(thread_manager)],
        thread_id: Annotated[
            UUID7 | None,
            Query(description="A thread the user owns, by row id — any channel's."),
        ] = None,
        thread_key: Annotated[
            str | None,
            Query(
                description="A Trunkline directive key can be watched before the "
                "first directive creates a thread. An empty key receives command "
                "responses before any thread exists."
            ),
        ] = None,
        replay: Annotated[
            ReplayMode,
            Query(
                description="Replay events since the last completed run before "
                "streaming live events. Use true for individual events, batch "
                "for one JSON array, or false for live events only."
            ),
        ] = "false",
    ) -> None:
        """The thread's events as they happen, for as long as the socket is open:
        what a directive, a batch answer or a thread operation sets going, and
        the kick's `reflex_asleep` last. The thread is named by `thread_id` or by
        `thread_key`, one of the two; a socket naming neither, or both, is
        closed with 1008.

        The subscription precedes acceptance. To show a thread, open the socket
        with `replay` and read the thread after the handshake: a run that ended
        before the socket opened is in that read, and one still going is on the
        socket from its start."""
        if thread_id is not None and thread_key is None:
            thread = await threads.get(thread_id, with_messages=False, user_id=user.id)
            if thread is None:
                await websocket.close(code=1008, reason=f"no thread {thread_id}")
                return
            key = thread.key
        elif thread_key is not None and thread_id is None:
            # The key a directive from this user files the thread under.
            key = ThreadKey(
                channel_tentacle_id=channel.id,
                chat_type="thread",
                chat_id=str(user.id),
                channel_thread_id=thread_key or None,
            )
            thread = await threads.get(key, with_messages=False)
        else:
            await websocket.close(
                code=1008, reason="Name the thread by its id or by its key, not both"
            )
            return
        if thread is not None and thread.owner_id != user.id:
            await websocket.close(
                code=1008, reason="Only the thread owner may read execution details"
            )
            return
        if thread is not None and thread.status == "archived":
            await websocket.close(code=1008, reason="Thread is archived")
            return
        await siphon.watch(websocket, ThreadTopic(key), replay=replay)

    return router
