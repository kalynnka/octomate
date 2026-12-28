"""Slash-command discovery, direct controls, and command-triggered runs for Codex."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncGenerator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
from openai_codex import InputItem
from openai_codex.errors import MethodNotFoundError
from openai_codex.generated.v2_all import (
    GuardianApprovalReviewStatus,
    ItemGuardianApprovalReviewCompletedNotification,
    ReviewTarget,
    ThreadTokenUsageUpdatedNotification,
    TurnStatus,
)
from pydantic_ai import AgentCapability
from pydantic_ai.models import Model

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
from octomate.schemas.conversation import Conversation
from octomate.schemas.segments import TextSegment
from octomate.tentacles.agent import AgentDeps
from octomate.tentacles.deferred import DeferredSuspender
from octomate.tentacles.stream import ReactStreamEvent
from tentacles.codex.adapter import CODEX_METADATA_SOURCE
from tentacles.codex.catalog import APP_COMMANDS
from tentacles.codex.schemas import CodexCommandDescriptor

if TYPE_CHECKING:
    from tentacles.codex.base import CodexTentacle


class CodexCommands:
    """Own Codex command discovery, native control actions, and command turns."""

    agent: CodexTentacle

    def __init__(self, agent: CodexTentacle) -> None:
        self.agent = agent

    async def probe(self, context: CommandContext) -> CommandCatalog:
        """List app actions and inspect skills without preparing a workspace or turn."""
        conversation = context.conversation
        catalog = CommandCatalog(
            context=context,
            status="ready",
            descriptors={
                descriptor.model_copy(
                    update={
                        "unavailable_reason": "Run this conversation in Codex before using this command."
                    }
                )
                if descriptor.name in {"plan", "mcp", "compact"}
                and (conversation is None or conversation.external_id is None)
                else descriptor
                for descriptor in APP_COMMANDS
            },
        )
        if context.cwd is None or not await anyio.Path(context.cwd).is_dir():
            catalog.limitations.append(
                "Skills are discoverable after a conversation workspace exists."
            )
            return catalog
        try:
            entry = await self.agent.ink.skills(context.cwd)
        except MethodNotFoundError:
            catalog.limitations.append(
                "This Codex runtime does not support skill discovery."
            )
            return catalog
        catalog.descriptors.update(
            CodexCommandDescriptor(
                id=f"skill:{skill.path.root}",
                name=skill.name,
                description=skill.description,
                path=Path(skill.path.root),
                scope=skill.scope,
                plugin_id=skill.plugin_id,
            )
            for skill in entry.skills
            if skill.enabled
        )
        catalog.limitations.extend(
            f"{error.path}: {error.message}" for error in entry.errors
        )
        return catalog

    def needs_invocation(self, descriptor: CommandDescriptor) -> bool:
        return isinstance(descriptor, CodexCommandDescriptor) or descriptor.id in {
            "builtin:init",
            "builtin:approve",
            "builtin:review",
            "builtin:mcp",
            "builtin:plan",
            "builtin:compact",
        }

    async def execute(
        self,
        context: CommandContext,
        intent: CommandIntent,
        *,
        invocation: Invocation | None,
        deferred_suspender: DeferredSuspender | None = None,
        capabilities: Sequence[AgentCapability[AgentDeps]] | None = None,
    ) -> AsyncGenerator[CommandOutcome | ReactStreamEvent[str], None]:
        """Dispatch controls directly and stream only commands that start a run."""
        conversation = context.conversation
        catalog = await self.agent.discover_commands(context)
        descriptors = {descriptor.id: descriptor for descriptor in catalog.descriptors}
        descriptor = descriptors.get(intent.command_id)
        if descriptor is None:
            yield CommandError(
                status="stale",
                message="This command is no longer available; refresh commands.",
            )
            return
        if descriptor.id in {
            "builtin:status",
            "builtin:mcp",
            "builtin:plan",
            "builtin:reasoning",
            "builtin:compact",
        }:
            yield await self.control(context, intent, invocation=invocation)
            return
        if conversation is None:
            raise ValueError("an agent command run requires a conversation")
        review: ReviewTarget | None = None
        approval: ItemGuardianApprovalReviewCompletedNotification | None = None
        inputs: list[InputItem]
        if isinstance(descriptor, CodexCommandDescriptor):
            inputs = self.agent.ink.skill_input(
                descriptor.name, descriptor.path, intent.arguments
            )
            prompt = f"/{descriptor.name}"
            if intent.arguments:
                prompt += f" {intent.arguments}"
        elif descriptor.id == "builtin:init":
            if intent.arguments.strip():
                yield CommandError(
                    status="unsupported", message="/init takes no arguments."
                )
                return
            prompt = (
                "Inspect this workspace and create or update AGENTS.md with concise, "
                "accurate instructions for agents working in this project. Use the "
                "repository's actual build, test and style conventions. Preserve "
                "existing project instructions that remain applicable."
            )
            inputs = self.agent.ink.text_input(prompt)
        elif descriptor.id == "builtin:approve":
            review_id = intent.arguments.strip()
            if any(char.isspace() for char in review_id):
                yield CommandError(
                    status="unsupported", message="Use /approve [review-id]."
                )
                return
            try:
                approval = await self.approval(conversation, review_id)
            except ValueError as error:
                yield CommandError(status="unavailable", message=str(error))
                return
            prompt = "Retry the action I just explicitly approved from the preceding automatic review."
            inputs = self.agent.ink.text_input(prompt)
        elif descriptor.id == "builtin:review":
            branch = intent.arguments.strip()
            if branch and (
                branch.startswith("-") or any(char.isspace() for char in branch)
            ):
                yield CommandError(
                    status="unsupported", message="Use /review [branch]."
                )
                return
            review = self.agent.ink.review_target(branch)
            prompt = f"/review {branch}" if branch else "/review"
            inputs = []
        else:
            yield CommandError(
                status="unavailable",
                message=descriptor.unavailable_reason
                or "This command is not supported.",
            )
            return
        if invocation is None:
            raise ValueError("This command requires a prepared invocation")
        async with contextlib.aclosing(
            self.agent.observe_run(
                self.agent._iter_events(
                    prompt,
                    native_input=inputs,
                    review=review,
                    approval=approval,
                    conversation_address=context.address,
                    invocation=invocation,
                    run_name=descriptor.name,
                    deferred_suspender=deferred_suspender,
                    capabilities=capabilities,
                )
            )
        ) as events:
            async for event in events:
                yield event

    async def control(
        self,
        context: CommandContext,
        intent: CommandIntent,
        *,
        invocation: Invocation | None,
    ) -> CommandOutcome:
        """Apply native controls or Octomate-owned effort without a model run."""
        argument = intent.arguments.strip()
        conversation = context.conversation
        if intent.command_id == "builtin:status":
            if argument:
                return CommandError(
                    status="unsupported", message="/status takes no arguments."
                )
            text = (
                f"Agent: {self.agent.id}\nModel: {context.model or 'runtime default'}\n"
                f"Permissions: {context.permission_mode or self.agent.default_permission_mode}\n"
                f"Effort: {context.effort or 'runtime default'}\n"
                f"Conversation: {conversation.id if conversation else 'not created'}\n"
                f"Workspace: {context.cwd or 'not created'}\n"
                f"{await self.token_usage_status(conversation)}\n"
                f"{await self.agent.ink.account_status()}"
            )
            return CommandResult(segments=[TextSegment(data={"text": text})])
        if conversation is None:
            raise ValueError("this command requires a conversation")
        if intent.command_id == "builtin:reasoning":
            effort = context.effort
            await self.agent.deps.conversations.set_effort(conversation, effort)
            text = f"Reasoning effort: {effort or 'default'}."
            return CommandResult(segments=[TextSegment(data={"text": text})])
        thread_id = conversation.external_id
        if thread_id is None:
            return CommandError(
                status="unavailable",
                message="Run this conversation in Codex before using this command.",
            )
        if intent.command_id in {"builtin:compact", "builtin:mcp"} and argument:
            return CommandError(
                status="unsupported",
                message=f"/{intent.command_id.removeprefix('builtin:')} takes no arguments.",
            )
        if intent.command_id == "builtin:plan" and argument not in {
            "",
            "on",
            "off",
        }:
            return CommandError(status="unsupported", message="Use /plan [on|off].")
        if invocation is None:
            raise ValueError("This command requires a prepared invocation")
        model = invocation.model
        if model is None and self.agent.catalog.default_model is not None:
            model = self.agent.runtime_model(self.agent.catalog.default_model)
        if isinstance(model, Model):
            model = model.model_name
        permission_mode = conversation.permission_mode or invocation.permission_mode
        async with (
            self.agent.conversation_locks.hold(str(conversation.id)),
            contextlib.AsyncExitStack() as resources,
        ):
            environment = await resources.enter_async_context(
                self.agent.ink.workspace(invocation, permission_mode=permission_mode)
            )
            gateway_url, api_key = await self.agent.driven_mcp(invocation)
            codex_thread, _ = await self.agent.ink.open_thread(
                invocation=invocation,
                thread_id=thread_id,
                conversation_id=conversation.id,
                gateway_url=gateway_url,
                api_key=api_key,
                model=model,
                permission_mode=permission_mode,
                environment=environment,
            )
            thread_id = codex_thread.id
            await resources.enter_async_context(self.agent.driving(thread_id))
            if not self.agent.config.ephemeral:
                resources.push_async_callback(
                    self.agent.ink.release_thread, thread_id, conversation.id
                )
            if conversation.external_id != thread_id:
                await self.agent.deps.conversations.set_external_id(
                    conversation, thread_id
                )
                conversation = await self.agent.deps.conversations.get(
                    conversation.id, with_runs=False
                )
            if intent.command_id == "builtin:compact":
                turn = await self.agent.ink.start_command(thread_id)
                completed = await turn.run()
                if completed.status != TurnStatus.completed:
                    return CommandError(
                        status="failed",
                        message=completed.error.message
                        if completed.error
                        else f"Codex compaction {completed.status.value}.",
                    )
                await self.agent.capture_compactions(
                    conversation,
                    thread_id=thread_id,
                    turn_id=completed.id,
                    items=completed.items,
                    trigger="manual",
                    happened_at=datetime.fromtimestamp(completed.completed_at, UTC)
                    if completed.completed_at is not None
                    else None,
                )
                return CommandResult(
                    segments=[
                        TextSegment(data={"text": "Conversation context compacted."})
                    ]
                )
            if intent.command_id == "builtin:mcp":
                text = await self.agent.ink.mcp_status(thread_id)
                return CommandResult(segments=[TextSegment(data={"text": text})])
            if model is None:
                return CommandError(
                    status="unavailable",
                    message="Select a model before changing planning mode.",
                )
            await self.agent.ink.set_plan_mode(
                thread_id,
                enabled=argument != "off",
                model=model,
                effort=invocation.effort,
            )
        text = f"Planning mode {'disabled' if argument == 'off' else 'enabled'} for subsequent turns."
        return CommandResult(segments=[TextSegment(data={"text": text})])

    async def token_usage_status(self, conversation: Conversation | None) -> str:
        """Render the latest recorded native usage snapshot for this Codex session.

        Native totals count all requests, including tool loops. The last request
        and context capacity are separate from those cumulative totals. Copied
        events from another native session do not describe this session's usage.
        """
        if conversation is None or conversation.external_id is None:
            return "Token usage: not reported yet."
        messages = await self.agent.deps.conversations.history(conversation.id)
        events = (
            event
            for message in reversed(messages)
            if (metadata := message.metadata) is not None
            and metadata.get("source") == CODEX_METADATA_SOURCE
            and isinstance(recorded := metadata.get("events"), list)
            for event in reversed(recorded)
            if isinstance(event, dict)
            and event.get("method") == "thread/tokenUsage/updated"
        )
        for event in events:
            snapshot = ThreadTokenUsageUpdatedNotification.model_validate(
                event["payload"]
            )
            if snapshot.thread_id != conversation.external_id:
                continue
            usage = snapshot.token_usage
            total = usage.total
            context = (
                f"{usage.model_context_window:,} tokens"
                if usage.model_context_window is not None
                else "not reported"
            )
            return (
                f"Token usage: {total.total_tokens:,} total "
                f"({total.input_tokens:,} input, {total.output_tokens:,} output; "
                f"{total.cached_input_tokens:,} cached input, "
                f"{total.reasoning_output_tokens:,} reasoning output)\n"
                f"Last request: {usage.last.total_tokens:,} tokens\n"
                f"Context window: {context}"
            )
        return "Token usage: not reported yet."

    async def approval(
        self, conversation: Conversation, review_id: str
    ) -> ItemGuardianApprovalReviewCompletedNotification:
        """Select a recorded denial from the latest run, inside command validation.

        A later run invalidates prior denials. Copied history cannot authorize a
        fork's actions: both the native session and turn must match the saved run.
        Multiple denials require an explicit review ID.
        """
        conversation = await self.agent.deps.conversations.get(conversation.id)
        run = conversation.latest_run
        if run is None or run.native_session_id != conversation.external_id:
            raise ValueError(
                "No automatic-review denial is available from the latest run."
            )
        events = (
            event
            for message in run.messages
            if (metadata := message.metadata) is not None
            and metadata.get("source") == CODEX_METADATA_SOURCE
            and isinstance(recorded := metadata.get("events"), list)
            for event in recorded
            if isinstance(event, dict)
            and event.get("method") == "item/autoApprovalReview/completed"
        )
        denials: dict[str, ItemGuardianApprovalReviewCompletedNotification] = {}
        for event in events:
            review = ItemGuardianApprovalReviewCompletedNotification.model_validate(
                event["payload"]
            )
            if (
                review.thread_id == conversation.external_id
                and review.turn_id == run.native_turn_id
                and review.review.status == GuardianApprovalReviewStatus.denied
            ):
                denials[review.review_id] = review
        if review_id:
            if review_id not in denials:
                raise ValueError(
                    "That review is not a denial from this conversation's latest run."
                )
            return denials[review_id]
        if len(denials) == 1:
            return next(iter(denials.values()))
        if not denials:
            raise ValueError(
                "No automatic-review denial is available from the latest run."
            )
        raise ValueError(
            "Choose a denial with /approve <review-id>: " + ", ".join(denials)
        )
