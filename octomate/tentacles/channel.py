"""Shared channel primitives.

Type variables:
- RawT: native inbound platform payload accepted by a channel and its chromo.
- MessageT: native outbound platform message payload built and sent by an ink.
"""

from __future__ import annotations

import logging
import mimetypes
from abc import ABC, abstractmethod
from asyncio import TaskGroup
from collections.abc import AsyncGenerator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, replace
from email.message import Message
from io import BytesIO
from types import TracebackType
from typing import (
    TYPE_CHECKING,
    ClassVar,
    Literal,
    Self,
)

import httpx2
from fastapi import UploadFile
from opentelemetry import trace
from pydantic import UUID7
from pydantic_ai.tools import DeferredToolRequests
from starlette.datastructures import Headers

from octomate.config.channels import (
    ChannelConfig,
    ChannelConfigVariant,
    DiscordChannelConfig,
    LarkChannelConfig,
    NapcatChannelConfig,
    SlackChannelConfig,
    TrunklineChannelConfig,
)
from octomate.managers.files import thumbnail_media_type
from octomate.nerve import AgentTopic, Nerves
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.events import MessageEvent
from octomate.schemas.segments import (
    FileData,
    FileSegment,
    MessageSegment,
    StoredFileData,
    replace_attachments_with_limit_notice,
)
from octomate.schemas.thread import ThreadMessage
from octomate.schemas.user import UserProfile
from octomate.signals import DrivenAwakeSignal
from octomate.telemetry import channel_logfire
from octomate.tentacles.base import Tentacle
from octomate.tentacles.feelers.artifacts import PlainTextArtifactFeeler
from octomate.tentacles.feelers.base import Feelers
from octomate.tentacles.feelers.deferred import (
    PlainTextApprovalFeeler,
    PlainTextAskQuestionFeeler,
)
from octomate.tentacles.feelers.oauth import PlainTextOAuthFeeler
from octomate.tentacles.feelers.output import (
    DefaultMarkdownFeeler,
    DefaultSegmentsFeeler,
    DefaultTimelineFeeler,
    IMMessageID,
)
from octomate.tentacles.feelers.status import PlainTextStatusFeeler
from octomate.tentacles.siphon import Siphon

if TYPE_CHECKING:
    from octomate.base import Octomate
    from octomate.managers.files import FileManager
    from octomate.managers.user import UserManager
    from octomate.schemas.files import OutboundAttachment
    from octomate.tentacles.discord import DiscordTentacle
    from octomate.tentacles.lark import LarkTentacle
    from octomate.tentacles.napcat import NapcatTentacle
    from octomate.tentacles.slack import SlackTentacle
    from octomate.tentacles.trunkline import TrunklineTentacle

logger = logging.getLogger(__name__)

DMStrategy = Literal["continuous", "thread"]
ThreadStrategy = Literal["main_only", "flat_thread"]
type ChannelOutput = str | Sequence[MessageSegment] | DeferredToolRequests | None


@dataclass(frozen=True)
class ChannelSurfaces:
    """Which places this channel can open, as opposed to how it routes them.

    `thread_strategy` says how an inbound message is routed; these say what
    the platform can be asked to create. They are separate because a channel can want
    thread routing without having threads: the dev UI declares `flat_thread` to skip
    triage and can open nothing.

    Declared per channel class rather than probed — a spell has to know before it runs,
    and asking the platform every turn would spend a round-trip to answer a constant.
    """

    sub_thread: bool = False
    direct_message: bool = False


class Chromo[RawT, MessageT](
    ABC,
):
    """Two-way translation between platform-native wire data and core schemas.

    `sip` converts inbound payloads to a `MessageEvent`; `outbound_markdown`
    converts an outbound markdown reply to platform-native message payloads.
    Translation only — the actual send/receive is the ink's job.
    """

    @abstractmethod
    async def sip(self, raw: RawT) -> MessageEvent | None: ...

    @abstractmethod
    def outbound_markdown(self, text: str) -> list[MessageT]:
        """Encode markdown text as platform-native outbound message payloads."""

    async def outbound_segments(self, segments: list[MessageSegment]) -> list[MessageT]:
        """Encode output segments as platform-native outbound message payloads. The
        default flattens them to a single markdown body via their `str` form;
        channels with native transport override to ship media inline or to encode a
        mention token a user actually gets pinged by."""
        return self.outbound_markdown("\n\n".join(str(seg) for seg in segments))


class ChannelInk[MessageT](ABC):
    """Base class for platform API clients (transport only).

    An ink is an async context manager: the owning tentacle enters it as part
    of its own lifecycle. The base implementation holds no resources; inks
    whose platform calls can share a pooled connection override
    `__aenter__`/`__aexit__` to open and close it.
    """

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    @abstractmethod
    async def inspect(self) -> UserProfile: ...

    @abstractmethod
    async def get_user_profile(self, user_id: str) -> UserProfile: ...

    async def get_group_name(self, chat_id: str) -> str | None:
        """The platform's group name, or None when this ink does not supply one."""
        return None

    @abstractmethod
    async def upload_media(self, data: bytes) -> str | None:
        """Upload media bytes and return a platform address or URL."""

    async def download_file(
        self, file: FileData, message_id: str
    ) -> AbstractAsyncContextManager[httpx2.Response]:
        """Open a streaming response so the reader can enforce the per-file limit."""
        raise NotImplementedError("This channel does not support file downloads")

    def thumbnail_resource(self, file: FileData) -> FileData | None:
        """Return the platform preview to fetch through the normal attachment path."""
        return None

    async def send_file(
        self,
        address: ChannelAddress,
        attachment: OutboundAttachment,
        *,
        reply_to: str | None = None,
    ) -> IMMessageID | None:
        """Consume the attachment before returning its platform identifier."""
        raise NotImplementedError("This channel does not support file uploads")

    @abstractmethod
    async def send_message(
        self,
        chat_id: str,
        chat_type: str,
        messages: list[MessageT],
        *,
        channel_thread_id: str,
        reply_to: str | None = None,
        reply_in_thread: bool = False,
    ) -> IMMessageID | None:
        """Send platform-native message payloads to a conversation destination.

        `channel_thread_id` is the platform's external destination id: the thread
        id on a thread surface, otherwise the chat id. `reply_to` references a
        message within that destination. Platforms where thread and reply are the
        same native field collapse them in their ink implementation.
        """

    async def suggest_addresses(
        self, address: ChannelAddress, source_address: ChannelAddress | None = None
    ) -> list[ChannelAddress]:
        """Suggest thread parents for this identity, without creating or posting."""
        return []

    async def list_addresses(
        self,
        address: ChannelAddress,
        inside: str | None = None,
        *,
        private: bool = False,
    ) -> list[ChannelAddress]:
        """One level of this identity's places, fetched when it is opened: the top
        level, or what a listed address's `inside` holds. Nothing is created. A
        `private` landing is listed as the platform would open it for a
        conversation only its user can read."""
        raise ValueError("This channel cannot be browsed for a destination.")

    async def prepare_address(
        self,
        address: ChannelAddress,
        source_address: ChannelAddress | None = None,
        *,
        private: bool = False,
    ) -> ChannelAddress:
        """Validate one parent and resolve platform details without creating a thread."""
        raise ValueError("This channel cannot prepare a thread at this address.")

    async def open_dm(self, user_id: str, opener: str | None = None) -> str | None:
        """The chat id of this bot's 1:1 with `user_id`, opening it if needed.

        `None` when the platform offers nowhere private to reach them — no DM
        surface at all, or an open that failed. Both leave a caller that needs
        privacy with no answer, which is the only distinction it can act on.
        Opening is idempotent wherever it is a call at all.

        `opener` is the first thing the person will read there, for a platform that
        cannot open a private chat without saying something. `None` from a caller
        with nothing to say — and ignored by every platform that opens one silently.
        """
        return None


@dataclass(frozen=True, kw_only=True)
class AttachmentReader[MessageT]:
    """Read a message's files and previews under the same per-file limit."""

    ink: ChannelInk[MessageT]
    message_id: str
    max_file_size: int

    @asynccontextmanager
    async def open(self, resource: FileData) -> AsyncGenerator[UploadFile | None]:
        """Yield a measured upload, or None if the attachment exceeds the limit."""
        if resource.size > self.max_file_size:
            yield None
            return
        download = await self.ink.download_file(resource, self.message_id)
        data = BytesIO()
        async with download as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                if data.tell() + len(chunk) > self.max_file_size:
                    data.close()
                    yield None
                    return
                data.write(chunk)
        with data:
            data.seek(0)
            filename = None
            if disposition := response.headers.get("content-disposition"):
                headers = Message()
                headers["Content-Disposition"] = disposition
                filename = headers.get_filename()
            name = (
                resource.name
                or filename
                or response.url.path.rsplit("/", 1)[-1]
                or resource.file
            )
            media_type = (
                resource.media_type
                or response.headers.get("content-type")
                or mimetypes.guess_type(filename or name)[0]
                or "application/octet-stream"
            )
            yield UploadFile(
                data,
                filename=name,
                headers=Headers({"content-type": media_type}),
            )

    async def preview(self, resource: FileData, original: UploadFile) -> bytes | None:
        if not thumbnail_media_type(original):
            return None
        preview = self.ink.thumbnail_resource(resource)
        if preview is None:
            return None
        try:
            async with self.open(preview) as upload:
                if upload is None:
                    return None
                return await upload.read()
        except (httpx2.HTTPError, httpx2.InvalidURL):
            logger.warning("Could not download preview for message %s", self.message_id)
            return None


class ChannelTentacle[RawT, MessageT](Tentacle):
    """Base class for IM channels.

    A channel receives native platform events, converts them to MessageEvents,
    and asks Octomate to dispatch the turn to the assigned agent. Outbound
    messages are encoded by Chromo and sent by the configured ink implementation.
    """

    # Whether a top-level DM continues its session or opens a task thread.
    dm_strategy: ClassVar[DMStrategy] = "continuous"
    # How inbound messages are routed, not what the bot can open:
    # `flat_thread` means a message carrying a thread_id continues that thread without
    # triage (reflex.Route). Vercel declares it and can open nothing — see `surfaces`.
    thread_strategy: ClassVar[ThreadStrategy] = "main_only"
    surfaces: ClassVar[ChannelSurfaces] = ChannelSurfaces()

    # The platform account this tentacle is logged in as (the bot's own
    # identity on the channel) — probe() fills it from ink.inspect().
    self_profile: UserProfile
    feelers: Feelers
    # Where what the nerve carries to this channel leaves for the platform.
    siphon: Siphon
    ink: ChannelInk[MessageT]
    chromo: Chromo[RawT, MessageT]
    nerves: Nerves
    files: FileManager
    users: UserManager
    config: ChannelConfig

    def __init__(
        self,
        id: str,
        octomate: Octomate,
        *,
        nerves: Nerves,
        files: FileManager,
        users: UserManager,
        ink: ChannelInk[MessageT],
        chromo: Chromo[RawT, MessageT],
        config: ChannelConfig,
    ) -> None:
        super().__init__(id=id, octomate=octomate)
        self.nerves = nerves
        self.files = files
        self.users = users
        self.config = config
        self.ink = ink
        self.chromo = chromo
        self.user_profiles: dict[str, UserProfile] = {}

        markdown_feeler = DefaultMarkdownFeeler(ink=self.ink, chromo=self.chromo)
        approvals_feeler = PlainTextApprovalFeeler(markdown_feeler)
        questions_feeler = PlainTextAskQuestionFeeler(markdown_feeler)
        oauth_feeler = PlainTextOAuthFeeler(self.ink, markdown_feeler)
        segments_feeler = DefaultSegmentsFeeler[RawT, MessageT](
            ink=self.ink, chromo=self.chromo
        )

        self.feelers = Feelers(
            status=PlainTextStatusFeeler(segments_feeler),
            markdown=markdown_feeler,
            timeline=DefaultTimelineFeeler[RawT, MessageT](
                ink=self.ink,
                chromo=self.chromo,
                ask_questions=questions_feeler,
                approvals=approvals_feeler,
                oauth=oauth_feeler,
                deferred_actions=self.octomate.deferred_actions,
            ),
            segments=segments_feeler,
            approvals=approvals_feeler,
            ask_questions=questions_feeler,
            oauth=oauth_feeler,
            artifacts=PlainTextArtifactFeeler(
                artifacts=self.octomate.artifacts,
                users=self.users,
                segments=segments_feeler,
            ),
        )
        self.siphon = Siphon(self)

    @property
    def agent_ids(self) -> list[str]:
        """Agent tentacles this channel exposes, in entry order."""
        return self.config.agents

    async def probe(self) -> None:
        """Resolve the channel's own identity from the platform. Awaited by the
        host before the channel is served, so `self.self_profile` is set before any
        inbound event is ingested."""
        self.self_profile = await self.ink.inspect()
        logger.info(
            "Channel %s: probed as %s (%s)",
            self.id,
            self.self_profile.channel_user_id,
            self.self_profile.name,
        )

    async def __aenter__(self) -> Self:
        # The ink first, so the probe already rides its pooled connection; then
        # resolve identity before any inbound event is ingested. Channels with a
        # persistent connection override this to open it (and `__aexit__` to tear
        # it down); HTTP-driven channels (e.g. the dev UI) need only the probe.
        await self.ink.__aenter__()
        await self.probe()
        # Before any inbound event, so no run this channel draws is missed.
        await self.siphon.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.siphon.__aexit__(exc_type, exc, traceback)
        await self.ink.__aexit__(exc_type, exc, traceback)

    @property
    def name(self) -> str:
        return self.self_profile.name

    @channel_logfire.instrument("ChannelTentacle {self.id} ingest")
    async def ingest(self, raw: RawT) -> None:
        """Inbound pipeline: decode, enrich sender, resolve media, dispatch.

        Before ensuring a group surface, refresh its title from the event's chat
        name, or ask the ink when the event supplies no name. DM surfaces use the
        bot's name from its inspected profile.
        """
        try:
            event = await self.chromo.sip(raw)
            if event is None:
                # Not necessarily a message: a chromo also returns None for a frame
                # that was never one — an API echo, a heartbeat. Only it can tell that
                # from a decode that failed, and it warns for the second already.
                return
            event.tentacle_id = self.id
            event.self_id = self.self_profile.channel_user_id
            event.sender = await self.get_user_profile(event.user_id)
            address = ChannelAddress(
                channel_tentacle_id=self.id,
                chat_type=event.chat_type,
                chat_id=event.chat_id,
                user_id=event.user_id,
                channel_thread_id=event.channel_thread_id,
                shared=event.shared,
            )
            channel_logfire.info(
                "ingest decoded message",
                channel_id=self.id,
                conversation_address=str(address),
                message_id=str(event.message_id),
                # What arrived beside what we made of it. The span's own `raw` is the
                # platform payload where it serializes and the class name where it
                # does not (Lark hands us an SDK object), so the judgement is recorded
                # next to it rather than left to be re-derived from a decoded address.
                raw_type=type(raw).__name__,
                chat_type=event.chat_type,
                shared=event.shared,
            )
            title = None
            owner_id = None
            if event.chat_type == "group":
                title = event.chat_name or await self.ink.get_group_name(event.chat_id)
            elif event.chat_type == "dm":
                title = self.self_profile.name or None
                profile = await self.users.profile(self.id, event.user_id)
                owner_id = profile.user_id if profile is not None else None
            thread = await self.octomate.threads.ensure(
                address,
                title=title,
                owner_id=owner_id,
            )
            if event.message_id and await self.octomate.threads.find_message(
                thread.id, event.message_id, "inbound"
            ):
                # The platform sent this one before, so it is already answered or
                # being answered now. Warn rather than debug: a channel doing this
                # often is a channel whose acks are not landing.
                logger.warning(
                    "Channel %s: ignored a re-delivery of message %s in %s",
                    self.id,
                    event.message_id,
                    address,
                )
                return
            addressed = not self.config.mention_only or not event.shared
            if not addressed:
                # Only a surface others can read has to be addressed, and a thread an
                # agent already owns counts as addressed — its next turn continues
                # work that is already this agent's. A group main requires a
                # mention or a quote of an agent reply or task entry.
                quoted = (
                    await self.octomate.threads.find_message(
                        thread.id, event.reply_id, None
                    )
                    if event.chat_type == "group" and event.reply_id
                    else None
                )
                addressed = (
                    event.is_at(self.self_profile.channel_user_id)
                    or event.replies_to(self.self_profile.channel_user_id)
                    or (
                        thread.kind != "group"
                        and thread.active_agent_tentacle_id is not None
                    )
                    or (
                        quoted is not None
                        and (
                            quoted.actor_kind == "agent"
                            or await self.octomate.threads.is_task_entry(quoted.id)
                        )
                    )
                )
            required_owner = thread.owner_id if thread.kind != "group" else None
            event = await self.submerge(
                event, addressed=addressed, required_owner=required_owner
            )
            [thread_message] = await self.octomate.threads.record_inbounds([event])
            if required_owner is not None and event.sender.user_id != required_owner:
                return
            if not addressed:
                # Warn, not debug: this is a message nobody will answer, and the
                # level it used to sit at was below the configured one, so the
                # drop left nothing behind on the console or in Logfire.
                logger.warning(
                    "Channel %s: ignored an unaddressed %s message %s",
                    self.id,
                    event.chat_type,
                    address,
                )
                return
            signal = await self.awake_signal(event, thread_message)
            self.nerves.signals.dispatch(
                AgentTopic(
                    (
                        thread.active_agent_tentacle_id
                        if thread.kind != "group"
                        else None
                    )
                    or self.agent_ids[0]
                ),
                signal,
            )
        except Exception:
            # The active `ingest` span carries the full error: one from before the turn
            # ran, which only this log reports.
            trace_id = format(
                trace.get_current_span().get_span_context().trace_id, "032x"
            )
            logger.exception(
                "Channel %s: error in ingest [trace_id=%s]", self.id, trace_id
            )

    async def awake_signal(
        self, event: MessageEvent, trigger: ThreadMessage
    ) -> DrivenAwakeSignal:
        """Open a platform task before dispatch so its first turn owns its replies."""
        signal = DrivenAwakeSignal([event], trigger_message=trigger)
        if (
            event.sender.user_id is None
            or event.chat_type == "thread"
            or not self.accepts_sub_thread(signal.address)
            or (event.chat_type == "dm" and self.dm_strategy != "thread")
            or not any(str(segment) for segment in trigger.segments)
        ):
            return signal
        destination = await self.start_thread(
            signal.address, trigger.message_text or "", root_message=trigger
        )
        return replace(signal, destination=destination)

    async def open_dm(
        self, user_id: str, opener: str | None = None
    ) -> ChannelAddress | None:
        """The 1:1 conversation with `user_id`, opening it if the platform needs to.

        `None` when this channel has nowhere private to reach them; a channel opts
        in by declaring `surfaces.direct_message` and giving its ink an `open_dm`.
        The returned address may already carry a history, which is why a `teleport`
        there lands in a fresh thread or stays put rather than forking onto it.

        `opener` is the first thing the person will read there, passed by a caller
        that is about to move a whole turn in — and empty from one that only wants
        somewhere to deliver a message. A channel that can only be *run* inside a
        thread starts one from it; most have nothing to do with it, since the
        conversation they hand back can be posted to as it is.
        """
        if not user_id:
            return None
        chat_id = await self.ink.open_dm(user_id, opener)
        if chat_id is None:
            return None
        return ChannelAddress(
            channel_tentacle_id=self.id,
            chat_type="dm",
            chat_id=chat_id,
            user_id=user_id,
            channel_thread_id=None,
        )

    def thread_user_id(self, profile: UserProfile) -> str | None:
        """The linked identity whose thread locations this channel may expose."""
        if profile.channel_tentacle_id != self.id:
            return None
        return profile.channel_user_id or None

    def is_shared(self, address: ChannelAddress) -> bool:
        """Whether anyone besides its user can read this surface, told from the
        address alone, for a caller that holds a thread's row and no message from
        it. A thread is taken for shared unless its channel can say otherwise.
        It answers what the chromo says of a message on the same surface; each
        channel's chromo tests hold the two to that."""
        return address.chat_type != "dm"

    async def suggest_addresses(
        self, profile: UserProfile, source_address: ChannelAddress | None = None
    ) -> list[ChannelAddress]:
        """Suggest addresses using the requesting user's linked channel identity."""
        user_id = self.thread_user_id(profile)
        if user_id is None:
            return []
        if source_address is not None and source_address.channel_tentacle_id != self.id:
            source_address = None
        return [
            address
            for address in await self.ink.suggest_addresses(
                ChannelAddress(self.id, "dm", "", user_id), source_address
            )
            if address.chat_type == "thread" or self.accepts_sub_thread(address)
        ]

    async def list_addresses(
        self, profile: UserProfile, inside: str | None = None, *, private: bool = False
    ) -> list[ChannelAddress]:
        """List one level using the requesting user's linked channel identity, as a
        landing would open for a conversation that is `private`."""
        user_id = self.thread_user_id(profile)
        if user_id is None:
            raise ValueError("The profile is not linked to this channel.")
        return await self.ink.list_addresses(
            ChannelAddress(self.id, "dm", "", user_id), inside, private=private
        )

    async def prepare_address(
        self,
        address: ChannelAddress,
        source_address: ChannelAddress | None = None,
        *,
        private: bool = False,
    ) -> ChannelAddress:
        """Validate the requested parent before any thread or history is created.
        A `private` conversation's landing opens so only its user can read it,
        where the platform allows, and the prepared `shared` says which it got."""
        if address.channel_tentacle_id != self.id:
            raise ValueError("The address belongs to another channel.")
        if address.channel_thread_id:
            raise ValueError("A thread cannot contain another thread.")
        if source_address is not None and source_address.channel_tentacle_id != self.id:
            source_address = None
        prepared = await self.ink.prepare_address(
            address, source_address, private=private
        )
        if prepared.chat_type != "thread" and not self.accepts_sub_thread(prepared):
            raise ValueError("This address cannot contain a thread.")
        return prepared

    async def start_thread(
        self,
        address: ChannelAddress,
        hint: str,
        *,
        root_message: ThreadMessage | None = None,
    ) -> ChannelAddress:
        """Open a destination, optionally rooted at the triggering platform message."""
        if not self.accepts_sub_thread(address):
            raise ValueError("This destination cannot create a thread.")
        if root_message is not None:
            if not root_message.platform_message_id:
                raise ValueError("The thread root needs a platform message ID")
            return replace(
                address,
                chat_type="thread",
                channel_thread_id=root_message.platform_message_id,
            )
        parent = address
        if address.chat_type == "dm" and not address.chat_id:
            if not address.user_id:
                raise ValueError("The destination could not open direct messages.")
            # A tentacle's open_dm may also start a thread; only resolve the DM here.
            chat_id = await self.ink.open_dm(address.user_id, hint)
            if chat_id is None:
                raise ValueError("The destination could not open direct messages.")
            parent = replace(address, chat_id=chat_id)
        opened = await self.start_sub_thread(parent, hint)
        if opened == parent or not opened.channel_thread_id:
            raise ValueError("The destination could not create a thread.")
        return opened

    @property
    def landing_unavailable(self) -> str | None:
        """Why no conversation can be moved or handed onto this channel, or None
        where a thread can be opened for one."""
        if self.surfaces.sub_thread:
            return None
        return "This channel has no threads, so no conversation can land here."

    def accepts_sub_thread(self, address: ChannelAddress) -> bool:
        """Whether the address belongs to this channel and can contain a new thread."""
        return (
            address.channel_tentacle_id == self.id
            and self.surfaces.sub_thread
            and not address.channel_thread_id
        )

    async def start_sub_thread(
        self,
        address: ChannelAddress,
        hint_text: str,
    ) -> ChannelAddress:
        logger.warning(
            "Channel %s does not support sub-thread startup; using main target",
            self.id,
        )
        await self.feelers.markdown.present(address, hint_text)
        return address

    async def get_user_profile(self, user_id: str) -> UserProfile:
        cached = self.user_profiles.get(user_id)
        if cached is not None:
            return cached
        profile = await self.ink.get_user_profile(user_id)
        self.user_profiles[user_id] = profile
        return profile

    async def submerge(
        self, event: MessageEvent, *, addressed: bool, required_owner: UUID7 | None
    ) -> MessageEvent:
        """Resolve attachments in place and return the event for recording."""
        over_limit = self.files.too_many_attachments(event.segments)
        policy = self.config.attachment_policy
        allowed = policy == "all" or (policy == "addressed" and addressed)
        if over_limit or not allowed:
            replace_attachments_with_limit_notice(
                event.segments, limit="count" if over_limit else "policy"
            )
            return event

        pending: list[tuple[FileSegment, FileData]] = []
        has_references = False
        for segment in event.segments:
            match segment:
                case FileSegment(data=FileData() as resource):
                    pending.append((segment, resource))
                case FileSegment():
                    has_references = True
        if has_references:
            replace_attachments_with_limit_notice(event.segments, limit="reference")
        if not pending:
            return event
        sender = await self.users.profile(self.id, event.user_id)
        if (
            sender is None
            or sender.user_id is None
            or (required_owner is not None and sender.user_id != required_owner)
        ):
            replace_attachments_with_limit_notice(event.segments, limit="policy")
            return event

        attachments = AttachmentReader(
            ink=self.ink,
            message_id=str(event.message_id),
            max_file_size=self.files.attachments.max_file_size,
        )

        async def store_segment(segment: FileSegment, resource: FileData) -> None:
            async with attachments.open(resource) as upload:
                if upload is None:
                    return
                stored = await self.files.store_attachment(
                    upload,
                    owner_id=sender.user_id,
                    preview=await attachments.preview(resource, upload),
                )
            segment.data = StoredFileData(file_id=stored.id)

        async with TaskGroup() as tasks:
            for segment, resource in pending:
                tasks.create_task(store_segment(segment, resource))
        replace_attachments_with_limit_notice(event.segments, limit="size")
        return event


def build_channel(
    id: str,
    config: ChannelConfigVariant,
    octomate: Octomate,
) -> (
    SlackTentacle | LarkTentacle | DiscordTentacle | NapcatTentacle | TrunklineTentacle
):
    """Compose one configured channel into its tentacle.

    The one place a `type:` becomes a platform, mirroring `build_mcp`. The
    configured key is the tentacle id throughout, which is what lets one platform be
    mounted more than once — two Lark apps are two keys, and nothing below here
    learns that they share a class.

    Imported inside the function because each platform module pulls in its vendor
    SDK, and importing this package must not cost all four.
    """
    match config:
        case SlackChannelConfig():
            from octomate.tentacles.slack import SlackTentacle

            return SlackTentacle(id, octomate, config=config)
        case LarkChannelConfig():
            from octomate.tentacles.lark import LarkTentacle

            return LarkTentacle(id, octomate, config=config)
        case DiscordChannelConfig():
            from octomate.tentacles.discord import DiscordTentacle

            return DiscordTentacle(id, octomate, config=config)
        case NapcatChannelConfig():
            from octomate.tentacles.napcat import NapcatTentacle

            return NapcatTentacle(id, octomate, config=config)
        case TrunklineChannelConfig():
            from octomate.tentacles.trunkline import TrunklineTentacle

            return TrunklineTentacle(id, octomate, config=config)
