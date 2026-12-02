"""ZCode identity and SRT execution policy over the shared ACP runner."""

from __future__ import annotations

import mimetypes
import sys
from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing
from pathlib import PurePath
from typing import TYPE_CHECKING, ClassVar

import acp
import anyio
from acp import schema
from acp.utils import request_model
from octomate_protocol.acp import AcpCommand
from octomate_protocol.zcode import (
    ZcodeCommandProbe,
    ZcodeCommands,
    ZcodeSkill,
    ZcodeSlashCommand,
)
from pydantic import JsonValue
from pydantic_ai import AgentCapability, BinaryContent
from pydantic_ai.messages import TextContent, UserContent
from uuid_utils.compat import uuid7

from octomate.config.acp import AcpAgentConfig, AcpProvider
from octomate.config.agents.zcode import ZcodeConfig
from octomate.schemas.commands import (
    CommandCatalog,
    CommandContext,
    CommandDescriptor,
    CommandError,
    CommandIntent,
    CommandOutcome,
    CommandResult,
)
from octomate.schemas.habitat import InvocationScope
from octomate.schemas.segments import TextSegment
from octomate.tentacles.acp.base import AcpAgentTentacle
from octomate.tentacles.acp.client import NativeAcpClient
from octomate.tentacles.acp.workspace import workspace
from octomate.tentacles.deferred import DeferredSuspender
from octomate.tentacles.stream import ReactStreamEvent

if TYPE_CHECKING:
    from octomate.base import Octomate
    from octomate.managers.auth import AuthManager
    from octomate.managers.habitat import HabitatManager, Invocation


class ZcodeSkillDescriptor(CommandDescriptor, frozen=True):
    skill: ZcodeSkill


class ZcodeSlashDescriptor(CommandDescriptor, frozen=True):
    command: ZcodeSlashCommand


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
    description: str = "ZCode coding agent running inside SRT."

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
        if self.habitats is None:
            raise ValueError("ZCode requires an SRT habitat")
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
            if command.name == "goal":
                catalog.limitations.append(
                    f"/{command.name} requires the native continuation lifecycle."
                )
                continue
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
                ZcodeSlashDescriptor(
                    id=command.command_id,
                    name=command.name,
                    description=command.description,
                    argument_hint=command.input_hint,
                    command=command,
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
