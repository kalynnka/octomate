"""The shared lifecycle of a native turn published from a transcript."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

from anyio.abc import ObjectSendStream
from pydantic import UUID7, ValidationError
from pydantic_ai import AgentRunResult, AgentRunResultEvent
from pydantic_ai.messages import (
    EnqueuedMessagesEvent,
    ModelMessage,
    ModelRequest,
    TextContent,
    UserPromptPart,
)

from octomate.events import (
    AgentMessageEvent,
    ArtifactAvailableEvent,
    RunEndedEvent,
    SystemMessageEvent,
    to_wire,
)
from octomate.managers.conversation import ConversationManager
from octomate.managers.files import FileManager
from octomate.managers.thread import ThreadManager
from octomate.managers.user import UserManager
from octomate.nerve import Impulse
from octomate.schemas.annotations import MessageAnnotations
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.files import InlineAttachment
from octomate.schemas.mcp import McpAppResultMeta
from octomate.schemas.runs import ExternalAgentRun
from octomate.schemas.segments import FileSegment, StoredFileData, TextSegment
from octomate.schemas.user import UserProfile
from octomate.signals import NativeAwakeSignal
from octomate.tentacles.locks import SessionLocks
from octomate.tentacles.stream import ReactStreamEvent
from octomate.types.json import JsonObject, JsonValue
from octomate.types.threads import ChannelActorKind


@dataclass
class TranscriptState:
    """The authenticated upload and its position in the root transcript."""

    session_id: str
    transcript_path: Path
    stop_event: asyncio.Event
    sender: UserProfile
    address: ChannelAddress
    impulses: ObjectSendStream[Impulse]
    conversation: Conversation | None = None
    recorded: set[str] = field(default_factory=set)
    catchup_end: int = 0
    offset: int = 0
    once: bool = False
    replay_dirty: bool = False

    @property
    def replay(self) -> bool:
        return self.once or (0 < self.offset <= self.catchup_end)

    async def flush_replay(self, threads: ThreadManager) -> None:
        """Publish one summary refresh if quiet catch-up persisted new rows."""
        if not self.replay_dirty:
            return
        self.replay_dirty = False
        await threads.publish_replay_summary(self.address)

    @property
    def awake_signal(self) -> NativeAwakeSignal:
        if self.conversation is None:
            raise ValueError("an attached run requires its conversation")
        return NativeAwakeSignal(
            agent_id=self.address.channel_tentacle_id,
            conversation_id=self.conversation.id,
            address=self.address,
            user_profile=self.sender,
        )

    async def next_turn(
        self,
        source: AsyncGenerator[ReactStreamEvent[str]],
        *,
        threads: ThreadManager | None = None,
    ) -> AsyncGenerator[ReactStreamEvent[str]] | None:
        """Publish replay directly and return one live turn, or None at EOF."""

        async def turn_events(
            first: ReactStreamEvent[str],
        ) -> AsyncGenerator[ReactStreamEvent[str]]:
            yield first
            async for event in source:
                yield event
                if isinstance(event, RunEndedEvent):
                    return

        async for event in source:
            if self.once:
                continue
            if self.replay or isinstance(event, RunEndedEvent):
                if (wire := to_wire(event)) is not None:
                    await self.impulses.send(
                        Impulse(wire, self.address, replay=self.replay)
                    )
                continue
            if threads is not None:
                await self.flush_replay(threads)
            return turn_events(event)
        return None


@dataclass
class NativeRun:
    """One transcript turn's live events and prompt bindings.

    Tailers supply native boundaries, source message identities, and their own
    accumulator's message list. This owner rejects committed or driven turns,
    records prompts in that list, and returns a result only after the caller
    commits the run. Subagent transcripts do not publish on this surface.
    """

    run_id: str
    state: TranscriptState
    files: FileManager
    threads: ThreadManager
    locks: SessionLocks
    address: ChannelAddress
    sender: UserProfile
    messages: list[ModelMessage]
    recorded: set[str]
    # Keep the actual requests: list positions can change while folding.
    prompts: dict[UUID7, ModelRequest] = field(default_factory=dict)
    app_calls: dict[UUID7, str] = field(
        default_factory=dict
    )  # Capture ID to native tool call.

    def observe_app(self, call_id: str, meta: JsonObject) -> None:
        """Untrusted result metadata can name a capture, never authorize its use."""
        try:
            capture_id = McpAppResultMeta.model_validate(meta).capture_id
        except ValidationError:
            return
        if capture_id is not None:
            self.app_calls[capture_id] = call_id

    @classmethod
    async def open(
        cls,
        *,
        run_id: str,
        native_turn_id: str | None = None,
        state: TranscriptState,
        conversations: ConversationManager,
        files: FileManager,
        threads: ThreadManager,
        users: UserManager,
        locks: SessionLocks,
        messages: list[ModelMessage],
    ) -> NativeRun | None:
        """Claim transcript bookkeeping unless this run already has an owner."""
        if run_id in state.recorded:
            return None
        address = state.address
        driven = await conversations.driven_run(
            address.channel_tentacle_id, address.chat_id, native_turn_id or run_id
        )
        if driven is not None:
            state.recorded.add(run_id)
            return None
        if state.sender.user_id is not None and (user := state.sender.user.peek()):
            await users.link_verified_profile(
                address.channel_tentacle_id, user.username, user
            )
        return cls(
            run_id=run_id,
            state=state,
            files=files,
            threads=threads,
            locks=locks,
            address=address,
            sender=state.sender,
            messages=messages,
            recorded=state.recorded,
        )

    async def prompt[Data: str | bytes](
        self,
        *,
        message_id: str,
        text: str | TextContent,
        timestamp: datetime,
        metadata: JsonObject | None = None,
        actor_kind: ChannelActorKind = "human",
        attachments: list[InlineAttachment[Data]] | None = None,
    ) -> AgentMessageEvent | EnqueuedMessagesEvent | SystemMessageEvent | None:
        """Record a source prompt once and return its event at this point.

        The ledger row grants access before the run is complete. Its id is also
        the enqueue id, so the console reconciles the live prompt with that row.
        A line the harness wrote in the person's place is a `system` row: it joins
        the history and the ledger, and a reader is told the harness said it.
        A prompt whose annotations name an agent is that agent's message.
        """
        annotations = (
            MessageAnnotations.model_validate(text.metadata["annotations"])
            if isinstance(text, TextContent)
            else None
        )
        limits = self.files.config
        # Each group of up to three bytes uses four Base64 characters.
        max_encoded_size = min(
            limits.max_message_size, 4 * ((limits.max_file_size + 2) // 3)
        )
        accepted: list[InlineAttachment[bytes]] = []
        skipped: list[str] = []
        skip_note = "Attachment size limit exceeded."
        if attachments and len(attachments) > limits.max_files_per_message:
            skipped.append(f"{len(attachments)} attachments")
            skip_note = "Attachment count limit exceeded."
            attachments = None
        for item in attachments or []:
            data = item.data
            if isinstance(data, str):
                if len(data) > max_encoded_size:
                    skipped.append(item.name)
                    continue
                try:
                    data = base64.b64decode(data, validate=True)
                except ValueError:
                    continue
            if len(data) > limits.max_file_size:
                skipped.append(item.name)
                continue
            accepted.append(
                InlineAttachment(name=item.name, media_type=item.media_type, data=data)
            )
        if skipped:
            body = text.content if isinstance(text, TextContent) else text
            annotations = annotations or MessageAnnotations.from_channel(
                self.address.channel_tentacle_id, body
            )
            for name in skipped:
                annotations.reference(name, "Unimported attachment", note=skip_note)
            text = TextContent(
                body, metadata={"annotations": annotations.model_dump(mode="json")}
            )
        agent = annotations.agent if annotations else None
        quiet = self.state.replay
        async with self.locks.hold(self.address.chat_id):
            inbound = await self.threads.record_native_prompt(
                self.address,
                message_id=message_id,
                text=text,
                sender=self.sender,
                timestamp=timestamp,
                actor_kind="agent" if agent is not None else actor_kind,
                attachments=accepted,
                quiet=quiet,
            )
        if quiet:
            self.state.replay_dirty = True
        attachment_ids: list[JsonValue] = [
            str(segment.data.file_id)
            for segment in inbound.segments
            if isinstance(segment, FileSegment)
            and isinstance(segment.data, StoredFileData)
        ]
        if attachment_ids:
            metadata = {**(metadata or {}), "attachment_ids": attachment_ids}
        elif accepted:
            for segment in inbound.segments:
                if (
                    not isinstance(segment, TextSegment)
                    or "annotations" not in segment.data
                ):
                    continue
                context = segment.data["annotations"].model_copy()
                context.quotes = annotations.quotes if annotations else []
                text = TextContent(
                    segment.data["text"],
                    metadata={"annotations": context.model_dump(mode="json")},
                )
        request = ModelRequest(
            parts=[
                UserPromptPart(
                    content=[text] if isinstance(text, TextContent) else text,
                    timestamp=timestamp,
                )
            ],
            timestamp=timestamp,
            metadata=metadata,
        )
        self.messages.append(request)
        self.prompts[inbound.id] = request
        match agent, actor_kind:
            case origin, _ if origin is not None:
                return AgentMessageEvent(
                    message_id=inbound.id,
                    agent=origin,
                    text=inbound.message_text or "",
                )
            case _, "human":
                return EnqueuedMessagesEvent(
                    enqueue_id=str(inbound.id), messages=(request,)
                )
            case _, "system":
                return SystemMessageEvent(
                    message_id=inbound.id, text=inbound.message_text or ""
                )
            case _:
                return None

    async def close(
        self,
        run: ExternalAgentRun | None,
        *,
        result: AgentRunResult[str],
        outcome: Literal["completed", "cancelled", "failed"],
    ) -> list[ReactStreamEvent[str]]:
        """Bind under the caller's commit lock before releasing the result."""
        if run is None:
            self.recorded.add(self.run_id)
            return []
        reply_id = await self.bind(run, answer=result.output)
        apps = await self.threads.bind_native_apps(
            self.address, run, self.sender, self.app_calls
        )
        self.recorded.add(self.run_id)
        return [
            *(
                ArtifactAvailableEvent(message_id=app.id, artifact_id=app.artifact_id)
                for app in apps
            ),
            AgentRunResultEvent(result),
            RunEndedEvent(external=True, thread_message_id=reply_id, outcome=outcome),
        ]

    async def bind(self, run: ExternalAgentRun, *, answer: str) -> UUID7 | None:
        """Bind this turn's prompt identities and reply to its committed history."""
        if run.id != self.run_id or run.native_session_id != self.address.chat_id:
            raise ValueError("External result belongs to another turn")
        sources = {id(request): row_id for row_id, request in self.prompts.items()}
        prompts = {
            sources[id(message)]: stored.id
            for message, stored in zip(self.messages, run.messages, strict=True)
            if id(message) in sources
        }
        if len(prompts) != len(self.prompts):
            raise ValueError("A native prompt disappeared from the committed history")
        quiet = self.state.replay
        reply_id = await self.threads.bind_native_run(
            self.address,
            run,
            prompts=prompts,
            answer=answer,
            sender=self.sender,
            quiet=quiet,
        )
        if quiet:
            self.state.replay_dirty = True
        return reply_id
