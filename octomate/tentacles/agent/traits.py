"""Optional concrete mixin traits composed onto `AgentTentacle` subclasses."""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import AsyncGenerator
from contextlib import aclosing, asynccontextmanager
from functools import cached_property
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
from anyio.abc import ObjectSendStream
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
    WebSocketException,
)
from fastapi.responses import JSONResponse, Response
from octomate_protocol.stream import (
    STREAM_PROTOCOL,
    StreamHello,
    TranscriptKept,
    TranscriptOffsets,
    client_message_adapter,
)
from pydantic import UUID7, ValidationError
from pydantic_ai.agent.abstract import RunOutputDataT
from pydantic_ai.tools import DeferredToolRequests
from starlette.datastructures import Headers
from uuid_utils.compat import uuid7

from octomate.events import ActionBatchAnsweredEvent, ActionBatchEvent
from octomate.managers.conversation import ConversationNotFound
from octomate.managers.files import FileOffsetConflict
from octomate.nerve import Impulse, Nerves
from octomate.schemas.auth import ApiKey
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.mcp import NativeAppCall
from octomate.schemas.runs import ExternalAgentRun
from octomate.schemas.thread import ThreadKey
from octomate.schemas.user import UserProfile
from octomate.tentacles.deferred import (
    DeferredSuspender,
    InterjectionSink,
)
from octomate.tentacles.stream import ReactStreamEvent
from octomate.types.json import JsonObject
from octomate.utils import complete_on_cancel

if TYPE_CHECKING:
    from octomate.managers.conversation import ConversationManager
    from octomate.managers.deferred import DeferredActionManager
    from octomate.managers.files import FileManager
    from octomate.managers.habitat import HabitatManager
    from octomate.managers.invocation import Invocation
    from octomate.managers.project import ProjectManager
    from octomate.managers.thread import ThreadManager
    from octomate.signals import DeferredActionBatchResponse


class DrivingTrait:
    """External runtime driving, live deferral waiting, and detached run collection.

    Composed onto agent tentacles that drive an external SDK runtime whose turns
    stay open while awaiting human approvals/questions or observer detachment.
    """

    id: str
    deferred_actions: DeferredActionManager

    @cached_property
    def pendings(self) -> dict[UUID7, asyncio.Future[DeferredActionBatchResponse]]:
        """In-flight human deferral waiters keyed by deferred action batch id."""
        return {}

    @cached_property
    def driven_sessions(self) -> Counter[str]:
        """Live runs holding each external runtime session on this agent."""
        return Counter()

    @cached_property
    def run_tasks(self) -> set[asyncio.Task[None]]:
        """Collectors registered by agent harnesses that opt into `observe_run`.

        Created on first access. Participating harnesses drain these tasks
        during shutdown; other harnesses do not need this registry.
        """
        return set()

    @asynccontextmanager
    async def driving(self, session_id: str) -> AsyncGenerator[None]:
        """Count a driven runtime session through cleanup, interruption, or cancel."""
        self.driven_sessions[session_id] += 1
        try:
            yield
        finally:
            self.driven_sessions[session_id] -= 1
            if self.driven_sessions[session_id] == 0:
                del self.driven_sessions[session_id]

    async def await_human(
        self,
        requests: DeferredToolRequests,
        *,
        suspender: DeferredSuspender | None,
        sink: InterjectionSink,
        approval_timeout: float | None,
    ) -> tuple[ActionBatchEvent, DeferredActionBatchResponse | None]:
        """Pause a live run on human input and return `(batch, response)`.

        Registers the waiter before presenting cards so an immediate reply
        cannot miss it. Returns `(batch, None)` when the wait times out and
        marks the batch expired so the caller can deny and unblock the run.
        """
        if suspender is None:
            raise RuntimeError(
                f"{self.id} approval mid-turn needs a suspender to pause on"
            )
        batch_id: UUID7 = uuid7()
        future: asyncio.Future[DeferredActionBatchResponse] = (
            asyncio.get_running_loop().create_future()
        )
        self.pendings[batch_id] = future
        batch: ActionBatchEvent | None = None
        try:
            batch = await suspender.pause(requests, batch_id=batch_id)
            sink.put_nowait(batch)
            response = await asyncio.wait_for(asyncio.shield(future), approval_timeout)
        except TimeoutError:
            if batch is None:
                raise
            await complete_on_cancel(
                self.deferred_actions.mark_batch(batch_id, "expired")
            )
            return batch, None
        except asyncio.CancelledError:
            if batch is not None:
                await complete_on_cancel(
                    self.deferred_actions.mark_batch(batch_id, "expired")
                )
            raise
        finally:
            self.pendings.pop(batch_id, None)
        await self.deferred_actions.resolve_batch(response)
        sink.put_nowait(ActionBatchAnsweredEvent.of(response))
        return batch, response

    async def observe_run(
        self, events: AsyncGenerator[ReactStreamEvent[RunOutputDataT], None]
    ) -> AsyncGenerator[ReactStreamEvent[RunOutputDataT], None]:
        """Collect a run to completion even when its observer closes or cancels.

        Agent harnesses opt in by wrapping their event generators with this
        method and draining `run_tasks` during shutdown. Inheriting it alone
        does not change a harness's lifecycle.

        Joining before leaving keeps the caller's gateway and other enclosing
        resources available to the agent until its final notifications are recorded.
        """
        send, receive = anyio.create_memory_object_stream[
            ReactStreamEvent[RunOutputDataT]
        ](100)
        errors: list[Exception | asyncio.CancelledError] = []

        async def collect() -> None:
            try:
                async with aclosing(events):
                    async for event in events:
                        try:
                            await send.send(event)
                        except anyio.BrokenResourceError:
                            # Only the observer is gone; keep ingesting the run.
                            pass
            except (Exception, asyncio.CancelledError) as error:
                errors.append(error)
            finally:
                send.close()

        task = asyncio.create_task(collect())
        self.run_tasks.add(task)
        try:
            async with receive:
                async for event in receive:
                    yield event
            if errors:
                raise errors.pop()
        finally:
            receive.close()
            try:
                await complete_on_cancel(task)
            finally:
                self.run_tasks.discard(task)
                for error in errors:
                    logging.getLogger(type(self).__module__).error(
                        "Agent %s run failed after observer detached",
                        self.id,
                        exc_info=error,
                    )


class NativeTrait:
    """External CLI hook, transcript upload, and native session observation surface.

    Composed onto agent tentacles whose upstream CLI can run outside Octomate
    and report back via `/hooks/{id}` and `/hooks/{id}/transcripts`.
    """

    id: str
    nerves: Nerves
    habitats: dict[str, HabitatManager]
    projects: ProjectManager
    threads: ThreadManager
    files: FileManager
    conversations: ConversationManager

    def native_routers(self) -> tuple[APIRouter, ...]:
        routers: list[APIRouter] = []
        if self.hook_router.routes:
            routers.append(self.hook_router)
        routers.append(self.transcript_router)
        return tuple(routers)

    @cached_property
    def native_sessions(self) -> Counter[str]:
        """Accepted native transcript streams currently attached to this agent."""
        return Counter()

    @asynccontextmanager
    async def observing(self, session_id: str) -> AsyncGenerator[None]:
        """Count an accepted native stream from handshake through stream cleanup."""
        self.native_sessions[session_id] += 1
        try:
            yield
        finally:
            self.native_sessions[session_id] -= 1
            if self.native_sessions[session_id] == 0:
                del self.native_sessions[session_id]

    async def authorize_native_session(
        self, session_id: str, sender: UserProfile, *, cwd: str = ""
    ) -> None:
        """Authorize native hooks and streams before they alter session state."""
        if sender.user_id is None:
            raise HTTPException(403, "Native sessions require a registered owner")
        project = (
            await self.projects.resolve(sender.user_id, Path(cwd)) if cwd else None
        )
        try:
            await self.threads.ensure(
                ThreadKey(
                    channel_tentacle_id=self.id,
                    chat_type="thread",
                    chat_id=session_id,
                ),
                project=project,
                native=True,
                owner_id=sender.user_id,
            )
        except PermissionError:
            raise HTTPException(403, "Native session belongs to another user") from None

    @cached_property
    def hook_router(self) -> APIRouter:
        """Harness-specific hook routes; empty when a native agent mounts none."""
        return APIRouter(tags=[self.id])

    async def stream_session(self, websocket: WebSocket, sender: UserProfile) -> None:
        """Validate a remote tail's handshake and attach it as an external session.

        `sender` is the verified bearer's profile resolved at the handshake,
        whose ledger this stream writes.
        """
        await websocket.accept()
        try:
            hello = client_message_adapter.validate_json(await websocket.receive_text())
        except ValidationError:
            await websocket.close(code=1008, reason="expected a hello message")
            return
        except WebSocketDisconnect:
            return
        if not isinstance(hello, StreamHello):
            await websocket.close(code=1008, reason="expected a hello message")
            return
        if hello.protocol != STREAM_PROTOCOL:
            await websocket.close(
                code=1008,
                reason=f"protocol {hello.protocol} unsupported; server speaks "
                f"{STREAM_PROTOCOL}",
            )
            return
        address = ChannelAddress(
            channel_tentacle_id=self.id,
            chat_type="thread",
            chat_id=hello.session_id,
            user_id=sender.channel_user_id,
        )
        client = websocket.client
        local_client = client is not None and client.host in {"127.0.0.1", "::1"}
        try:
            await self.authorize_native_session(
                hello.session_id, sender, cwd=hello.cwd if local_client else ""
            )
        except HTTPException as error:
            await websocket.close(code=1008, reason=str(error.detail))
            return
        try:
            async with (
                self.observing(hello.session_id),
                self.nerves.events.publish(address) as impulses,
            ):
                await self.stream_attached(websocket, hello, sender, address, impulses)
        except WebSocketDisconnect:
            pass
        except WebSocketException as error:
            await websocket.close(code=error.code, reason=error.reason)
        except Exception:
            logging.getLogger(type(self).__module__).exception(
                "session %s: transcript sync failed", hello.session_id
            )
            await websocket.close(code=1011, reason="transcript sync failed")

    async def stream_attached(
        self,
        websocket: WebSocket,
        hello: StreamHello,
        sender: UserProfile,
        address: ChannelAddress,
        impulses: ObjectSendStream[Impulse],
    ) -> None:
        """Consume framed stream messages after the handshake and authorization succeed."""
        raise NotImplementedError(f"{self.id} does not accept native streams")

    @cached_property
    def transcript_router(self) -> APIRouter:
        """Transcript transfers bound to this agent's conversations and storage."""
        # Hook dependencies import the application, which imports the agent package.
        from octomate.tentacles.hooks import verify_hook_key

        router = APIRouter(prefix=f"/hooks/{self.id}/transcripts", tags=[self.id])

        async def active_conversation(
            conversation_id: UUID7,
            # FastAPI binds these router-local dependencies when registering the routes.
            key: ApiKey = Depends(verify_hook_key),  # noqa: B008
        ) -> Conversation:
            if not any(
                manager.residenced(key.user_id, conversation_id)
                for manager in self.habitats.values()
            ):
                raise HTTPException(
                    404, "No active habitat invocation on that conversation"
                )
            conversation = await self.conversations.get(
                conversation_id, with_runs=False
            )
            if conversation.agent_tentacle_id != self.id:
                raise HTTPException(404, "Conversation belongs to another agent")
            return conversation

        @router.get("/{conversation_id}", response_class=Response)
        async def download_transcript(
            conversation_id: UUID7,
            key: ApiKey = Depends(verify_hook_key),  # noqa: B008
        ) -> Response:
            """Serve the authenticated owner's retained JSONL for this conversation."""
            try:
                conversation = await self.conversations.get(
                    conversation_id, with_runs=False
                )
                if (
                    conversation.agent_tentacle_id != self.id
                    or conversation.transcript_file_id is None
                ):
                    raise HTTPException(404, "No such transcript")
                data = await self.files.read(
                    conversation.transcript_file_id, owner_id=key.user_id
                )
            except (ConversationNotFound, FileNotFoundError):
                raise HTTPException(404, "No such transcript") from None
            return Response(data, media_type="application/jsonl")

        @router.post("/{conversation_id}/offsets")
        async def transcript_offsets(
            subagent_ids: list[str],
            conversation: Conversation = Depends(active_conversation),  # noqa: B008
            key: ApiKey = Depends(verify_hook_key),  # noqa: B008
        ) -> TranscriptOffsets:
            """Where each of the conversation's transcripts resumes. A subagent named
            for the first time gets its conversation here, and starts at zero."""
            offsets = await self.conversations.transcript_offsets(
                conversation, owner_id=key.user_id, provider=self.files.provider
            )
            async with asyncio.TaskGroup() as tasks:
                children = {
                    name: tasks.create_task(
                        self.conversations.ensure(
                            conversation.thread_id,
                            agent_tentacle_id=self.id,
                            subagent_id=name,
                            parent_conversation_id=conversation.id,
                            with_runs=False,
                        )
                    )
                    for name in set(subagent_ids).difference(offsets.subagents.values())
                }
            for name, child in children.items():
                offsets.subagents[child.result().id] = name
                offsets.offsets[child.result().id] = 0
            return offsets

        @router.post(
            "/{conversation_id}",
            response_model=TranscriptKept,
            responses={409: {"model": TranscriptKept}},
        )
        async def upload_transcript(
            offset: int,
            transcript_id: UUID7,
            request: Request,
            conversation: Conversation = Depends(active_conversation),  # noqa: B008
            key: ApiKey = Depends(verify_hook_key),  # noqa: B008
        ) -> TranscriptKept | JSONResponse:
            """Append complete transcript lines for the owner's active habitat invocation.

            `transcript_id` names the conversation whose file this is: the invocation's
            own, or one of its subagents'. The bytes must continue from `offset`, and
            the harness's transcript contents are stored unchanged.
            """
            if transcript_id != conversation.id:
                children = await self.conversations.subagents(conversation.id)
                child = next(
                    (
                        child
                        for child in children
                        if child.id == transcript_id
                        and child.agent_tentacle_id == self.id
                    ),
                    None,
                )
                if child is None:
                    raise HTTPException(404, "No such subagent transcript")
                conversation = child
            data = await request.body()
            if not data.endswith(b"\n"):
                raise HTTPException(422, "A transcript upload ends at a line break")
            try:
                stored = await self.conversations.store_transcript(
                    UploadFile(
                        BytesIO(data),
                        filename=f"{conversation.external_id or conversation.id}.jsonl",
                        headers=Headers({"content-type": "application/jsonl"}),
                    ),
                    offset,
                    conversation=conversation,
                    owner_id=key.user_id,
                )
            except FileOffsetConflict as error:
                return JSONResponse(
                    TranscriptKept(size=error.size).model_dump(), status_code=409
                )
            return TranscriptKept(size=stored.size)

        return router

    def extract_mcp_app_call_identity(self, meta: JsonObject) -> NativeAppCall | None:
        """Identify a native MCP App call when the harness supplies a stable identity."""
        return None


class TranscriptTrait(ABC):
    """Native transcript inspection and import into a driven session."""

    @abstractmethod
    async def read_fork_transcript(
        self, source: Conversation, *, owner_id: UUID7
    ) -> tuple[bytes, ExternalAgentRun]:
        """An owner's uploaded native history up to its latest whole turn, and that
        turn — what a fork of it carries."""

    @abstractmethod
    async def fork_transcript(
        self, source: Conversation, invocation: Invocation
    ) -> Conversation:
        """Import native history into the destination invocation's empty session."""
