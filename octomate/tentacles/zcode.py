"""ZCode identity and SRT execution policy over the shared ACP runner."""

from __future__ import annotations

import asyncio
import mimetypes
import sys
from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, ClassVar

import acp
import anyio
from acp import schema
from acp.connection import StreamEvent
from acp.utils import request_model
from fastapi import APIRouter
from octomate_protocol.acp import AcpCommand, AcpRunMetadata
from octomate_protocol.zcode import (
    ZcodeCommandProbe,
    ZcodeCommands,
    ZcodeSkill,
)
from octomate_protocol.zcode_history import CompactionHistory, HistoryRequest
from octomate_protocol.zcode_observe import Observation
from pydantic import UUID7, JsonValue
from pydantic_ai import AgentCapability, BinaryContent
from pydantic_ai.messages import TextContent, UserContent, UserPromptPart
from uuid_utils.compat import uuid7

from octomate.config.acp import AcpAgentConfig, AcpProvider
from octomate.config.agents.zcode import ZcodeConfig
from octomate.events import ActionBatchAnsweredEvent, ActionBatchEvent
from octomate.schemas.commands import (
    CommandCatalog,
    CommandContext,
    CommandDescriptor,
    CommandError,
    CommandIntent,
    CommandOutcome,
    CommandResult,
)
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.files import Jsonl
from octomate.schemas.habitat import InvocationScope
from octomate.schemas.messages import ModelRequest, ModelResponse
from octomate.schemas.runs import ExternalAgentRun
from octomate.schemas.segments import TextSegment
from octomate.schemas.thread import ThreadKey
from octomate.schemas.user import UserProfile
from octomate.tentacles.acp.base import AcpAgentTentacle
from octomate.tentacles.acp.client import NativeAcpClient
from octomate.tentacles.acp.workspace import workspace
from octomate.tentacles.deferred import DeferredSuspender
from octomate.tentacles.stream import ReactStreamEvent
from octomate.tentacles.zcode_ink import ZcodeInk
from octomate.tentacles.zcode_native import ZcodeNativeSessions

if TYPE_CHECKING:
    from octomate.base import Octomate
    from octomate.managers.auth import AuthManager
    from octomate.managers.habitat import HabitatManager, Invocation


class ZcodeSkillDescriptor(CommandDescriptor, frozen=True):
    skill: ZcodeSkill


STATUS_COMMAND = CommandDescriptor(
    id="control:status",
    name="status",
    description="Show this Octomate conversation's selected model, effort and tool permission policy.",
    requires_conversation=False,
    accepts_attachments=False,
)


class ZcodeTentacle(AcpAgentTentacle):
    """Run an installed ZCode app-server inside the selected SRT workspace."""

    type: ClassVar[str] = "zcode"
    validates_session_cwd: ClassVar[bool] = (
        True  # Native resume checks the fork's destination.
    )
    description: str = "ZCode coding agent running inside SRT."
    native_observer: ZcodeNativeSessions
    ink: ZcodeInk

    def __init__(
        self,
        id: str,
        octomate: Octomate,
        *,
        config: ZcodeConfig,
        auth: AuthManager | None,
        habitats: HabitatManager,
    ) -> None:
        arguments = [
            "-c",
            "from octomate_cli.main import app; app()",
            "zcode",
            "acp",
            "--command",
            config.command,
        ]
        for argument in config.args:
            arguments.append(f"--arg={argument}")
        if config.builtin_config is not None:
            arguments.extend(["--builtin-config", str(config.builtin_config)])
        if config.account is not None:
            arguments.extend(["--account", config.account])
        super().__init__(
            id,
            octomate,
            auth=auth,
            habitats=habitats,
            config=AcpAgentConfig(
                habitat=config.habitat,
                icon_url=config.icon_url,
                enabled=config.enabled,
                gateway=config.gateway,
                permission_mode=config.permission_mode,
                approval_timeout=config.approval_timeout,
                provider=AcpProvider(
                    command=sys.executable,
                    args=arguments,
                    env=config.env,
                    execution="habitat",
                ),
            ),
        )
        self.ink = ZcodeInk(self.config.provider)
        self.native_observer = ZcodeNativeSessions(self)

    @cached_property
    def hook_router(self) -> APIRouter:
        return self.native_observer.router

    @property
    def native_running_threads(self) -> set[ThreadKey]:
        return {
            ThreadKey.model_validate(state.address)
            for state in self.native_observer.sessions.values()
            if state.turns
        }

    async def resolve_conversation(
        self,
        thread_id: UUID7,
        *,
        conversation_address: ChannelAddress,
        conversation_id: UUID7 | None = None,
    ) -> Conversation:
        thread = await self.threads.get(thread_id, with_messages=False)
        if thread is not None and thread.kind == "native_thread":
            raise ValueError(
                "Observed ZCode sessions are read-only; import history before driving a copy"
            )
        return await super().resolve_conversation(
            thread_id,
            conversation_address=conversation_address,
            conversation_id=conversation_id,
        )

    async def read_fork_transcript(
        self, source: Conversation, *, owner_id: UUID7
    ) -> tuple[bytes, ExternalAgentRun]:
        """Select a fully uploaded native snapshot and its independently forkable turn."""
        if source.agent_tentacle_id != self.id or source.subagent_id:
            raise ValueError("Only root ZCode sessions can be imported")
        thread = await self.threads.get(source.thread_id, with_messages=False)
        if thread is None or thread.kind != "native_thread":
            raise ValueError("ZCode transcript imports require an observed source")
        if source.transcript_file_id is None or source.external_id is None:
            raise ValueError("Native ZCode history has not been uploaded")
        data = await self.files.read(source.transcript_file_id, owner_id=owner_id)
        end = len(data)
        for line in reversed(data.splitlines(keepends=True)):
            if not line.endswith(b"\n"):
                end -= len(line)
                continue
            record = Observation.model_validate_json(line)
            history = record.native_history
            row = record.fork_row
            if record.session_id != source.external_id:
                raise ValueError("ZCode journal contains another session")
            if history is not None and row is not None:
                if (
                    history.session_id != source.external_id
                    or history.cwd != record.cwd
                ):
                    raise ValueError(
                        "ZCode native history does not match its display snapshot"
                    )
                history.require_portable()
                completed = next(
                    (
                        run
                        for run in source.runs
                        if isinstance(run, ExternalAgentRun)
                        and run.native_session_id == source.external_id
                        and run.native_turn_id == row.turn_id
                        and run.end_offset is not None
                        and run.end_offset <= end
                    ),
                    None,
                )
                if completed is not None:
                    return data[:end], completed
            end -= len(line)
        raise ValueError(
            "No completed ZCode turn has fully uploaded native history and artifacts"
        )

    async def fork_transcript(
        self, source: Conversation, target: Conversation, *, owner_id: UUID7, cwd: Path
    ) -> Conversation:
        """Fork uploaded native storage inside the destination owner's habitat."""
        async with self.conversations.lock(target.key):
            source = await self.conversations.get(source.id)
            target = await self.conversations.get(target.id, with_runs=False)
            if target.agent_tentacle_id != self.id or source.id == target.id:
                raise ValueError("ZCode imports require a separate ZCode target")
            if (
                target.external_id
                or target.transcript_file_id
                or await self.conversations.has_history(target.id)
            ):
                raise ValueError("ZCode imports require an empty target")
            data, completed = await self.read_fork_transcript(source, owner_id=owner_id)
            record = Observation.model_validate_json(data.splitlines()[-1])
            history, row = record.native_history, record.fork_row
            if history is None or row is None or source.transcript_file_id is None:
                raise ValueError("ZCode native history has no stable fork boundary")
            thread = await self.threads.get(target.thread_id, with_messages=False)
            if thread is None or thread.owner_id != owner_id:
                raise FileNotFoundError("No owned destination thread")
            if thread.kind == "native_thread":
                raise ValueError("ZCode imports require a driven destination thread")
            async with (
                self.inhabit(
                    thread=thread, conversation=target, owner_id=owner_id
                ) as invocation,
                self.files.partial_copy(
                    source.transcript_file_id,
                    end=len(data),
                    owner_id=owner_id,
                    media_type="application/jsonl",
                ) as snapshot,
            ):
                external_id = await self.ink.fork_session(
                    history.session_id,
                    cwd=invocation.cwd,
                    habitat=invocation.habitat,
                    env=self.runtime_environment(invocation),
                    history=history,
                    entity_id=row.entity_id,
                )
                await self.conversations.fork(
                    source,
                    target,
                    external_id=external_id,
                    transcript=Jsonl.model_validate(snapshot),
                    end_offset=completed.end_offset,
                    permission_mode=completed.permission_mode,
                )
            return await self.conversations.get(target.id)

    async def record_compactions(
        self,
        conversation: Conversation,
        session_id: str,
        history: CompactionHistory,
        *,
        source: str | None = None,
        start: int | None = None,
        end: int | None = None,
    ) -> None:
        """Keep completed boundaries idempotent without claiming unknown membership."""
        for boundary in history.boundaries:
            timestamp = datetime.fromtimestamp(boundary.timestamp / 1000, UTC)
            messages: list[ModelRequest | ModelResponse] = (
                [
                    ModelRequest(
                        parts=[UserPromptPart(boundary.summary, timestamp=timestamp)],
                        timestamp=timestamp,
                        metadata={"zcode_compact_boundary": boundary.provenance},
                    )
                ]
                if boundary.summary
                else []
            )
            if source is None:
                await self.conversations.record_driven_compaction(
                    conversation,
                    native_session_id=session_id,
                    native_compaction_id=boundary.id,
                    trigger=boundary.trigger,
                    happened_at=timestamp,
                    messages=messages,
                )
            else:
                await self.conversations.record_external_compaction(
                    conversation,
                    native_session_id=session_id,
                    native_compaction_id=boundary.id,
                    trigger=boundary.trigger,
                    happened_at=timestamp,
                    messages=messages,
                    source=source,
                    start_offset=start,
                    end_offset=end,
                )

    async def invoke(
        self,
        client: NativeAcpClient,
        invocation: Invocation,
        request: schema.PromptRequest,
        address: ChannelAddress,
        sender: UserProfile,
        source_address: ChannelAddress | None,
        source_message_ids: Sequence[UUID7] | None,
        run_name: str | None,
        updates: asyncio.Queue[
            StreamEvent | ActionBatchEvent | ActionBatchAnsweredEvent | None
        ],
        model: str | None,
        selection: AcpRunMetadata,
    ) -> AsyncGenerator[ReactStreamEvent[str]]:
        async with aclosing(
            super().invoke(
                client,
                invocation,
                request,
                address,
                sender,
                source_address,
                source_message_ids,
                run_name,
                updates,
                model,
                selection,
            )
        ) as stream:
            async for event in stream:
                yield event
        history = await request_model(
            client.connection,
            "_zcode/compactions",
            HistoryRequest(session_id=request.session_id),
            CompactionHistory,
        )
        await self.record_compactions(
            invocation.conversation, request.session_id, history
        )

    def runtime_environment(self, invocation: Invocation) -> dict[str, str]:
        """Use only the user's pre-provisioned config volume for mutable state."""
        env = super().runtime_environment(invocation)
        config = invocation.workspace.volumes.get("config")
        if config is None:
            raise ValueError("ZCode requires a user configuration volume")
        root = invocation.habitat.path(config)
        env.update(self.user_environment(root))
        return env

    def user_environment(self, root: PurePath) -> dict[str, str]:
        """Keep mutable runtime state and credential lookup in the owner's config volume."""
        return {
            "HOME": str(root),
            "USERPROFILE": str(root),
            "XDG_CONFIG_HOME": str(root / ".config"),
            "ZCODE_DATA_BASE_DIR": str(root),
            "ZCODE_STORAGE_DIR": str(root / ".zcode"),
            "ZCODE_PERSONAL_PROVIDER_CONFIG_FILE": str(
                root / ".zcode/v2/provider_config.json"
            ),
            "ZCODE_CREDENTIALS_FILE": str(root / ".zcode/v2/credentials.json"),
            "ZCODE_CREDENTIAL_SECRET": "",
            "ZCODE_CREDENTIAL_SECRET_FILE": str(root / ".zcode/credential-secret"),
        }

    async def probe_commands(self, context: CommandContext) -> CommandCatalog:
        """Inspect an existing workspace inside SRT without opening a native session."""
        catalog = CommandCatalog(
            context=context, status="ready", descriptors={STATUS_COMMAND}
        )
        conversation = context.conversation
        if context.cwd is None or conversation is None:
            catalog.limitations.append(
                "ZCode commands and skills require an existing conversation workspace."
            )
            return catalog
        config_root = self.octomate.volumes.host_storage.slot(context.user_id, "config")
        if (
            not await anyio.Path(context.cwd).is_dir()
            or not await anyio.Path(config_root).is_dir()
        ):
            catalog.limitations.append(
                "The conversation workspace and user configuration must already exist."
            )
            return catalog
        self.check_conversation(conversation, thread_id=conversation.thread_id)
        scope = InvocationScope(
            user_id=context.user_id,
            conversation_id=conversation.id,
            thread_id=conversation.thread_id,
        )

        async def handle(
            method: str, params: JsonValue | None, notification: bool
        ) -> JsonValue | None:
            if notification:
                return None
            raise acp.RequestError.method_not_found(method)

        async with (
            self.habitats.enter(scope, uuid7()) as residence,
            workspace(
                residence.habitat, str(context.cwd), state_paths=(config_root,)
            ) as scoped,
        ):
            if scoped is None:
                raise ValueError("ZCode command discovery requires an SRT workspace")
            async with NativeAcpClient.connect(
                self.config.provider,
                handle,
                schema.InitializeRequest(protocol_version=acp.PROTOCOL_VERSION),
                habitat=scoped.habitat,
                cwd=str(context.cwd),
                env=self.user_environment(config_root),
            ) as client:
                native = await request_model(
                    client.connection,
                    "_zcode/commands",
                    ZcodeCommandProbe(cwd=str(context.cwd)),
                    ZcodeCommands,
                )
        catalog.descriptors.update(
            ZcodeSkillDescriptor(
                id=skill.command_id,
                name=skill.name,
                description=skill.description,
                accepts_attachments=True,
                skill=skill,
            )
            for skill in native.skills.skills
        )
        for command in native.presentation.slash_commands:
            supported = command.source == "custom" or (
                command.source == "builtin" and command.name in {"init", "compact"}
            )
            unavailable_reason = None
            if command.name == "workflow":
                unavailable_reason = (
                    "Background workflow lifecycle is not supported; "
                    "the ZCode process closes when the foreground turn ends."
                )
            elif not supported:
                unavailable_reason = (
                    "This command has no qualified app-server execution entry point."
                )
            catalog.descriptors.add(
                CommandDescriptor(
                    id=command.command_id,
                    name=command.name,
                    description=command.description,
                    argument_hint=command.input_hint,
                    accepts_attachments=command.name not in {"compact", "workflow"},
                    unavailable_reason=unavailable_reason,
                    unavailable_kind="unsupported",
                )
            )
        return catalog

    def needs_invocation(self, descriptor: CommandDescriptor) -> bool:
        return descriptor.id != STATUS_COMMAND.id

    async def execute_command(
        self,
        context: CommandContext,
        intent: CommandIntent,
        *,
        invocation: Invocation | None,
        deferred_suspender: DeferredSuspender | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
    ) -> AsyncGenerator[CommandOutcome | ReactStreamEvent[str], None]:
        if intent.command_id == STATUS_COMMAND.id:
            if intent.arguments.strip() or intent.attachments:
                yield CommandError(
                    status="unsupported",
                    message="/status takes no arguments or attachments.",
                )
                return
            conversation = context.conversation
            text = (
                f"Model: {context.model or self.default_model or 'default'}. "
                f"Effort: {conversation.effort if conversation and conversation.effort else 'default'}. "
                f"Permissions: {context.permission_mode or (conversation.permission_mode if conversation else None) or self.default_permission_mode}. "
                "Plan is an independent execution setting, not a permission policy."
            )
            yield CommandResult(segments=[TextSegment(data={"text": text})])
            return
        catalog = await self.commands.discover(self, context, refresh=True)
        descriptor = next(
            (item for item in catalog.descriptors if item.id == intent.command_id), None
        )
        if descriptor is None:
            yield CommandError(
                status="stale",
                message="This command is no longer available; refresh commands.",
            )
            return
        if descriptor.unavailable_reason:
            yield CommandError(
                status="unsupported", message=descriptor.unavailable_reason
            )
            return
        if intent.attachments and not descriptor.accepts_attachments:
            yield CommandError(
                status="unsupported",
                message="This command does not accept attachments.",
            )
            return
        if invocation is None or context.conversation is None:
            yield CommandError(
                status="unavailable",
                message="This command requires a conversation workspace.",
            )
            return
        prompt: list[UserContent] = [
            TextContent(
                f"/{descriptor.name}"
                + (f" {intent.arguments}" if intent.arguments else ""),
                metadata=AcpCommand(
                    command_id=intent.command_id, arguments=intent.arguments
                ),
            )
        ]
        for attachment in intent.attachments:
            prompt.append(
                BinaryContent(
                    data=await anyio.Path(attachment.data.file).read_bytes(),
                    media_type=mimetypes.guess_type(attachment.data.file)[0]
                    or "application/octet-stream",
                )
            )
        try:
            if capabilities:
                raise ValueError(
                    "ZCode tool capabilities must be supplied through its MCP gateway"
                )
            async with aclosing(
                self.observe_run(
                    self.stream(
                        prompt,
                        context.address,
                        invocation,
                        None,
                        None,
                        "command",
                        deferred_suspender,
                        self.resolve_model(context.model),
                        None,
                    )
                )
            ) as stream:
                async for event in stream:
                    yield event
        finally:
            self.commands.invalidate(
                agent_id=self.id, conversation_id=context.conversation.id
            )
