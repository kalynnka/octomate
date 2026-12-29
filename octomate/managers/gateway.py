"""Gateway policy: where a conversation can go, decided the same way for every agent.

`OctomateSession` is one turn's gateway — the route and destination resolution, the
validation of what a spell names, and the typed decision it records for the reflex
graph to act on after the turn. MCP exposes the spells and translates refusals
into tool errors for every runtime. `GatewayManager` is the in-process registry
an external runtime's tool call resolves its driving turn's session from.
"""

from __future__ import annotations

import asyncio
import logging
from asyncio import CancelledError
from collections.abc import AsyncGenerator, Iterable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal, overload

from octomate_protocol.gateway import GatewayTool
from pydantic import UUID7
from pydantic_ai.tools import DeferredToolRequests

from octomate.config.channels import FastapiChannelConfig
from octomate.events import SubagentActivityStatus, WireEvent
from octomate.habitat import HabitatError
from octomate.managers.base import Manager
from octomate.managers.invocation import RunInterrupted
from octomate.nerve import AgentTopic, ChannelTopic, Impulse, Nerves, ThreadTopic
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.operations import (
    OperationAvailability,
    ThreadOperations,
)
from octomate.schemas.segments import (
    FileSegment,
    HabitatFileData,
    MessageSegment,
    ReplySegment,
    StoredFileData,
)
from octomate.schemas.thread import ATTRIBUTABLE_KINDS, ThreadKey
from octomate.schemas.triage import (
    DIRECT_TARGET,
    AgentRoute,
    Delivery,
    DeliveryResult,
    DirectTarget,
    GatewayDecision,
    HereTarget,
    InspectFacet,
    SchemeDecision,
    SchemeTarget,
    SendTarget,
    SummonDecision,
    TeleportDecision,
)
from octomate.schemas.user import User, UserProfile
from octomate.signals import DrivenGatewaySignal, NativeGatewaySignal, SummonSignal
from octomate.tentacles.agent import AgentTentacle, TranscriptTrait
from octomate.types.model import AgentRouteModelName
from octomate.types.threads import NATIVE_CHANNEL_USER_ID
from octomate.utils import complete_on_cancel

if TYPE_CHECKING:
    from octomate.managers.conversation import ConversationManager
    from octomate.managers.files import FileManager
    from octomate.managers.invocation import (
        Invocation,
        InvocationManager,
        ResolvedPreferences,
    )
    from octomate.managers.project import ProjectManager
    from octomate.managers.thread import ThreadManager
    from octomate.managers.user import UserManager
    from octomate.reflex.state import ReflexDeps
    from octomate.tentacles.channel import ChannelTentacle

logger = logging.getLogger(__name__)

COMMISSION_TIMEOUT = 900.0

ACCOMPLICE_INSTRUCTION = """\
You are an accomplice: another agent commissioned you, and your reply is
your report back to it. There is no user here to ask, and anything that needs a
human approval is declined immediately — work from the brief you were given within
what you can do unaided; if something is under-specified or unapprovable, state the
assumption or the blocker in your report and proceed.
"""

# Why `scheme` has nowhere to land, and the sentence each reason refuses with.
PrivateBlocker = Literal["no_surface", "already_private", "no_user"]
PRIVATE_REFUSALS: dict[PrivateBlocker, str] = {
    "no_surface": "This channel has no direct messages.",
    "already_private": (
        "This conversation is already that user's direct messages, so there is "
        "nowhere to move it to."
    ),
    "no_user": "This run has no single user whose direct messages could be opened.",
}


class GatewayRefusal(Exception):
    """A spell that cannot proceed as named, with the sentence that teaches the
    caller what to name instead. MCP returns it as a tool error the model can
    correct from — one refusal, worded once, for every runtime."""


def delivery_groups(
    segments: list[MessageSegment],
) -> Iterator[tuple[int, FileSegment | list[MessageSegment]]]:
    """Keep each file separate and group adjacent message segments by their first input index."""
    pending: list[MessageSegment] = []
    start = 0
    for index, segment in enumerate(segments):
        match segment:
            case ReplySegment():
                continue
            case FileSegment():
                if pending:
                    yield start, pending
                    pending = []
                yield index, segment
            case _:
                if not pending:
                    start = index
                pending.append(segment)
    if pending:
        yield start, pending


@dataclass
class OctomateSession:
    """One turn's gateway: the policy the spells share, and the decision they record.

    Built per turn by whoever drives one — the react node for a driven agent — and
    read again when the turn ends: a deciding spell stores its typed decision here,
    and the reflex graph performs the move. The spells themselves are projected onto
    each runtime's own tool mechanism by a thin adapter that owns nothing but the
    translation.
    """

    # A turn supplies its route snapshot. An unbound native call discovers it on demand.
    channel_routes: dict[str, list[AgentRoute]] | None
    current_agent_id: str
    files: FileManager
    projects: ProjectManager
    threads: ThreadManager
    users: UserManager
    nerves: Nerves  # Inbound signals and outbound events.
    user_profile: UserProfile  # The verified profile driving this session.
    owner_id: UUID7 = field(init=False)  # The profile's registered owner.

    # Every connected channel, so `surfaces` can be read for any of them and not
    # just this run's own — what a cross-channel move needs.
    channels: dict[str, ChannelTentacle[Any, Any]] = field(default_factory=dict)
    # Which agents are live, narrowing destinations to channels somebody
    # actually serves; also what the accomplice spells run with.
    agents: dict[str, AgentTentacle[Any, Any]] | None = None
    invocations: InvocationManager | None = field(default=None, kw_only=True)
    preferences: ResolvedPreferences | None = field(default=None, kw_only=True)
    thread_id: UUID7 | None = None
    # Where this run lives; also what `allow_here` and `private_blocked_by` read.
    conversation_address: ChannelAddress | None = None
    # The conversation whose turn this session belongs to — the key an external
    # runtime's tool call presents to `GatewayManager`. None on a gateway built
    # outside a turn, which is then never registered.
    conversation_id: UUID7 | None = None
    # A terminal session keeps native gateway policy even while observed.
    native: bool = False
    # A live turn owns publication and reconciliation. Standalone calls have no reflex.
    reflex: ReflexDeps | None = None
    invocation: Invocation | None = field(default=None, init=False, repr=False)
    # An external MCP request can still be reading when the agent ends its turn.
    sending: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    decision: GatewayDecision | None = field(default=None, init=False)
    # Discovery is lazy and reused for this gateway session.
    destination_cache: list[ChannelAddress] | None = field(
        default=None, init=False, repr=False
    )

    def __post_init__(self) -> None:
        owner_id = self.user_profile.user_id
        if owner_id is None:
            raise ValueError("Gateway requires a profile with a registered owner")
        self.owner_id = owner_id

    @property
    def routes(self) -> dict[str, list[AgentRoute]]:
        if self.channel_routes is not None:
            return self.channel_routes
        if self.agents is None:
            raise RuntimeError("Gateway route discovery requires connected agents")
        self.channel_routes = GatewayManager.available_routes(
            self.channels, self.agents, self.preferences
        )
        return self.channel_routes

    @property
    def other_routes(self) -> list[AgentRoute]:
        address = self.conversation_address
        if address is None:
            return []
        return [
            route
            for route in self.routes.get(address.channel_tentacle_id, [])
            if route.agent_id != self.current_agent_id
        ]

    async def owner(self) -> User:
        """Load the authenticated account when an operation needs its details."""
        user = await self.users.get(self.owner_id)
        if user is None:
            raise ValueError(f"unknown user {self.owner_id}")
        return user

    async def run_accomplice(
        self,
        *,
        conversations: ConversationManager,
        commission_timeout: float = COMMISSION_TIMEOUT,
        parent_run_id: str | None,
        parent_tool_call_id: str | None,
        child: Conversation,
        run_name: Literal["commission", "whisper"],
        prompt: str,
        model: AgentRouteModelName | None,
        effort: str | None,
    ) -> str:
        if self.agents is None or self.invocations is None:
            raise RuntimeError("Accomplice runs need agents and an invocation manager")
        if self.thread_id is None or self.conversation_address is None:
            raise RuntimeError("Accomplice runs need a thread and an address")
        agent = self.agents[child.agent_tentacle_id]
        thread = await self.threads.get(self.thread_id, with_messages=False)
        if thread is None:
            raise ValueError(f"unknown thread {self.thread_id}")
        prepared = self.preferences or await self.invocations.prepare(
            self.owner_id, {agent.id: agent}, {}
        )
        preferences = prepared.agents[agent.id]
        if isinstance(preferences, str):
            if self.preferences is None:
                raise ValueError(preferences)
            raise GatewayRefusal(preferences)
        conversation = await agent.resolve_conversation(
            self.thread_id,
            conversation_address=self.conversation_address,
            conversation_id=child.id,
        )
        self.threads.publish_subagent(
            thread.owner_id, child, invocation_id=parent_tool_call_id, kind=run_name
        )
        status: SubagentActivityStatus = "failed"
        deadline = asyncio.timeout(commission_timeout)
        try:
            async with (
                deadline,
                self.invocations.invoke(
                    agent,
                    preferences=preferences,
                    catalog=prepared.catalogs[agent.id],
                    owner_id=self.owner_id,
                    model=model,
                    effort=effort,
                    thread=thread,
                    conversation=conversation,
                ) as invocation,
            ):
                result = await agent.subagent_run(
                    prompt,
                    conversation_address=self.conversation_address,
                    invocation=replace(
                        invocation,
                        parent_run_id=parent_run_id,
                        parent_tool_call_id=parent_tool_call_id,
                    ),
                    run_name=run_name,
                    instructions=ACCOMPLICE_INSTRUCTION,
                )
            await conversations.link_parent_run(
                result.run_id,
                parent_run_id=parent_run_id,
                parent_tool_call_id=parent_tool_call_id,
            )
            output = result.output
            if isinstance(output, DeferredToolRequests):
                raise GatewayRefusal(
                    f"The accomplice {child.subagent_id!r} tried to ask the "
                    "user or defer — an accomplice has no user. Write a "
                    "self-contained brief that needs no clarification, then "
                    "commission another."
                )
            status = "completed"
        except CancelledError:
            status = "cancelled"
            raise
        except TimeoutError:
            if not deadline.expired():
                raise
            status = "timed_out"
            raise GatewayRefusal(
                f"The accomplice {child.subagent_id!r} exceeded "
                f"{commission_timeout:.0f}s and was stopped. What it "
                f"recorded is kept — `{GatewayTool.WHISPER.mcp_name}` to continue "
                "it, or break the work into smaller briefs."
            ) from None
        finally:
            self.threads.publish_subagent(
                thread.owner_id, child, invocation_id=parent_tool_call_id, status=status
            )
        if isinstance(output, str):
            return output
        if isinstance(output, Iterable):
            return "\n\n".join(str(part) for part in output)
        return str(output)

    async def publish(
        self, address: ChannelAddress, event: WireEvent, *, private: bool = False
    ) -> None:
        """Put what a served spell did on the nerve, heard on the thread at
        `address`: on the kick's stream when one drives this turn, so the thread
        the kick was asked on hears it too unless it is `private`, else on that
        thread alone."""
        impulse = Impulse(event, address, private=private)
        if self.reflex is not None:
            await self.reflex.impulses.send(impulse)
            return
        self.nerves.events.deliver(ChannelTopic(address.channel_tentacle_id), impulse)
        self.nerves.events.deliver(
            ThreadTopic(ThreadKey.model_validate(address)), impulse
        )

    @property
    def allow_here(self) -> bool:
        """Whether `summon here` may hand this conversation over in place.

        False on a group's main channel, where pinning an owner would route every
        gated-in message, from any user, to one agent — and false for a native
        session, which has no conversation Octomate could hand over."""
        if self.native:
            return False
        address = self.conversation_address
        if address is None:
            return True
        return address.chat_type != "group"

    @property
    def private_blocked_by(self) -> PrivateBlocker | None:
        """Why `scheme` has nowhere to land from this run, or None when it does.

        A gateway that knows no channels can reach no direct messages."""
        address = self.conversation_address
        if address is None:
            return "no_user"
        channel = self.channels.get(address.channel_tentacle_id)
        if channel is None or not channel.surfaces.direct_message:
            return "no_surface"
        # Read the surface, not the type: a thread in a Slack DM and a Lark p2p topic
        # are threads that only one person can read, and moving them to "their direct
        # messages" would land beside where they already are, under another owner.
        if not address.shared:
            return "already_private"
        if not address.user_id:
            return "no_user"
        return None

    @property
    def lands_privately(self) -> bool:
        """Whether a landing should open so only its user can read it: this
        conversation is theirs alone, and moving it should not change that."""
        source = self.conversation_address
        return source is not None and not source.shared

    async def destinations(self) -> list[ChannelAddress]:
        """Cache optional address suggestions; execution validates its address independently."""
        if self.destination_cache is not None:
            return self.destination_cache
        linked = await self.users.linked_profiles(self.user_profile)
        profiles = {profile.channel_tentacle_id: profile for profile in linked}
        profiles[self.user_profile.channel_tentacle_id] = self.user_profile
        source = self.conversation_address
        if source is not None and source.channel_tentacle_id not in profiles:
            profiles[source.channel_tentacle_id] = UserProfile(
                channel_tentacle_id=source.channel_tentacle_id,
                channel_user_id=source.user_id,
            )
        addresses: list[ChannelAddress] = []
        if source is not None and self.private_blocked_by is None:
            addresses.append(
                ChannelAddress(source.channel_tentacle_id, "dm", "", source.user_id)
            )
        for channel in self.channels.values():
            profile = profiles.get(channel.id, self.user_profile)
            user_id = channel.thread_user_id(profile)
            if (
                user_id is not None
                and channel.surfaces.direct_message
                and any(
                    self.agents is None or agent_id in self.agents
                    for agent_id in channel.agent_ids
                )
                and (
                    source is None
                    or source.channel_tentacle_id != channel.id
                    or self.private_blocked_by is None
                )
            ):
                addresses.append(ChannelAddress(channel.id, "dm", "", user_id))
            if self.routes.get(channel.id):
                addresses.extend(await channel.suggest_addresses(profile, source))
        suggested: list[ChannelAddress] = []
        for address in dict.fromkeys(addresses):
            channel = self.channels.get(address.channel_tentacle_id)
            if channel is None:
                suggested.append(address)
            elif reason := channel.landing_unavailable:
                # Kept, so an agent asked to go there can say why it cannot.
                suggested.append(replace(address, metadata={"barred": reason}))
            elif address.chat_type != "dm" or channel.accepts_sub_thread(address):
                suggested.append(address)
        self.destination_cache = suggested
        return self.destination_cache

    async def list_addresses(
        self, channel_id: str, inside: str | None = None
    ) -> list[ChannelAddress]:
        """List one level of a connected channel when it is opened, as the
        requester's linked identity.

        A listed address is a suggestion: execution validates the one it is given."""
        channel = self.channels.get(channel_id)
        if channel is None:
            raise GatewayRefusal(f"No connected channel {channel_id!r}.")
        if reason := channel.landing_unavailable:
            raise GatewayRefusal(reason)
        if not self.routes.get(channel.id):
            raise GatewayRefusal("No connected agent serves the destination channel.")
        profile = await self.channel_profile(channel)
        try:
            return await channel.list_addresses(
                profile, inside, private=self.lands_privately
            )
        except ValueError as error:
            raise GatewayRefusal(str(error)) from error

    @property
    async def operations(self) -> ThreadOperations:
        """Offer addresses and channel routes without introducing another target type."""
        suggestions = [
            address
            for address in await self.destinations()
            if address.chat_type == "thread"
            or self.channels[address.channel_tentacle_id].accepts_sub_thread(address)
        ]
        source = self.conversation_address
        # Summon only hands this conversation over where it is; moving it is Teleport's.
        handover = self.summon_unavailable
        summon = (
            OperationAvailability(
                here=source, routes={source.channel_tentacle_id: self.other_routes}
            )
            if handover is None and source is not None
            else OperationAvailability(reason=handover)
        )
        reason = self.teleport_unavailable
        # What each channel offers that can carry this conversation on; a channel
        # with none takes no teleport from another one.
        carriers = {
            channel: [
                route for route in offered if self.can_carry_teleport(route.agent_id)
            ]
            for channel, offered in self.routes.items()
        }
        teleport = [
            one
            for one in suggestions
            if not reason
            and (source is None or not source.shared or one == source)
            and (one == source or carriers.get(one.channel_tentacle_id))
        ]
        # An empty offer closes nothing by itself: browsing can still find a place.
        if not reason and not teleport:
            if source is not None and source.shared:
                reason = (
                    "Shared history may only move into a sub-thread of the current "
                    "chat, and none can start here."
                )
            elif not any(carriers.values()):
                reason = (
                    "No connected agent can import this native history."
                    if self.native
                    else "No connected channel runs this conversation's agent."
                )
        return ThreadOperations(
            source=source,
            teleport=OperationAvailability(
                destinations=teleport, routes=carriers, reason=reason
            ),
            summon=summon,
            barred={
                channel.id: reason
                for channel in self.channels.values()
                if (reason := channel.landing_unavailable)
            },
        )

    def can_carry_teleport(self, agent_id: str) -> bool:
        """Whether a destination channel's `agent_id` can carry on this conversation
        after a teleport.

        Teleport keeps the source conversation's runtime rather than switching agents
        (that is Summon's role): a driven conversation requires the same agent on the
        destination channel, while a native CLI session also requires that agent to
        implement `TranscriptTrait` so its uploaded transcript can be imported into a
        driven session.
        """
        if not self.native:
            return agent_id == self.current_agent_id
        agent = self.agents.get(agent_id) if self.agents is not None else None
        return (
            agent is not None
            and self.current_agent_id == agent.id
            and isinstance(agent, TranscriptTrait)
        )

    @property
    def summon_unavailable(self) -> str | None:
        """Why this conversation cannot be handed to another agent where it is."""
        if self.native:
            return "A native session cannot be handed over; teleport it into a thread first."
        if not self.allow_here:
            return "A group's main channel cannot be handed to one agent; teleport into a thread first."
        if not self.other_routes:
            return "No other agent runs on this channel."
        return None

    @property
    def teleport_unavailable(self) -> str | None:
        """Only a stored, owned history can be imported from a native runtime."""
        if self.native and self.thread_id is None:
            return "Native teleport requires an uploaded thread; use Trunkline to select it."
        if not self.native and self.agents is not None:
            agent = self.agents.get(self.current_agent_id)
            if agent is None:
                return "The source agent is not connected."
            if not agent.supports_session_fork:
                return "The source agent does not support independent session forking."
        return None

    async def channel_profile(self, channel: ChannelTentacle[Any, Any]) -> UserProfile:
        """The requester's identity usable by this channel, never supplied by a tool."""
        profile = self.user_profile
        if channel.thread_user_id(profile) is not None:
            return profile
        linked = await self.users.linked_profiles(profile)
        found = next(
            (one for one in linked if one.channel_tentacle_id == channel.id), None
        )
        if found is not None:
            return found
        raise GatewayRefusal("Link your profile on the destination channel first.")

    async def prepare_address(self, destination: ChannelAddress) -> ChannelAddress:
        """Verify identity, then let the owning channel validate its address."""
        channel = self.channels.get(destination.channel_tentacle_id)
        if channel is None:
            raise GatewayRefusal(
                f"No connected channel {destination.channel_tentacle_id!r}."
            )
        if reason := channel.landing_unavailable:
            raise GatewayRefusal(reason)
        profile = await self.channel_profile(channel)
        if destination.user_id != channel.thread_user_id(profile):
            raise GatewayRefusal("The address does not belong to the requesting user.")
        try:
            return await channel.prepare_address(
                destination, self.conversation_address, private=self.lands_privately
            )
        except ValueError as error:
            raise GatewayRefusal(str(error)) from error

    async def direct_destination(self, target: DirectTarget) -> ChannelAddress:
        """Resolve the requesting user's DM on the selected channel."""
        source = self.conversation_address
        local = target.channel is None or (
            source is not None and target.channel == source.channel_tentacle_id
        )
        if local and (blocker := self.private_blocked_by) is not None:
            raise GatewayRefusal(PRIVATE_REFUSALS[blocker])
        channel_id = target.channel or (source.channel_tentacle_id if source else "")
        channel = self.channels.get(channel_id)
        if channel is None:
            raise GatewayRefusal(f"No connected channel {channel_id!r}.")
        if not channel.surfaces.direct_message:
            raise GatewayRefusal("This channel has no direct messages.")
        if not local and not any(
            self.agents is None or agent_id in self.agents
            for agent_id in channel.agent_ids
        ):
            raise GatewayRefusal("No connected agent serves the destination channel.")
        profile = await self.channel_profile(channel)
        return ChannelAddress(
            channel_tentacle_id=channel.id,
            chat_type="dm",
            chat_id="",
            user_id=profile.channel_user_id,
        )

    def resolve_route(
        self,
        agent_id: str,
        model: str,
        effort: str | None,
        *,
        spell: str,
        offered: list[AgentRoute] | None = None,
    ) -> AgentRoute:
        """The offered route for (agent_id, model), with the requested effort
        validated against its model metadata — the shared gatekeeping of `summon` and
        `commission`. Both arrive as free strings, so this is where an unrouteable
        pair is caught; callers build from the returned route, never from the args.

        `offered` is the list to check against, defaulting to this channel's. A
        summon that crosses passes the far channel's, since that is who will be
        asked to run it."""
        offered = self.other_routes if offered is None else offered
        route = next(
            (
                route
                for route in offered
                if route.agent_id == agent_id and str(route.model) == model
            ),
            None,
        )
        if route is None:
            available = "\n".join(str(route) for route in offered) or "- (none)"
            raise GatewayRefusal(
                f"Invalid {spell} route (agent_id={agent_id!r}, "
                f"model={model!r}). Copy an agent_id and model exactly "
                f"from one of these routes:\n{available}"
            )
        if effort is not None and effort not in route.meta.efforts:
            raise GatewayRefusal(
                f"Route (agent_id={agent_id!r}, model={model!r}) does "
                f"not accept effort {effort!r}; it supports "
                f"{'/'.join(route.meta.efforts)}. Pick one of those, or omit "
                f"effort."
            )
        return route

    async def resolve_attachments(self, segments: list[MessageSegment]) -> bool:
        """Authorize stored IDs and replace agent paths before recording a send."""
        attachments = [
            segment for segment in segments if isinstance(segment, FileSegment)
        ]
        if not attachments:
            return False
        files = self.files

        async def resolve(segment: FileSegment) -> None:
            data = segment.data
            if isinstance(data, HabitatFileData):
                raise GatewayRefusal(
                    "Supply a file path or file_id. Core determines the source habitat."
                )
            if isinstance(data, StoredFileData):
                async with files.stored(data.file_id, owner_id=self.owner_id):
                    return
            invocation = self.invocation
            if invocation is None or invocation.owner_id != self.owner_id:
                raise GatewayRefusal(
                    "File paths require an active workspace. Supply an owned file_id instead."
                )
            invocation.interruption.check()
            source = invocation.workspace.reference(data.file)
            async with invocation.workspace.open_file(source):
                invocation.interruption.check()
                segment.data = source

        try:
            async with asyncio.TaskGroup() as tasks:
                for segment in attachments:
                    tasks.create_task(resolve(segment))
        except* (GatewayRefusal, OSError, ValueError, HabitatError) as errors:
            error = errors.exceptions[0]
            if isinstance(error, GatewayRefusal):
                raise error from None
            raise GatewayRefusal(
                "Attachment unavailable. Check the workspace file path or owned file_id."
            ) from error
        return True

    async def send_group(
        self,
        target: ChannelAddress,
        index: int,
        group: FileSegment | list[MessageSegment],
        reply_to: str | None,
    ) -> Delivery:
        channel = self.channels[target.channel_tentacle_id]
        match group:
            case FileSegment(data=StoredFileData() | HabitatFileData() as source):
                async with self.files.open_attachment(
                    source,
                    owner_id=self.owner_id,
                    invocation=self.invocation,
                ) as attachment:
                    message_id = await channel.ink.send_file(
                        target, attachment, reply_to=reply_to
                    )
                if not message_id:
                    raise GatewayRefusal("The channel did not confirm the file upload.")
                return {
                    "kind": "file",
                    "segment_index": index,
                    "filename": attachment.name,
                    "platform_id": message_id,
                }
            case FileSegment():
                raise GatewayRefusal("An attachment must be resolved before delivery.")
            case list():
                if reply_to:
                    group.insert(0, ReplySegment(data={"id": reply_to}))
                message_id = await channel.feelers.segments.present(target, group)
                if not message_id:
                    raise GatewayRefusal("The channel did not confirm the message.")
                return {
                    "kind": "message",
                    "segment_index": index,
                    "platform_id": message_id,
                }

    async def send_attachments(
        self,
        target: ChannelAddress,
        segments: list[MessageSegment],
        reply_to: str | None,
    ) -> DeliveryResult:
        """Deliver a mixed message in order, opening each file only for its upload."""
        channel = self.channels[target.channel_tentacle_id]
        result = DeliveryResult()
        if isinstance(channel.config, FastapiChannelConfig):
            # The console receives the file references through its thread socket.
            return result
        for index, group in delivery_groups(segments):
            try:
                delivery = await self.send_group(target, index, group, reply_to)
            except RunInterrupted:
                raise
            except Exception as error:
                if isinstance(error, GatewayRefusal | NotImplementedError):
                    reason = str(error)
                else:
                    logger.exception("Channel delivery failed at segment %d", index)
                    reason = "Delivery could not be confirmed. Check the destination before retrying."
                if not result.deliveries:
                    raise GatewayRefusal(reason) from error
                result.failure = {"segment_index": index, "reason": reason}
                break
            result.deliveries.append(delivery)
        return result

    async def resolve_send(self, destination: SendTarget) -> ChannelAddress | None:
        """The address a send delivers to, or None for this conversation itself.

        Being in their direct messages already stops a `scheme` — nowhere to move
        the conversation to — but never a send: that *is* where it was asked to go,
        so it lands here rather than being refused."""
        if isinstance(destination, HereTarget):
            return None
        source = self.conversation_address
        local = destination.channel is None or (
            source is not None and destination.channel == source.channel_tentacle_id
        )
        if local and self.private_blocked_by == "already_private":
            return None
        return await self.direct_destination(destination)

    def native_turn(self, session_id: str) -> OctomateSession:
        """Use the matching observation for this move, or keep the unbound caller."""
        if self.agents is None:
            return self
        agent = self.agents[self.current_agent_id]
        observed = agent.octomate.gateway.native_session(
            agent.id, session_id, owner_id=self.owner_id
        )
        return observed or self

    async def attach_native_thread(self, session_id: str) -> None:
        """Bind a native call to the thread its own session is filed under, as
        Trunkline's thread operations bind theirs, so a spell it casts acts on that
        history. The caller must own the thread and have written to it."""
        profile = self.user_profile
        if not self.native:
            raise RuntimeError("only a native session with a sender binds a thread")
        key = self.thread_id or ThreadKey(
            channel_tentacle_id=self.current_agent_id,
            chat_type="thread",
            chat_id=session_id,
        )
        thread = await self.threads.get(key, with_messages=False, user_id=self.owner_id)
        if thread is None or thread.kind != "native_thread":
            raise GatewayRefusal(
                "Octomate holds no uploaded history for this session yet. Finish a "
                "turn with Octomate's hooks installed, then teleport again."
            )
        if thread.owner_id != self.owner_id:
            raise PermissionError("Only the thread owner may control this task")
        if thread.key.chat_id != session_id:
            raise GatewayRefusal(
                "The teleport session does not match the calling thread."
            )
        if self.conversation_id is not None:
            return
        self.thread_id = thread.id
        if thread.active_agent_tentacle_id is not None:
            self.current_agent_id = thread.active_agent_tentacle_id
        self.conversation_address = thread.key.address(profile.channel_user_id)

    def thread_operation(self) -> DrivenGatewaySignal:
        """Package a validated user action for the graph's existing-thread entry."""
        if (
            self.thread_id is None
            or self.conversation_address is None
            or not isinstance(self.decision, SummonDecision | TeleportDecision)
        ):
            raise ValueError(
                "A thread operation requires a thread, user and validated decision."
            )
        return DrivenGatewaySignal(
            thread_id=self.thread_id,
            source=self.conversation_address,
            agent_id=self.current_agent_id,
            user_profile=self.user_profile,
            decision=self.decision,
            owner_id=self.owner_id,
        )

    def native_handoff(self) -> NativeGatewaySignal:
        """Consume a native decision immediately so turn completion cannot repeat it."""
        decision = self.decision
        if not self.native:
            raise RuntimeError("A native handoff requires a native session")
        if not isinstance(decision, SchemeDecision | TeleportDecision):
            raise RuntimeError(
                "A native handoff requires a scheme or teleport decision"
            )
        self.decision = None
        return NativeGatewaySignal(
            decision=decision,
            agent_id=self.current_agent_id,
            user_profile=self.user_profile,
            owner_id=self.owner_id,
            source_conversation_id=self.conversation_id,
            source=self.conversation_address
            or ChannelAddress(
                channel_tentacle_id=self.current_agent_id,
                chat_type="dm",
                chat_id="",
                user_id=NATIVE_CHANNEL_USER_ID,
            ),
        )

    @overload
    async def inspect(
        self,
        reveal: Literal["routes"],
        channel: str | None = None,
        inside: str | None = None,
    ) -> list[AgentRoute]: ...

    @overload
    async def inspect(
        self,
        reveal: Literal["destinations"],
        channel: str | None = None,
        inside: str | None = None,
    ) -> list[ChannelAddress]: ...

    async def inspect(
        self,
        reveal: InspectFacet,
        channel: str | None = None,
        inside: str | None = None,
    ) -> list[AgentRoute] | list[ChannelAddress]:
        """Reveal current or selected-channel routes or addresses.

        Only the requested facet is computed. Destinations with no channel are the
        suggested addresses; with one they are a level of that channel, the top
        or what `inside` holds, as `list_addresses` lists it. Neither limits which
        addresses execution can validate.
        """
        if reveal == "destinations" and channel is not None:
            return await self.list_addresses(channel, inside)
        if inside is not None:
            raise GatewayRefusal(
                "`inside` opens a place listed by `destinations` for a channel."
            )
        if channel is not None:
            if reveal != "routes":
                raise GatewayRefusal(
                    "Only routes and destinations can be inspected for a "
                    "specific channel."
                )
            target = self.channels.get(channel)
            if target is None:
                raise GatewayRefusal(f"No connected channel {channel!r}.")
            await self.channel_profile(target)
            return [
                route
                for route in self.routes.get(channel, [])
                if route.agent_id != self.current_agent_id
            ]
        match reveal:
            case "routes":
                return self.other_routes
            case "destinations":
                return await self.destinations()

    async def summon(
        self,
        *,
        agent_id: str,
        model: str,
        hint: str,
        reason: str,
        brief: str,
        destination: ChannelAddress | None = None,
        effort: str | None = None,
        project: str | None = None,
    ) -> str | ChannelAddress:
        """Hand over here, or open independent work at a destination.

        Without a destination, record the decision for this turn's graph. With
        one, validate and open a thread, then kick a separate summon there. The
        graph creates its ledger, project workspace and handoff. Return the new
        address without waiting for the agent; the source decision stays put.
        Native sessions need a destination, but no uploaded history.
        """
        if self.preferences is not None:
            choice = self.preferences.agents.get(agent_id)
            if isinstance(choice, str):
                raise GatewayRefusal(choice)
        if destination is None:
            if agent_id == self.current_agent_id:
                raise GatewayRefusal(
                    f"Cannot summon yourself {self.current_agent_id!r}. "
                    f'Call `{GatewayTool.INSPECT.mcp_name}` with `reveal="routes"` to choose another agent.'
                )
            if refusal := self.summon_unavailable:
                raise GatewayRefusal(refusal)
            if project is not None:
                raise GatewayRefusal("A summon naming a project needs a destination.")
            routes = self.other_routes
        else:
            routes = await self.inspect(
                "routes", channel=destination.channel_tentacle_id
            )
        route = self.resolve_route(
            agent_id, model, effort, spell="summon", offered=routes
        )
        decision = SummonDecision(
            agent_id=route.agent_id,
            model=route.model,
            effort=effort,
            hint=hint,
            reason=reason,
            brief=brief,
        )
        if destination is None:
            self.decision = decision
            return f"Summoning {route.agent_id} ({route.model}) to take over here."
        destination = await self.prepare_address(destination)
        channel = self.channels[destination.channel_tentacle_id]
        profile = await self.channel_profile(channel)
        if profile.channel_tentacle_id != channel.id:
            profile = UserProfile(
                channel_tentacle_id=channel.id,
                channel_user_id=destination.user_id,
                user_id=profile.user_id,
                name=profile.name,
                nickname=profile.nickname,
            )
        if project is not None:
            registered = await self.projects.get(self.owner_id, name=project)
            if registered is None or not registered.enabled:
                raise GatewayRefusal(
                    f"No project called {project!r} is registered here. "
                    "Use `projects_list` to discover available projects."
                )
        try:
            opened = await channel.start_thread(destination, hint)
        except ValueError as error:
            raise GatewayRefusal(str(error)) from error
        self.nerves.signals.dispatch(
            AgentTopic(decision.agent_id),
            SummonSignal(
                decision=decision,
                destination=opened,
                agent_id=self.current_agent_id,
                user_profile=profile,
                owner_id=self.owner_id,
                source_conversation_id=self.conversation_id,
                project=project,
            ),
        )
        return opened

    async def teleport(
        self,
        *,
        hint: str,
        destination: ChannelAddress | None = None,
        new_thread: bool = True,
        project: str | None = None,
        resume: bool = False,
        prompt: str | None = None,
    ) -> TeleportDecision:
        """Validate and record a teleport decision — the same agent continuing
        somewhere else, its history with it. How the move happens is the graph's:
        the run ends on the decision and the Teleport node performs it.

        A thread about a project carries it: the graph lands the move in a thread
        about the same project, with the work as it stands, so a teleport never
        switches one and naming a project there is refused. A `project` binds a
        thread about none: the thread landed in — a new sub-thread or crossing,
        or this thread when `new_thread` is false, the one case a teleport may
        stay put. The project is validated here, where a refusal
        reaches the model; the binding itself is the graph's, on the thread that
        turns out to be landed in. Binding is a trust act (a project's own
        `AGENTS.md` reaches the agent as instructions), so it takes a registered
        user; only a thread binds, so staying put is refused for a DM or a group,
        before allocating a destination.

        Native history requires a stored thread and a runtime that can import its
        uploaded transcript."""
        agent_id = self.current_agent_id
        if self.native and (reason := self.teleport_unavailable):
            raise GatewayRefusal(reason)
        destination = destination or self.conversation_address
        if destination is None:
            raise GatewayRefusal("Teleport requires a destination address.")
        if self.native and not new_thread:
            raise GatewayRefusal("Native teleport requires a new destination.")
        if self.native and project is not None:
            raise GatewayRefusal(
                "A native teleport keeps the project its session is about."
            )
        if project is not None:
            if self.thread_id is None:
                raise RuntimeError(
                    "a teleport naming a project needs the thread this turn is in"
                )
            thread = await self.threads.get(self.thread_id)
            if thread is None:
                raise RuntimeError(f"thread {self.thread_id} vanished")
            if thread.project_id is not None:
                current = await self.projects.get(
                    self.owner_id, project_id=thread.project_id
                )
                if current is None:
                    raise GatewayRefusal("Project not found")
                raise GatewayRefusal(
                    f"This thread is about {current.name!r}, and a teleport carries "
                    "it: the thread you land in is about the same project, with the "
                    "work as it stands. A teleport never switches projects, so omit "
                    "`project`."
                )
            if not new_thread and thread.kind not in ATTRIBUTABLE_KINDS:
                raise GatewayRefusal(
                    f"This conversation is a {thread.kind}, and a DM or a group chat "
                    "outlives every project in it — only a thread binds. Teleport "
                    f"with `new_thread=true` to open one about {project!r}."
                )
        if not new_thread:
            if destination != self.conversation_address:
                raise GatewayRefusal("Only the current conversation can be reused.")
            if project is None:
                raise GatewayRefusal(
                    "A teleport that stays put is you carrying on. Name a project to "
                    "bind this thread to, or somewhere to go."
                )
        else:
            source = self.conversation_address
            if source is not None and source.shared and destination != source:
                raise GatewayRefusal(
                    "Shared history may only move into a sub-thread of the current chat."
                )
            destination = await self.prepare_address(destination)
        if new_thread and (self.native or destination != self.conversation_address):
            route = next(
                (
                    route
                    for route in self.routes.get(destination.channel_tentacle_id, [])
                    if self.can_carry_teleport(route.agent_id)
                ),
                None,
            )
            if route is None:
                channel = self.channels[destination.channel_tentacle_id]
                raise GatewayRefusal(
                    f"{channel.name} has no agent that can import this native history."
                    if self.native
                    else f"{channel.name} does not run {self.current_agent_id}, and "
                    f"a teleport keeps its agent. Stay here, or "
                    f"use `{GatewayTool.SUMMON.mcp_name}` to select an agent it does run."
                )
            agent_id = route.agent_id
        if reason := self.teleport_unavailable:
            raise GatewayRefusal(reason)
        if project is not None:
            registered = await self.projects.get(self.owner_id, name=project)
            if registered is None or not registered.enabled:
                raise GatewayRefusal(
                    f"No project called {project!r} is registered here. "
                    "Use `projects_list` to discover available projects."
                )
        decision = TeleportDecision(
            agent_id=agent_id,
            hint=hint,
            destination=destination,
            new_thread=new_thread,
            project=project,
            resume=resume,
            prompt=prompt,
        )
        self.decision = decision
        return decision

    async def scheme(
        self,
        *,
        hint: str,
        brief: str,
        destination: SchemeTarget = DIRECT_TARGET,
    ) -> str:
        """Validate and record a scheme decision, returning the sentence the
        scheming agent is told. The move itself is the graph's, after the turn."""
        address = await self.direct_destination(destination)
        self.decision = SchemeDecision(hint=hint, brief=brief, destination=address)
        return f"Taking this to your direct messages on {address.channel_tentacle_id}."

    async def commission(
        self,
        *,
        conversations: ConversationManager,
        commission_timeout: float = COMMISSION_TIMEOUT,
        parent_id: UUID7,
        parent_run_id: str | None,
        parent_tool_call_id: str | None,
        name: str,
        agent_id: str,
        model: str,
        brief: str,
        effort: str | None = None,
    ) -> str:
        if self.agents is None or self.invocations is None:
            raise RuntimeError("Accomplice runs need agents and an invocation manager")
        if self.thread_id is None or self.conversation_address is None:
            raise RuntimeError("Accomplice runs need a thread and an address")
        if not name.strip():
            raise GatewayRefusal("Give the accomplice a short, mnemonic name.")
        if agent_id == self.current_agent_id:
            raise GatewayRefusal(
                f"Cannot commission yourself {self.current_agent_id!r}. "
                f'Call `{GatewayTool.INSPECT.mcp_name}` with `reveal="routes"` to choose another agent.'
            )
        route = self.resolve_route(agent_id, model, effort, spell="commission")
        child = await conversations.ensure(
            self.thread_id,
            agent_tentacle_id=agent_id,
            subagent_id=name,
            model=route.model,
            name=name,
            parent_conversation_id=parent_id,
        )
        if child.parent_conversation_id != parent_id:
            raise GatewayRefusal(f"{name!r} is already in use. Choose a new name.")
        if child.runs:
            raise GatewayRefusal(
                f"{name!r} is already in use. Call `{GatewayTool.WHISPER.mcp_name}` "
                "with that name to continue the work, or choose a new name for a separate task."
            )
        return await self.run_accomplice(
            conversations=conversations,
            commission_timeout=commission_timeout,
            parent_run_id=parent_run_id,
            parent_tool_call_id=parent_tool_call_id,
            child=child,
            run_name="commission",
            prompt=brief,
            model=route.model,
            effort=effort,
        )

    async def whisper(
        self,
        *,
        conversations: ConversationManager,
        commission_timeout: float = COMMISSION_TIMEOUT,
        parent_id: UUID7,
        parent_run_id: str | None,
        parent_tool_call_id: str | None,
        name: str,
        message: str,
    ) -> str:
        if self.agents is None or self.invocations is None:
            raise RuntimeError("Accomplice runs need agents and an invocation manager")
        if self.thread_id is None or self.conversation_address is None:
            raise RuntimeError("Accomplice runs need a thread and an address")
        hands = await conversations.subagents(parent_id)
        stored = next((hand for hand in hands if hand.subagent_id == name), None)
        if stored is None:
            names = ", ".join(sorted(hand.subagent_id for hand in hands))
            raise GatewayRefusal(
                f"No subagent named {name!r} in this conversation. "
                + (f"Existing subagents: {names}. " if names else "")
                + f"Use `{GatewayTool.COMMISSION.mcp_name}` to start a new task."
            )
        child = await conversations.ensure(
            self.thread_id,
            agent_tentacle_id=stored.agent_tentacle_id,
            subagent_id=name,
            parent_conversation_id=parent_id,
        )
        return await self.run_accomplice(
            conversations=conversations,
            commission_timeout=commission_timeout,
            parent_run_id=parent_run_id,
            parent_tool_call_id=parent_tool_call_id,
            child=child,
            run_name="whisper",
            prompt=message,
            model=None,
            effort=None,
        )


class GatewayManager(Manager):
    """The live Octomate sessions, one per turn, keyed by conversation id.

    In-process on purpose: a session is only meaningful while its turn is in
    flight, so a restart rightly forgets them all. An external runtime's tool call
    presents a conversation id, and this is where it finds the session of the turn
    driving it."""

    def __init__(self) -> None:
        # None holds a turn whose agent does not expose gateway spells.
        self.sessions: dict[UUID7, OctomateSession | None] = {}

    def register(self, session: OctomateSession) -> None:
        """Hold the conversation for `session`, first arrival only.

        Nothing else serialises turns of one conversation, so two can overlap; an
        external caller naming the conversation must find exactly one session, and
        a second run racing the first would otherwise have its calls land on the
        first's. So the second is refused outright rather than queued or ignored.
        """
        if session.conversation_id is None:
            raise ValueError("a registered Octomate session needs its conversation id")
        holder = self.sessions.get(session.conversation_id)
        if session.conversation_id in self.sessions and holder is not session:
            raise RuntimeError(
                f"conversation {session.conversation_id} already has a turn at the "
                "gateway; a second run on it is refused until that turn ends"
            )
        self.sessions[session.conversation_id] = session

    def unregister(self, session: OctomateSession) -> None:
        # Only its own entry — a session that was never registered (no conversation
        # id, or refused) removes nothing.
        if (
            session.conversation_id is not None
            and self.sessions.get(session.conversation_id) is session
        ):
            del self.sessions[session.conversation_id]

    def get(self, conversation_id: UUID7) -> OctomateSession | None:
        return self.sessions.get(conversation_id)

    @asynccontextmanager
    async def bind_invocation(self, invocation: Invocation) -> AsyncGenerator[None]:
        """A turn can use habitat paths only while its invocation is open."""
        session = self.get(invocation.conversation.id)
        if session is None:
            yield
            return

        async def unbind() -> None:
            async with session.sending:
                session.invocation = None

        session.invocation = invocation
        try:
            yield
        finally:
            await complete_on_cancel(unbind())

    def native_session(
        self, agent_id: str, session_id: str, *, owner_id: UUID7
    ) -> OctomateSession | None:
        """Match the runtime's thread id only within the authenticated agent and owner."""
        matched = None
        for session in self.sessions.values():
            match session:
                case OctomateSession(
                    native=True,
                    current_agent_id=agent,
                    conversation_address=ChannelAddress(
                        channel_tentacle_id=channel, chat_id=chat
                    ),
                ) if agent == channel == agent_id and chat == session_id:
                    if session.owner_id != owner_id:
                        raise GatewayRefusal(
                            "Only the thread owner may control this task"
                        )
                    if matched is not None:
                        raise GatewayRefusal(
                            "More than one turn matches this native session."
                        )
                    matched = session
        return matched

    @staticmethod
    def available_routes(
        channels: dict[str, ChannelTentacle[Any, Any]],
        agents: dict[str, AgentTentacle[Any, Any]],
        preferences: ResolvedPreferences | None = None,
    ) -> dict[str, list[AgentRoute]]:
        """Offer the selected providers' models in each channel's binding order."""
        routes = {
            name: agent.routes(
                preferences.catalogs[agent.id] if preferences else agent.catalog
            )
            for name, agent in agents.items()
        }
        return {
            channel_id: [
                route
                for agent_id in dict.fromkeys(channel.agent_ids)
                for route in routes.get(agent_id, [])
            ]
            for channel_id, channel in channels.items()
        }

    @asynccontextmanager
    async def driving(
        self,
        session: OctomateSession | None,
        *,
        conversation_id: UUID7 | None = None,
    ) -> AsyncGenerator[None]:
        """The registration span of one driven turn: external tool calls reach
        `session` only while the run that mounted it is in flight, and a second
        turn of the same conversation is refused at the door. A caller without
        gateway spells supplies its conversation id to hold the same guard
        without exposing a gateway session. Calls with neither remain untracked.
        """
        if session is not None and session.conversation_id is not None:
            if (
                conversation_id is not None
                and conversation_id != session.conversation_id
            ):
                raise ValueError("gateway session belongs to another conversation")
            conversation_id = session.conversation_id
            self.register(session)
        elif conversation_id is not None:
            if conversation_id in self.sessions:
                raise RuntimeError(
                    f"conversation {conversation_id} already has a turn at the "
                    "gateway; a second run on it is refused until that turn ends"
                )
            self.sessions[conversation_id] = None
        try:
            yield
        finally:
            if session is not None and session.conversation_id is not None:
                self.unregister(session)
            elif (
                conversation_id is not None
                and self.sessions.get(conversation_id) is None
            ):
                self.sessions.pop(conversation_id, None)
