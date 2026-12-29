"""Slash-command discovery, execution, and event fencing for DeepSeek Harness."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncGenerator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic_ai import AgentCapability, AgentRunResultEvent
from pydantic_ai.exceptions import AgentRunError
from uuid_utils.compat import uuid7

from octomate.events import (
    ActionBatchAnsweredEvent,
    ActionBatchEvent,
    MessageSentEvent,
)
from octomate.managers.invocation import Invocation
from octomate.schemas.commands import (
    CommandCatalog,
    CommandContext,
    CommandDescriptor,
    CommandError,
    CommandIntent,
    CommandOutcome,
    CommandResult,
)
from octomate.schemas.segments import TextSegment
from octomate.tentacles.agent import AgentDeps
from octomate.tentacles.deferred import DeferredSuspender
from octomate.tentacles.stream import ReactStreamEvent
from tentacles.deepseek.adapter import DeepseekRunAccumulator
from tentacles.deepseek.catalog import FORK_COMMAND, DeepseekCommandDescriptor
from tentacles.deepseek.compactions import DeepseekCompactions
from tentacles.deepseek.ink import TurnFrame
from tentacles.deepseek.wire import (
    CommandExecutionValue,
    PermissionPresetData,
    SessionAssistantFrame,
    StreamErrorFrame,
    text_of,
    user_message_of,
)

if TYPE_CHECKING:
    from tentacles.deepseek.base import DeepseekTentacle


class DeepseekCommands:
    """Own DeepSeek Harness command discovery, execution, and fenced event collection."""

    agent: DeepseekTentacle

    def __init__(self, agent: DeepseekTentacle) -> None:
        self.agent = agent

    async def probe(self, context: CommandContext) -> CommandCatalog:
        """Read the live session's registry without creating a session or turn."""
        conversation = context.conversation
        if conversation is None or not conversation.external_id:
            return CommandCatalog(
                context=context,
                status="unavailable",
                message="DSH command discovery requires an existing native session.",
            )
        async with contextlib.AsyncExitStack() as resources:
            if context.profile is None:
                try:
                    connection = await self.agent.ink.acquire(
                        session_id=conversation.external_id
                    )
                except AgentRunError, RuntimeError:
                    return CommandCatalog(
                        context=context,
                        status="unavailable",
                        message="The DSH Remote connection is not running.",
                    )
            else:
                name, mode = context.profile
                pool = self.agent.deps.habitats.pool(name)
                profile = await self.agent.deps.volumes.find_profile(
                    context.user_id, pool.type
                )
                if profile is None:
                    return CommandCatalog(
                        context=context,
                        status="unavailable",
                        message="No DSH profile exists in the selected habitat.",
                    )
                await resources.enter_async_context(profile())
                habitat = await resources.enter_async_context(
                    pool.acquire(
                        profile,
                        owner_id=context.user_id,
                        mode=mode,
                        thread_id=conversation.thread_id,
                        agent_id=self.agent.id if context.provider is None else None,
                    )
                )
                if habitat.mounts["home"] is None:
                    return CommandCatalog(
                        context=context,
                        status="unavailable",
                        message="No DSH profile exists in the selected habitat.",
                    )
                connection = await self.agent.ink.acquire(
                    habitat,
                    provider=self.agent.deps.providers.get(context.provider),
                    home=habitat.mounts["home"],
                    env=habitat.environment,
                    conversation_id=conversation.id,
                )
            entries = await connection.list_commands(conversation.external_id)
        descriptors = {entry.id: entry for entry in entries}
        descriptors["fork"] = descriptors.get("fork", FORK_COMMAND).model_copy(
            update={
                "unavailable_reason": FORK_COMMAND.unavailable_reason,
                "unavailable_kind": "unsupported",
            }
        )
        return CommandCatalog(
            context=context,
            status="ready",
            descriptors={
                entry.model_copy(
                    update={
                        "accepts_attachments": False,
                        "unavailable_reason": "Download session logs in the DSH web UI."
                        if entry.definition_id == "@deepseek-ai/dsh-session-log-export"
                        else entry.unavailable_reason,
                        "unavailable_kind": "unsupported"
                        if entry.definition_id == "@deepseek-ai/dsh-session-log-export"
                        else entry.unavailable_kind,
                    }
                )
                for entry in descriptors.values()
            },
        )

    def needs_invocation(self, descriptor: CommandDescriptor) -> bool:
        return isinstance(descriptor, DeepseekCommandDescriptor)

    async def execute(
        self,
        context: CommandContext,
        intent: CommandIntent,
        *,
        invocation: Invocation | None,
        deferred_suspender: DeferredSuspender | None = None,
        capabilities: Sequence[AgentCapability[AgentDeps]] | None = None,
    ) -> AsyncGenerator[CommandOutcome | ReactStreamEvent[str]]:
        """Own direct feedback and any immediate native turn in one command."""
        # Imported locally to avoid a circular import with tentacles.deepseek.base.
        from tentacles.deepseek.base import DeepseekBridgeContext

        conversation = context.conversation
        if conversation is None or not conversation.external_id:
            yield CommandError(
                status="unavailable",
                message="Start a DSH session before running commands.",
            )
            return
        if intent.attachments:
            yield CommandError(
                status="unsupported",
                message="DSH command attachments are not supported yet.",
            )
            return
        catalog = await self.agent.discover_commands(context)
        descriptor = {entry.id: entry for entry in catalog.descriptors}.get(
            intent.command_id
        )
        if not isinstance(descriptor, DeepseekCommandDescriptor):
            yield CommandError(
                status="stale", message="This command changed; refresh commands."
            )
            return
        session_id = conversation.external_id
        line = f"/{descriptor.name}"
        if intent.arguments:
            line += f" {intent.arguments}"
        if invocation is None:
            raise ValueError("This command requires a prepared invocation")
        model = invocation.model_name
        connection = await self.agent.ink.acquire(
            invocation.habitat,
            provider=invocation.provider,
            home=invocation.home,
            env=invocation.environment,
            cwd=str(invocation.cwd),
            additional_dirs=tuple(map(str, invocation.additional_dirs)),
            conversation_id=conversation.id,
            session_id=session_id,
        )
        async with (
            self.agent.conversation_locks.hold(str(conversation.id)),
            self.agent.driving(session_id),
            contextlib.AsyncExitStack() as resources,
        ):
            conversation = await self.agent.deps.conversations.get(
                conversation.id, with_runs=False
            )
            if await self.agent.deps.conversations.latest_cwd(conversation.id) != Path(
                invocation.cwd
            ):
                raise ValueError(
                    "DeepSeek cannot resume a session in a different or unverified workspace"
                )
            permission_mode = conversation.permission_mode or invocation.permission_mode
            if model is not None:
                await connection.select_model(
                    session_id,
                    model,
                    reasoning_effort=invocation.effort,
                )
            if permission_mode is not None:
                await connection.set_permission_mode(session_id, permission_mode)
            queue = await connection.subscribe(session_id)
            resources.push_async_callback(connection.unsubscribe, session_id)
            self.agent.bridge_contexts[session_id] = DeepseekBridgeContext(
                conversation=conversation,
                session_allowed=set(conversation.allowed_tools),
                interactive=True,
                suspender=deferred_suspender,
                frames=queue,
            )
            resources.callback(self.agent.bridge_contexts.pop, session_id, None)
            execution = await connection.execute_command(session_id, line)
            if execution is None:
                yield CommandError(
                    status="stale",
                    message="DSH no longer recognizes this command; refresh commands.",
                )
                return
            async with contextlib.aclosing(
                self.events(context, execution, queue)
            ) as events:
                async for event in events:
                    yield event

    async def events(
        self,
        context: CommandContext,
        execution: CommandExecutionValue,
        queue: asyncio.Queue[TurnFrame],
    ) -> AsyncGenerator[CommandOutcome | ReactStreamEvent[str]]:
        """Fence direct results by command ID, and record only an actual native turn.

        Immediate producers such as plan open their turn before command/done.
        Waiting for that record also drains events buffered behind the HTTP reply.
        Goal continuations need a longer lifecycle and are excluded from discovery.
        """
        conversation = context.conversation
        if conversation is None or conversation.external_id is None:
            raise ValueError("DSH command events require an active native session")
        accumulator = DeepseekRunAccumulator(
            conversation_id=conversation.id,
            context_window=await self.agent.deps.conversations.latest_context_window(
                conversation.id
            ),
        )
        compactions = DeepseekCompactions(
            self.agent.deps.conversations, conversation, conversation.external_id
        )
        entered = False
        settled = False
        run_id = str(uuid7())
        while not settled or (accumulator.turn_started and not accumulator.turn_ended):
            frame = await queue.get()
            if isinstance(frame, ActionBatchEvent | ActionBatchAnsweredEvent):
                yield frame
                continue
            if isinstance(frame, StreamErrorFrame):
                accumulator.turn_error = frame.error.message
                break
            if isinstance(frame, SessionAssistantFrame):
                events = accumulator.consume_assistant_stream(frame)
            else:
                await compactions.consume(frame.event)
                data = frame.event.data
                if (
                    isinstance(data, dict)
                    and data.get("commandId") == execution.command_id
                ):
                    entered = entered or frame.event.type == "command/run"
                    settled = settled or frame.event.type == "command/done"
                if not entered:
                    continue
                if frame.event.type == "permission/preset":
                    await self.agent.deps.conversations.set_permission_mode(
                        conversation,
                        PermissionPresetData.model_validate(frame.event.data).preset,
                    )
                if (
                    frame.event.type == "user/message"
                    and (message := user_message_of(frame.event)) is not None
                    and message.source.kind in {"user", "user-question-reply"}
                ):
                    accumulator.begin(text_of(message.content))
                if (
                    frame.event.type == "turn/start"
                    and execution.result.text is not None
                ):
                    yield MessageSentEvent(
                        segments=[TextSegment(data={"text": execution.result.text})]
                    )
                events = accumulator.consume(frame)
            for event in events:
                yield event
        if accumulator.turn_started:
            await self.agent.deps.conversations.record_agent_run(
                conversation,
                run_id=run_id,
                messages=accumulator.messages,
                name="command",
                model_name=accumulator.route.model
                if accumulator.route is not None
                else None,
                context_window=accumulator.context_window,
                context_used=accumulator.context_used,
                permission_mode=conversation.permission_mode or context.permission_mode,
                cwd=context.cwd,
                external_id=conversation.external_id,
                native_turn_id=(
                    f"{conversation.external_id}:{accumulator.turn_number}"
                    if accumulator.turn_number is not None
                    else None
                ),
            )
            await compactions.record_memberships()
            if accumulator.turn_error or execution.result.kind == "error":
                raise AgentRunError(
                    accumulator.turn_error
                    or execution.result.text
                    or "DSH command failed."
                )
            yield AgentRunResultEvent(
                accumulator.build_result(
                    run_id=run_id, conversation_id=str(conversation.id)
                )
            )
            return
        await compactions.record_memberships()
        if accumulator.turn_error or execution.result.kind == "error":
            yield CommandError(
                status="failed",
                message=accumulator.turn_error
                or execution.result.text
                or "DSH command failed.",
            )
            return
        yield CommandResult(
            segments=[TextSegment(data={"text": execution.result.text})]
            if execution.result.text is not None
            else []
        )
