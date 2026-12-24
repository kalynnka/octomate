"""The gateway as MCP: the routing spells, served to agent runtimes.

One family on the server `octomate.mcp.server` composes. Its tools are typed functions whose
contracts and schemas are shared by all runtimes, so no two runtimes read two different tools; all that differs is the session
a call runs against, which each tool resolves through its declared FastMCP dependency.
The mounting side supplies a fixed session resolver for an in-process turn, or a
per-request lookup for a server that answers over HTTP.

Refusals are spoken as the model reads them: the `GatewayRefusal` policy raises
becomes a `ToolError` carrying the same sentence, as it becomes a `ModelRetry` for
Inkling, so every runtime corrects from one wording.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Annotated

from fastmcp import FastMCP
from fastmcp.dependencies import Depends
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_context
from fastmcp.server.transforms import Namespace
from fastmcp.tools import ToolResult
from octomate_protocol.gateway import GATEWAY_NAMESPACE, GatewayTool
from pydantic import Field, TypeAdapter

from octomate.events import MessageSentEvent
from octomate.managers.conversation import ConversationManager
from octomate.managers.gateway import GatewayRefusal, OctomateSession
from octomate.managers.thread import ThreadManager
from octomate.nerve import AgentTopic, Nerves
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.segments import MessageSegment
from octomate.schemas.triage import (
    DIRECT_TARGET,
    HERE_TARGET,
    DeliveryResult,
    HandoffBrief,
    InspectFacet,
    SchemeTarget,
    SendResult,
    SendTarget,
)
from octomate.types.json import JsonObject

# What a runtime a tool result cannot suspend is told: the decision is recorded, its
# turn is interrupted on it, and the graph performs the move and resumes it there.
TELEPORT_RECORDED = (
    "Teleporting — this turn ends here; you continue over there, with your context "
    "intact."
)
# What a native session is told: it approved the call itself, so the move goes
# ahead, carrying its history to a driven session there; this one stays as it is.
NATIVE_TELEPORT_STARTED = (
    "Teleporting — this conversation continues at the destination, its history "
    "with it, in a session Octomate runs there. This session stays as it is."
)

# The header a served call names its turn's conversation with. It comes from a
# launch config Octomate itself wrote, never from the model.
CONVERSATION_HEADER = "X-Octomate-Conversation"

# The header a native session's static MCP config names its configured agent with —
# written once at install time, never per session. Attribution within the bearer's
# trust domain, not authentication: the bearer is what authenticates.
CLIENT_HEADER = "X-Octomate-Client"


GATEWAY_INSTRUCTION_TEMPLATE = """\
## Gateway — decide where this conversation goes and who handles it

These tools route the conversation. Handle the request yourself when you can.
Bring in another agent only if you lack a required capability or a specialist
would do the work substantially better. Length or technical language alone
doesn't justify delegation. If no route clearly fits, handle the request
yourself or ask the user to clarify.

### Who should reply to the user?
- **Another agent here.** Call `{summon}` without `destination` or with
  `destination=null`. The call confirms the handoff. When your turn ends, the
  other agent answers this request and handles follow-ups here. This handoff
  is unavailable in a group's main chat and in native sessions.
- **Another agent in a new thread.** Call `{summon}` with a parent address in
  `destination`. The call returns the new thread's address immediately. You
  keep this conversation and its history. Tell the user where to follow the
  work. The other agent starts from your `brief`, posts results and answers
  follow-ups in the new thread. Each call starts new work, so never repeat
  a successful call to check progress.
- **You, with a subagent's report.** Call `{commission}` in an active conversation.
  The call waits for the report and returns it to you. You answer the user and
  handle follow-ups here. No new user-facing thread opens.

Before calling either tool, use `{inspect}` with `reveal="routes"`. Omit `channel`
for a handoff here or a subagent report. For a new thread, set `channel` to the
destination's `channel_tentacle_id`. Choose another agent and copy its `agent_id`
and `model` exactly from the same route. Set `effort` only if the user explicitly
requested a level the model supports. Write a self-contained `brief`.

For either form of `{summon}`, give a short user-facing `hint` and explain your
choice in `reason`. With `destination`, the `hint` opens the new thread and
`project` optionally selects its workspace. Omit `project` for a handoff here.
Native sessions can start a new thread without uploading history.

### Addresses and discovery
For `{teleport}`, `destination=null` uses the current address.
For `{teleport}` and `{summon}`, an explicit destination is a `ChannelAddress` carrying
`channel_tentacle_id`, `chat_type`, `chat_id`, `user_id`, and optional
`channel_thread_id` and `shared` visibility. Use known identifiers and preserve
visibility. `user_id` must match the requesting user's linked identity on that
channel. When no current conversation is attached, supply an explicit address.

`{inspect}` with `reveal="destinations"` suggests addresses without creating anything.
For Trunkline destinations, omit `channel` and `inside`. Use the suggested address
with `chat_type="thread"` and `channel_thread_id=null`. Trunkline accepts `channel`
for `reveal="routes"` only.

On channels that support browsing, add `channel` to list one level at a time.
Pass an address's `metadata.inside` as `inside` to open it. An address without
`metadata.inside` can host a new thread unless `metadata.barred` says otherwise.
You can also supply a known address directly. Address discovery is optional.
Each operation validates the address independently.
For `{teleport}`, `new_thread=true` is the default. To create a thread, use
`channel_thread_id=null`. An existing thread cannot contain another thread.

### `{teleport}` — relocate yourself
Move this conversation into a new thread that *you* keep handling, carrying
everything said so far. Use it for multi-step or long-running work that deserves its
own thread but that you are the right one to do — no other agent involved.
Omit `destination` or use null for the current address, or supply another address.
Teleport requires attached conversation history that the agent can copy, and the
destination must support continuing that agent. Shared history can only move into
a sub-thread of the current chat; moving to another address requires a private
source. If a requested new thread cannot be created, the move fails without
silently continuing at its parent.

To work on a project, add `project` (a name from `projects_list`).
The thread uses its persistent volume directly. Git operations belong to the agent.
A thread about no project runs in a throwaway tree, so do this before
you start work, not after. From inside a thread, use `destination=null`,
`new_thread=false` and `project` to bind this one without opening another.
Binding the current thread always resumes your work in its project workspace.
Staying put requires a project; a thread binds once, and a different project is
a different thread. Native sessions must move into a new thread.

### `{scheme}` — take it to the user privately
Continue one-to-one with the person who asked, in their direct messages: for work that
is theirs alone, or that does not belong in front of the group. Whoever already handles
their direct messages picks it up, so write `brief` self-contained — it may not be you,
and they may lack this context. `hint` opens the conversation over there and is the
first thing they read; nothing is posted here, so close out your own reply by saying
the work is moving, not what it is. Its destination is a target object with
`kind="dm"`, optionally naming a connected `channel` ID for the user's linked
account there. Omitting the destination uses this channel's DM; that local move
requires a shared source. Another connected channel's DM can also be selected
from a private source. The tool refuses unsupported or unlinked destinations.
"""


HANDOFF_INSTRUCTION = """

### Writing a brief
Follow any applicable handoff skill or runtime instructions. A handoff or move
to direct messages requires a self-contained brief of at most 8,000 characters.
Include the user's goal and constraints, relevant project details, decisions and
reasons, progress, failed attempts, the next step and what counts as done.
For optional background, cite a history row ID or `#msg:<id>` handle and give
search terms. History previews may be incomplete.
"""


def handoff_instructions() -> str:
    return HANDOFF_INSTRUCTION


SEND_INSTRUCTION_TEMPLATE = """\

### `{send}` — deliver something now, without ending your turn
Use this for a separate update, intermediate result or file. Check `status` before
reporting success. `published` means the thread recorded the message. `delivered`
means the channel confirmed delivery. On a `partial` error, check `deliveries` and
`failure.segment_index` for the first unconfirmed input segment. Check the
destination before retrying. Never resend confirmed segments or repeat the update
in your final reply.

`destination` defaults to a target object with `kind="here"`. Use `kind="dm"`
to send a private message to the person who asked. Report the DM's actual status.
You keep this conversation.
Use `{scheme}` when the work itself should continue privately. Asking for
`dm` while already in that person's direct messages is fine — it lands here.
A DM target can name a connected `channel` ID to reach their linked account there.
If no current conversation is attached, that channel must be explicit. Use the
selected address's `channel_tentacle_id` as `channel`; the recipient is resolved
from the user's linked profile.
If the requested DM cannot be opened, the call fails without delivering the message.

To quote a message in the destination conversation, look for `#msg:<id>` on
the target message itself. If absent, explain in plain text that you cannot
quote it. Never substitute a history row ID or another message's handle.
Otherwise, put a `reply` segment first and copy the full handle into `data.id`,
including the `#msg:` prefix.
To mention someone, use an `at` segment with their user ID.
"""


def gateway_instructions(tool_name: Callable[[GatewayTool], str]) -> str:
    """The gateway's routing instruction, each spell rendered by the caller's own tool
    naming — the identity for Inkling, `gateway_…` on the served server — so every
    agent reads one contract under the names its runtime lists the tools by."""
    names = {
        "inspect": tool_name(GatewayTool.INSPECT),
        "summon": tool_name(GatewayTool.SUMMON),
        "teleport": tool_name(GatewayTool.TELEPORT),
        "scheme": tool_name(GatewayTool.SCHEME),
        "send": tool_name(GatewayTool.SEND),
        "commission": tool_name(GatewayTool.COMMISSION),
        "whisper": tool_name(GatewayTool.WHISPER),
    }
    return (
        GATEWAY_INSTRUCTION_TEMPLATE.format(**names)
        + SEND_INSTRUCTION_TEMPLATE.format(**names)
        + COMMISSION_INSTRUCTION_TEMPLATE.format(**names)
    )


COMMISSION_INSTRUCTION_TEMPLATE = """\

### `{commission}` — get a report for your reply
Give each subagent a short, distinct `name`. It cannot see this chat or ask the
user questions. Include the goal, relevant context and expected result in `brief`.
Several `{commission}` calls in one reply can run concurrently. Some clients let
the user inspect subagent activity and conversations.

### `{whisper}` — follow up with a subagent
Use the existing `name` to continue a subagent's work in this conversation.
Include essential updates and any context it needs to act.
"""


def spoken[**SpellP, SpellT](
    spell: Callable[SpellP, Awaitable[SpellT]],
) -> Callable[SpellP, Awaitable[SpellT]]:
    """A spell with its refusal spoken as the model reads it: a `ToolError` carrying
    the gateway's sentence verbatim, as `ModelRetry` does for Inkling. A refusal is
    ordinary traffic, not a failure, and is logged as such — anything else that
    escapes a spell is a real error and keeps FastMCP's own handling."""

    @wraps(spell)
    async def cast(*args: SpellP.args, **kwargs: SpellP.kwargs) -> SpellT:
        try:
            return await spell(*args, **kwargs)
        except GatewayRefusal as refusal:
            raise ToolError(str(refusal), log_level=logging.INFO) from refusal

    return cast


def caller_thread(hook_session_id: str | None = None) -> str | None:
    """Resolve the native session from Codex metadata or the teleport hook."""
    request = get_context().request_context
    meta = request.meta if request is not None else None
    match meta:
        case {"threadId": str() as thread_id} if thread_id:
            if hook_session_id and hook_session_id != thread_id:
                raise GatewayRefusal(
                    "The teleport session does not match the calling thread."
                )
            return thread_id
        case _:
            return hook_session_id or None


def gateway_mcp(
    resolve_session: Callable[[], Awaitable[OctomateSession]],
    thread_manager: ThreadManager,
    nerves: Nerves,
    *,
    conversations: ConversationManager,
) -> FastMCP:
    """Create an MCP server with the gateway's spells.

    `resolve_session` supplies each tool's FastMCP dependency: a fixed session for
    a server mounted in-process for one turn, or a per-request lookup over HTTP.
    `thread_manager` is the ledger a delivering spell writes through. `nerves` is how
    an unobserved native session dispatches a teleport or scheme.
    """
    mcp = FastMCP(GATEWAY_NAMESPACE, transforms=[Namespace(GATEWAY_NAMESPACE)])

    async def native_handoff(session: OctomateSession) -> None:
        signal = session.native_handoff()
        if session.reflex is not None:
            await session.reflex.reconcile(signal)
        else:
            nerves.signals.dispatch(AgentTopic(signal.agent_id), signal)

    @mcp.tool(
        name=GatewayTool.INSPECT,
        annotations={"readOnlyHint": True},
    )
    @spoken
    async def inspect(
        reveal: InspectFacet,
        channel: str | None = None,
        inside: str | None = None,
        # Depends declares injection; FastMCP resolves it separately for each call.
        session: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> str:
        """Reveal one facet of what this conversation can reach.

        Args:
            reveal: `routes` lists agents and models. `destinations` suggests addresses.
                Each operation validates its destination independently.
            channel: For `routes`, omit this to use the current channel's agents.
                To start a new thread, inspect routes with the destination's
                `channel_tentacle_id`, including for Trunkline.
                For Trunkline destinations, omit `channel` and `inside`. On channels
                that support browsing, pass the channel ID to list one level.
                An address without `metadata.inside` can host a new thread unless
                `metadata.barred` says otherwise.
            inside: For `destinations` with `channel`, the `metadata.inside` of a
                listed address, to list what that place holds. Omit it for the
                channel's top level.
        """
        if reveal == "destinations":
            addresses = await session.inspect("destinations", channel, inside)
            return (
                TypeAdapter(list[ChannelAddress]).dump_json(addresses).decode()
                if addresses
                else "- (none)"
            )
        # Lines, never the list: FastMCP renders an empty list as no content at all.
        return (
            "\n".join(
                str(one) for one in await session.inspect(reveal, channel, inside)
            )
            or "- (none)"
        )

    @mcp.tool(name=GatewayTool.SUMMON)
    @spoken
    async def summon(
        agent_id: str,
        model: str,
        hint: str,
        reason: str,
        brief: HandoffBrief,
        effort: str | None = None,
        destination: ChannelAddress | None = None,
        project: str | None = None,
        session: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> str | ChannelAddress:
        """Hand over here, or start another agent in a new independent thread.

        Omit `destination` to let the other agent answer this request and future
        messages here when your turn ends. Supply a parent address to keep this
        conversation and start independent work in a new thread. The call returns
        the address immediately. Results and follow-ups go to the new thread.
        Native sessions can supply a destination without uploading history.

        Args:
            agent_id: Copy the target agent ID exactly from a route returned
                with `reveal="routes"`.
            model: That route's model, copied exactly.
            hint: A short, user-facing note announcing the handoff, recorded with it.
            reason: One line on why this agent fits — recorded with the handoff, not
                shown to the user as the reply.
            effort: How hard the agent should think, from the effort levels the
                model metadata offers. Set it only when the user explicitly asked
                for a level; omitted, the agent's own default applies.
            destination: A parent address at which to create a new thread. Use the
                destination channel's routes and the requester's linked identity.
                Omit for an in-place handoff. Existing threads cannot be parents.
            project: A project for the new thread; requires a destination
                and a registered user. Omit for a throwaway workspace.
        """
        return await session.summon(
            agent_id=agent_id,
            model=model,
            hint=hint,
            reason=reason,
            brief=brief,
            effort=effort,
            destination=destination,
            project=project,
        )

    @mcp.tool(name=GatewayTool.TELEPORT)
    @spoken
    async def teleport(
        hint: str,
        destination: ChannelAddress | None = None,
        project: str | None = None,
        new_thread: bool = True,
        resume: bool = False,
        session_id: Annotated[
            str | None,
            Field(
                description="Filled in by Octomate's own hook for a session you "
                "were not started by Octomate in; leave it out."
            ),
        ] = None,
        session: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> str | JsonObject:
        """Continue this conversation yourself somewhere else; everything said so
        far comes with you. This turn ends on it, and your context is intact
        there.

        Args:
            hint: The short, user-facing thread-starter message.
            destination: The address at which to create a thread; omit for the
                current chat. The owning channel validates it independently of
                discovery and requires the requesting user's linked identity.
                Shared history stays under its current parent. Teleport requires
                attached history that the agent can copy.
            new_thread: Create a thread before continuing. Set false only to bind
                the current thread to a project without opening another one.
                Binding the current thread always resumes your work.
                For creation, the address must have no `channel_thread_id`.
            project: A project's name, copied exactly from `projects_list`,
                for a conversation about no project: the
                thread you land in is bound to it, and you resume in its workspace,
                where work is kept. A conversation about a project carries it
                wherever it goes, so omit this there.
            resume: Carry on working in a new thread at once, as after any tool
                call. Leave it false when the move is all that was asked: you
                continue when the user next writes there. Ignored when
                new_thread is false: binding the current thread always resumes.
        """
        if session.native and (thread_id := caller_thread(session_id)):
            session = session.native_turn(thread_id)
            await session.attach_native_thread(thread_id)
        decision = await session.teleport(
            hint=hint,
            destination=destination,
            new_thread=new_thread,
            project=project,
            resume=resume,
        )
        if session.native:
            await native_handoff(session)
            return NATIVE_TELEPORT_STARTED

        request = get_context().request_context
        meta = request.meta if request is not None else None
        if meta is not None and meta.get("defer_teleport") is True:
            return decision.metadata()
        return TELEPORT_RECORDED

    @mcp.tool(name=GatewayTool.SCHEME)
    @spoken
    async def scheme(
        hint: str,
        brief: HandoffBrief,
        destination: SchemeTarget = DIRECT_TARGET,
        session: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> str:
        """Continue this with the user one-to-one, in their direct messages.

        Whoever already handles that user's direct messages picks the work up — you do
        not choose them, and their direct messages keep the owner they had. Use it for
        work that is that person's alone, or that does not belong in front of the group.

        Args:
            hint: The short, user-facing line that opens the conversation over there,
                where they will read it before anything else. Say that the work is
                being picked up — not the brief, which is written for whoever answers.
            destination: A target object with `kind="dm"`. Omit `channel` for this
                channel's DM when moving from a shared source, or name another
                connected channel ID, including from a private source. The user's
                linked profile determines the recipient.
        """
        if session.native and (session_id := caller_thread()):
            session = session.native_turn(session_id)
        sentence = await session.scheme(hint=hint, brief=brief, destination=destination)
        if session.native:
            await native_handoff(session)
        return sentence

    @mcp.tool(name=GatewayTool.SEND, output_schema=SendResult.model_json_schema())
    @spoken
    async def send(
        segments: list[MessageSegment],
        destination: SendTarget = HERE_TARGET,
        session: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> ToolResult:
        """Send an update or file without ending your turn. Check the result.
        `published` records the message in the thread. `delivered` confirms channel
        delivery. For `partial`, check `deliveries` and `failure.segment_index` before
        retrying. Never resend confirmed segments or repeat the update in your final reply.

        Args:
            segments: What to deliver. A file segment takes an owned `file_id` or a
                `file` path in the active workspace. Relative paths start at the
                agent's working directory.
            destination: A target object with `kind="here"` (the default) or
                `kind="dm"`. A DM target can name a connected `channel` ID; omit
                it for this channel. With no current conversation, name a channel
                explicitly. When choosing from an inspected address, use its
                `channel_tentacle_id` as `channel`; the linked profile supplies the
                recipient. Report the actual status for a separate destination.
                If the requested DM cannot be opened, nothing is delivered;
                the message is never redirected to the current conversation.
        """
        address = await session.resolve_send(destination)
        target = address if address is not None else session.conversation_address
        if target is None:
            raise GatewayRefusal(
                "This session has no conversation of its own to land a send on — "
                'use a destination with kind="dm" and an explicit connected channel ID.'
            )
        channel = session.channels[target.channel_tentacle_id]
        async with session.sending:
            has_files = await session.resolve_attachments(segments)
            if address is not None:
                dm = await channel.open_dm(target.user_id)
                if dm is None:
                    raise GatewayRefusal(
                        f"{channel.name} could not open a direct message with "
                        f"{target.user_id!r}; nothing was delivered."
                    )
                target = dm
            delivery = (
                await session.send_attachments(target, segments)
                if has_files
                else DeliveryResult()
            )
            if delivery.failure is not None:
                segments = segments[: delivery.failure["segment_index"]]
            message = await thread_manager.record_outbound(
                target,
                agent_tentacle_id=session.current_agent_id,
                segments=segments,
                platform_message_id=delivery.platform_message_id,
                sender=channel.self_profile,
                owner_id=session.owner_id,
            )
            sent = MessageSentEvent(
                segments=segments,
                destination=target,
                thread_message_id=message.id,
                presented=delivery.platform_message_id is not None,
            )
            await session.publish(target, sent, private=address is not None)
        result = SendResult(
            status=delivery.status,
            thread_message_id=message.id,
            deliveries=delivery.deliveries,
            failure=delivery.failure,
        )
        return ToolResult(
            structured_content=result, is_error=result.failure is not None
        )

    def parent_call(session: OctomateSession) -> str | None:
        if session.conversation_id is None:
            raise ToolError("Accomplice tools require an active conversation.")
        request = get_context().request_context
        tool_call_id = (
            request.meta.get("tool_call_id")
            if request is not None and request.meta is not None
            else None
        )
        if tool_call_id is not None and (
            not isinstance(tool_call_id, str) or not tool_call_id
        ):
            raise ToolError(
                "The tool call id in request metadata must be a non-empty string."
            )
        return tool_call_id

    @mcp.tool(name=GatewayTool.COMMISSION)
    @spoken
    async def commission(
        name: str,
        agent_id: str,
        model: str,
        brief: str,
        effort: str | None = None,
        session: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> str:
        """Wait for a subagent's report, then reply to the user yourself.
        Requires an active conversation. You keep the conversation and handle
        follow-ups here. Clients may show subagent activity and conversations.

        Args:
            name: A short, distinctive name, e.g. `repo-audit`. Reuse it for follow-ups.
            agent_id: Copy the agent ID exactly from a route for this conversation
                (`reveal="routes"`, omit `channel`).
            model: That route's model, copied exactly.
            brief: The self-contained work order. The accomplice cannot see
                this conversation and has no user to ask, so give the
                goal, the relevant context and decisions, and what a
                finished result looks like.
            effort: How hard the accomplice should think, from the levels the
                model metadata offers. Set it only when the user
                explicitly asked for a level.
        """
        tool_call_id = parent_call(session)
        assert session.conversation_id is not None
        return await session.commission(
            conversations=conversations,
            parent_id=session.conversation_id,
            parent_run_id=None,
            parent_tool_call_id=tool_call_id,
            name=name,
            agent_id=agent_id,
            model=model,
            brief=brief,
            effort=effort,
        )

    @mcp.tool(name=GatewayTool.WHISPER)
    @spoken
    async def whisper(
        name: str,
        message: str,
        session: OctomateSession = Depends(resolve_session),  # noqa: B008
    ) -> str:
        """Continue a subagent's work by name in this conversation.

        Args:
            name: The name you gave the accomplice when you commissioned it.
            message: Include the follow-up task, essential context and updates.
                The subagent does not see this conversation.
        """
        tool_call_id = parent_call(session)
        assert session.conversation_id is not None
        return await session.whisper(
            conversations=conversations,
            parent_id=session.conversation_id,
            parent_run_id=None,
            parent_tool_call_id=tool_call_id,
            name=name,
            message=message,
        )

    return mcp
