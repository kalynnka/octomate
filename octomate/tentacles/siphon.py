"""A channel's siphon: where what the nerve carries leaves for the platform.

An octopus pushes its ink out through its siphon. A channel's siphon pushes
out what the nerve carries to it, through the channel's feelers — a run as a
timeline when the channel streams, or its sends, batches and reply when it
does not, and around runs a move's line, a failure, a send, an authorization.
It holds the channel's subscription to its own addresses, and draws each thread
in order in a lane of its own, so a slow thread holds up no other. A row the
graph recorded comes with its id, and is marked with the platform id it was
rendered as.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from dataclasses import dataclass
from types import TracebackType
from typing import TYPE_CHECKING, Any, Self

import anyio
from anyio.abc import ObjectReceiveStream
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from pydantic import UUID7

from octomate.config.agents import AgentConfig
from octomate.events import (
    ActionBatchAnsweredEvent,
    ActionBatchEvent,
    ActionBatchUpdatedEvent,
    ArtifactAvailableEvent,
    GatewayEvent,
    MessageSentEvent,
    OAuthAuthorizationEvent,
    RunEndedEvent,
    RunErrorEvent,
    RunResultEvent,
    RunStartedEvent,
    WireEvent,
)
from octomate.habitat import HabitatError
from octomate.managers.gateway import GatewayRefusal, delivery_groups
from octomate.nerve import ChannelTopic, Impulse
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.segments import (
    FileData,
    FileSegment,
    MessageSegment,
    ReplySegment,
    StoredFileData,
    TextSegment,
)
from octomate.schemas.thread import ThreadKey
from octomate.tentacles.feelers.output import IMMessageID, split_reply

if TYPE_CHECKING:
    from octomate.managers.habitat import HabitatManager
    from octomate.managers.thread import ThreadManager
    from octomate.schemas.files import OutboundAttachment
    from octomate.tentacles.channel import ChannelInk, ChannelTentacle

logger = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class ReplyFiles:
    """Open each answer file for its upload, independently of the agent's lifetime."""

    threads: ThreadManager
    habitats: HabitatManager | None
    owner_id: UUID7 | None

    @asynccontextmanager
    async def open(
        self, address: ChannelAddress, segment: FileSegment
    ) -> AsyncGenerator[OutboundAttachment]:
        if self.owner_id is None:
            raise PermissionError("File delivery requires a registered owner")
        files = self.threads.files
        match segment.data:
            case StoredFileData() as source:
                async with files.dematerialize(
                    source, owner_id=self.owner_id
                ) as attachment:
                    yield attachment
            case FileData(file=path) if self.habitats is not None:
                thread = await self.threads.get(
                    ThreadKey.model_validate(address),
                    with_messages=False,
                    user_id=self.owner_id,
                )
                if thread is None or thread.owner_id != self.owner_id:
                    raise PermissionError("The source thread is unavailable")
                async with self.habitats.connect(thread, self.owner_id) as (
                    workspace,
                    habitat,
                ):
                    source = files.workspace_reference(
                        path, thread_id=thread.id, workspace=workspace, habitat=habitat
                    )
                    async with files.live(
                        source, workspace=workspace, habitat=habitat
                    ) as attachment:
                        yield attachment
            case _:
                raise PermissionError("The file has no authorized source")

    async def send[MessageT](
        self,
        ink: ChannelInk[MessageT],
        address: ChannelAddress,
        segment: FileSegment,
        reply_to: str | None,
    ) -> IMMessageID | None:
        try:
            async with self.open(address, segment) as attachment:
                return await ink.send_file(address, attachment, reply_to=reply_to)
        except (OSError, ValueError, GatewayRefusal, HabitatError, NotImplementedError):
            logger.warning(
                "Channel %s: answer file unavailable",
                address.channel_tentacle_id,
                exc_info=True,
            )
            return None


class Siphon:
    """Draws what the nerve carries to one channel, thread by thread."""

    def __init__(self, channel: ChannelTentacle[Any, Any]) -> None:
        self.channel = channel
        # Each thread's lane: the impulses it has yet to draw.
        self.lanes: dict[ThreadKey, MemoryObjectSendStream[Impulse]] = {}
        self.subscription: (
            AbstractAsyncContextManager[ObjectReceiveStream[Impulse]] | None
        ) = None
        self.reading: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Self:
        """Subscribe to the channel's addresses now, so nothing published from
        here on is missed, and read in the background until the context exits."""
        self.subscription = self.channel.nerve.subscribe(ChannelTopic(self.channel.id))
        impulses = await self.subscription.__aenter__()
        self.reading = asyncio.create_task(self.read(impulses))
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            if self.reading is not None:
                self.reading.cancel()
                with suppress(asyncio.CancelledError):
                    await self.reading
        finally:
            if self.subscription is not None:
                await self.subscription.__aexit__(exc_type, exc, traceback)
            await self.channel.feelers.status.close()

    async def read(self, impulses: ObjectReceiveStream[Impulse]) -> None:
        """Hand each impulse to its thread's lane, opening one where none is."""
        async with asyncio.TaskGroup() as lanes:
            async for impulse in impulses:
                if impulse.address is None:
                    continue  # The nerve hands a channel only what has an address.
                self.channel.feelers.status.feed(impulse.address, impulse.event)
                if (
                    isinstance(impulse.event, MessageSentEvent)
                    and impulse.event.presented
                ):
                    continue
                key = ThreadKey.model_validate(impulse.address)
                lane = self.lanes.get(key)
                if lane is None:
                    lane, waiting = anyio.create_memory_object_stream[Impulse](math.inf)
                    self.lanes[key] = lane
                    lanes.create_task(self.draw(key, waiting))
                lane.send_nowait(impulse)

    async def draw(
        self, key: ThreadKey, impulses: MemoryObjectReceiveStream[Impulse]
    ) -> None:
        """Draw one thread's impulses in order, and close the lane once nothing
        is left in it. A rendering that fails is logged and never ends the lane."""
        with impulses:
            async for impulse in impulses:
                try:
                    await self.feel(impulse, impulses)
                except Exception:
                    logger.warning(
                        "Channel %s: rendering %s failed",
                        self.channel.id,
                        type(impulse.event).__name__,
                        exc_info=True,
                    )
                if impulses.statistics().current_buffer_used == 0:
                    self.lanes.pop(key).close()
                    return

    async def feel(
        self, impulse: Impulse, impulses: MemoryObjectReceiveStream[Impulse]
    ) -> None:
        """Draw one impulse; a run's start draws the whole run, through its end."""
        feelers = self.channel.feelers
        address = impulse.address
        if address is None:
            return
        match impulse.event:
            case RunStartedEvent() as start:
                await self.run(address, start, impulses)
            case GatewayEvent() as event:
                line = await feelers.present(address, event)
                await self.mark(event.thread_message_id, line)
            case RunErrorEvent() as event:
                await feelers.present(address, event)
            case MessageSentEvent() as event:
                sent = await feelers.segments.present(
                    event.destination or address, event.segments
                )
                await self.mark(event.thread_message_id, sent)
            case OAuthAuthorizationEvent() as event:
                await feelers.oauth.present(address, event)
            case ArtifactAvailableEvent() as event:
                await feelers.artifacts.present(address, event)
            case ActionBatchAnsweredEvent() | ActionBatchUpdatedEvent() as event:
                await feelers.approvals.settle(
                    address,
                    event,
                    action_manager=self.channel.octomate.deferred_actions,
                )
                await feelers.ask_questions.settle(
                    address,
                    event,
                    action_manager=self.channel.octomate.deferred_actions,
                )
            case _:
                pass

    async def run(
        self,
        address: ChannelAddress,
        start: RunStartedEvent,
        impulses: MemoryObjectReceiveStream[Impulse],
    ) -> None:
        """Draw one agent run from the lane, up to its end: as a timeline when the
        channel streams, else quietly. What a failed rendering left unread is
        drained, so the lane resumes after the run."""
        ended: list[RunEndedEvent] = []

        async def events() -> AsyncGenerator[WireEvent]:
            async for impulse in impulses:
                if isinstance(impulse.event, RunEndedEvent):
                    ended.append(impulse.event)
                    return
                yield impulse.event

        host = self.channel.octomate
        config = (
            host.config.tentacles.get(start.agent_tentacle_id)
            if start.agent_tentacle_id
            else None
        )
        # Room tasks can share an address. Its key identifies only the parent.
        workspace = address.chat_type == "thread" or (
            address.chat_type == "dm" and self.channel.dm_strategy == "continuous"
        )
        files = ReplyFiles(
            threads=host.threads,
            habitats=host.habitats[config.habitat.name]
            if workspace and isinstance(config, AgentConfig) and config.enabled
            else None,
            owner_id=start.sender.user_id
            if start.sender and not start.external
            else None,
        )
        stream = events()
        try:
            if self.channel.config.stream.enabled:
                async with self.channel.feelers.timeline.open(address) as timeline:
                    timeline.files = files
                    timeline.artifacts = self.channel.feelers.artifacts
                    await timeline.drive(stream)
                rendered = timeline.message_id
            else:
                rendered = await self.quietly(address, stream, files)
        except Exception:
            async for _ in stream:
                pass
            raise
        if ended:
            await self.mark(ended[0].thread_message_id, rendered)

    async def quietly(
        self,
        address: ChannelAddress,
        events: AsyncGenerator[WireEvent],
        files: ReplyFiles,
    ) -> IMMessageID | None:
        """A run on a channel that does not stream: its sends, batches and
        authorizations as they come, then its reply once. Answers the platform id
        the reply was posted as."""
        feelers = self.channel.feelers
        output: str | list[MessageSegment] | None = None
        async for event in events:
            match event:
                case MessageSentEvent():
                    await feelers.segments.present(
                        event.destination or address, event.segments
                    )
                case ActionBatchEvent():
                    await feelers.present_actions(
                        address,
                        event,
                        action_manager=self.channel.octomate.deferred_actions,
                    )
                case ActionBatchAnsweredEvent() | ActionBatchUpdatedEvent():
                    await feelers.approvals.settle(
                        address,
                        event,
                        action_manager=self.channel.octomate.deferred_actions,
                    )
                    await feelers.ask_questions.settle(
                        address,
                        event,
                        action_manager=self.channel.octomate.deferred_actions,
                    )
                case OAuthAuthorizationEvent():
                    await feelers.oauth.present(address, event)
                case ArtifactAvailableEvent():
                    await feelers.artifacts.present(address, event)
                case RunResultEvent():
                    output = event.output
                case _:
                    pass
        if isinstance(output, str):
            return await feelers.markdown.present(address, output) if output else None
        if not output:
            return None
        reply_to, _ = split_reply(output)
        first = None
        for _, group in delivery_groups(output):
            if isinstance(group, FileSegment):
                sent = await files.send(self.channel.ink, address, group, reply_to)
                if sent:
                    first = first or sent
                    continue
                body: list[MessageSegment] = [
                    TextSegment(data={"text": "[file unavailable]"})
                ]
            else:
                body = group
            if reply_to:
                body.insert(0, ReplySegment(data={"id": reply_to}))
            sent = await feelers.segments.present(address, body)
            first = first or sent
        return first

    async def mark(
        self, thread_message_id: UUID7 | None, platform_message_id: str | None
    ) -> None:
        """Name the platform message a recorded row was rendered as."""
        if thread_message_id is not None:
            await self.channel.octomate.threads.mark_presented(
                thread_message_id, platform_message_id
            )
