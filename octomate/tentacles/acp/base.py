"""Run outbound ACP providers through the agent interface."""

from __future__ import annotations

import asyncio
import base64
import logging
from collections.abc import AsyncGenerator, Sequence
from contextlib import (
    AsyncExitStack,
    aclosing,
    asynccontextmanager,
)
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import TracebackType
from typing import TYPE_CHECKING, ClassVar, Self

import acp
from acp import schema
from acp.connection import StreamEvent
from anyio import CancelScope
from octomate_protocol.acp import (
    COMMAND_METADATA_KEY,
    RUN_METADATA_KEY,
    AcpCommand,
    AcpRunMetadata,
)
from octomate_protocol.config import HabitatType
from pydantic import UUID7, JsonValue
from pydantic_ai import (
    AgentCapability,
    AgentModelSettings,
    AgentNativeTool,
    AgentRunResult,
    AgentRunResultEvent,
    UsageLimits,
)

# External runtimes build the same result state as the existing native harnesses.
from pydantic_ai._agent_graph import GraphAgentState
from pydantic_ai.agent.abstract import (
    AgentInstructions,
    AgentMetadata,
    EventStreamHandler,
    RunOutputDataT,
)
from pydantic_ai.messages import BinaryContent, TextContent, ToolCallPart, UserContent
from pydantic_ai.models import KnownModelName, Model
from pydantic_ai.output import OutputSpec
from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults
from pydantic_ai.toolsets import AbstractToolset
from uuid_utils.compat import uuid7

from octomate.config.acp import AcpAgentConfig
from octomate.events import (
    ActionBatchAnsweredEvent,
    ActionBatchEvent,
)
from octomate.habitat import Habitat, HostedHabitat, WorkspaceHabitat
from octomate.managers.habitat import Invocation
from octomate.mcp.gateway import CONVERSATION_HEADER
from octomate.mcp.server import OCTOMATE_MCP_PATH, OCTOMATE_SERVER_NAME
from octomate.prompts import tagged
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.deferred import MAX_QUESTION_CHOICES, DeferredActionBatch
from octomate.schemas.model import ModelMeta
from octomate.schemas.segments import TextSegment
from octomate.schemas.user import UserProfile
from octomate.signals import DeferredActionBatchResponse
from octomate.tentacles.acp.adapter import json_value_adapter
from octomate.tentacles.acp.client import NativeAcpClient
from octomate.tentacles.acp.elicitation import AcpForm, AcpFormValidationError
from octomate.tentacles.acp.history import AcpHistory, ContentBlock
from octomate.tentacles.acp.ink import AcpInk
from octomate.tentacles.acp.workspace import workspace
from octomate.tentacles.agent import AgentSpecInput, AgentTentacle
from octomate.tentacles.deferred import DeferredSuspender
from octomate.tentacles.locks import SessionLocks
from octomate.tentacles.stream import ReactEventStream, ReactStreamEvent
from octomate.utils import drain_task

if TYPE_CHECKING:
    from octomate.base import Octomate
    from octomate.managers.auth import AuthManager
    from octomate.managers.habitat import HabitatManager


logger = logging.getLogger(__name__)


class AcpAgentTentacle(AgentTentacle[str, None]):
    """Execute turns through an installed ACP harness.

    Outbound runs use the thread and conversation supplied by the reflex, with
    the provider session ID stored on that conversation. Each turn holds its
    managed workspace, provider connection, and MCP credentials until the
    provider has stopped.

    Startup discovers models and their reasoning levels from an unprompted session,
    selecting each model to read its current thought_level choices. Real sessions
    validate the chosen model and effort again before submitting their prompt.
    """

    type: ClassVar[str] = "acp"
    in_process: ClassVar[bool] = True
    validates_session_cwd: ClassVar[bool] = (
        False  # The provider checks stored cwd on resume.
    )
    config: AcpAgentConfig
    ink: AcpInk
    conversation_locks: SessionLocks
    provider_permission_mode: str | None = None

    def __init__(
        self,
        id: str,
        octomate: Octomate,
        *,
        config: AcpAgentConfig,
        auth: AuthManager | None,
        habitats: HabitatManager,
    ) -> None:
        super().__init__(
            id=id,
            octomate=octomate,
            nerves=octomate.nerves,
            commands=octomate.commands,
            projects=octomate.projects,
            threads=octomate.threads,
            files=octomate.files,
            auth=auth,
            habitats=habitats,
        )
        self.ink = AcpInk()
        self.conversation_locks = SessionLocks()
        self.config = config
        self.gateway = config.gateway
        self.pendings = {}
        self.conversations = octomate.conversations
        self.workspaces = octomate.workspaces
        self.models = {}

    async def __aenter__(self) -> Self:
        """Discover a harness catalog without prompting or creating Octomate history."""
        if (
            self.habitats.config.type == HabitatType.workspace
            and self.config.provider.execution == "host"
        ):
            logger.warning(
                "ACP agent %s uses a workspace habitat: only filesystem and terminal "
                "operations delegated to the client are confined. The provider and "
                "its direct tools remain on the host. ACP cannot verify delegation; "
                "confirm provider support or choose a native or hosted habitat.",
                self.id,
            )

        await self.discover_models()
        return await super().__aenter__()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        try:
            await super().__aexit__(exc_type, exc_value, traceback)
        finally:
            with CancelScope(shield=True):
                cancelled = await drain_task(asyncio.gather(*self.run_tasks))
            if cancelled:
                raise asyncio.CancelledError

    def runtime_environment(self, invocation: Invocation) -> dict[str, str]:
        """Resolve managed state paths through the invocation's habitat."""
        env = invocation.environment
        if isinstance(invocation.habitat, HostedHabitat) or (
            self.config.provider.execution == "habitat"
            and isinstance(invocation.habitat, WorkspaceHabitat)
        ):
            config = invocation.workspace.volumes.get("config")
            if config is None:
                raise ValueError("Managed ACP requires a configuration volume")
            env["HOME"] = str(invocation.habitat.path(config))
        return env

    async def discover_models(self) -> None:
        """Replace the catalog only after the complete discovery succeeds."""

        async def handle(
            method: str, params: JsonValue | None, notification: bool
        ) -> JsonValue | None:
            if notification:
                return None
            raise acp.RequestError.method_not_found(method)

        with TemporaryDirectory(prefix="octomate-acp-") as cwd:
            async with (
                NativeAcpClient.connect(
                    self.config.provider,
                    handle,
                    schema.InitializeRequest(
                        protocol_version=acp.PROTOCOL_VERSION,
                        client_capabilities=schema.ClientCapabilities(),
                    ),
                ) as client,
                self.ink.session(client, cwd, []) as session,
            ):
                permission_modes = session.permission_modes
                if (
                    self.config.permission_mode is not None
                    and self.config.permission_mode
                    not in {mode.value for mode in permission_modes}
                ):
                    raise ValueError(
                        f"The ACP provider does not offer mode {self.config.permission_mode!r}"
                    )
                models: dict[str, Model | str] = (
                    {option.value: option.value for option in session.models}
                    if session.model_option is not None
                    else {"default": "default"}
                )
                default_model = (
                    session.model_option.current_value
                    if session.model_option is not None
                    else None
                )
                abilities = {
                    option.value: option.description or option.name
                    for option in session.models
                }
                model_meta: dict[str, ModelMeta] = {}
                for model in models:
                    await session.select_model(client.connection, model)
                    model_meta[model] = ModelMeta(
                        abilities.get(model, self.description),
                        efforts=session.efforts,
                        default_effort=session.effort_option.current_value
                        if session.effort_option is not None
                        else None,
                    )
        self.permission_modes = permission_modes
        self.provider_permission_mode = session.permission_mode
        self.default_model = default_model
        self.set_model_catalog(models, model_meta)

    @property
    def default_permission_mode(self) -> str | None:
        return self.config.permission_mode or self.provider_permission_mode

    async def run(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_address: ChannelAddress | None = None,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: OutputSpec[RunOutputDataT] | None = None,
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[None] = None,
        deps: None = None,
        model_settings: AgentModelSettings[None] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[None] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[None]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[None]] | None = None,
        event_stream_handler: EventStreamHandler[None] | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> AgentRunResult[str | RunOutputDataT]:
        """Collect the same agent stream used by the reflex."""
        if event_stream_handler is not None:
            raise ValueError("Use run_stream_events to observe outbound ACP events")
        result: AgentRunResult[str | RunOutputDataT] | None = None
        async with self.run_stream_events(
            user_prompt,
            conversation_address=conversation_address,
            invocation=invocation,
            source_thread_address=source_thread_address,
            source_thread_message_ids=source_thread_message_ids,
            run_name=run_name,
            output_type=output_type,
            deferred_tool_results=deferred_tool_results,
            deferred_suspender=deferred_suspender,
            model=model,
            effort=effort,
            interactive=interactive,
            instructions=instructions,
            deps=deps,
            model_settings=model_settings,
            usage_limits=usage_limits,
            metadata=metadata,
            output_retries=output_retries,
            infer_name=infer_name,
            toolsets=toolsets,
            builtin_tools=builtin_tools,
            capabilities=capabilities,
            spec=spec,
        ) as events:
            async for event in events:
                if isinstance(event, AgentRunResultEvent):
                    result = event.result
        if result is None:
            raise RuntimeError("The ACP stream ended without a result")
        return result

    def run_stream_events(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
        source_thread_address: ChannelAddress | None = None,
        source_thread_message_ids: Sequence[UUID7] | None = None,
        run_name: str | None = None,
        output_type: OutputSpec[RunOutputDataT] | None = None,
        deferred_tool_results: DeferredToolResults | None = None,
        deferred_suspender: DeferredSuspender | None = None,
        model: Model | KnownModelName | str | None = None,
        effort: str | None = None,
        interactive: bool = True,
        instructions: AgentInstructions[None] = None,
        deps: None = None,
        model_settings: AgentModelSettings[None] | None = None,
        usage_limits: UsageLimits | None = None,
        metadata: AgentMetadata[None] | None = None,
        output_retries: int | None = None,
        infer_name: bool = True,
        toolsets: Sequence[AbstractToolset[None]] | None = None,
        builtin_tools: Sequence[AgentNativeTool[None]] | None = None,
        capabilities: Sequence[AgentCapability[None]] | None = None,
        spec: AgentSpecInput | None = None,
    ) -> ReactEventStream[str | RunOutputDataT]:
        """Run the supplied prompt in this agent's conversation and workspace."""
        if (
            any(
                value is not None
                for value in (
                    output_type,
                    model_settings,
                    usage_limits,
                    metadata,
                    output_retries,
                    toolsets,
                    builtin_tools,
                    spec,
                )
            )
            or capabilities
        ):
            raise ValueError(
                "Outbound ACP accepts text prompts, model and effort selection"
            )
        if instructions is not None and not isinstance(instructions, str):
            raise ValueError("Outbound ACP requires text instructions")
        if deferred_tool_results is not None:
            resumed = self.resumed_prompt(deferred_tool_results)
            user_prompt = [
                *([user_prompt] if isinstance(user_prompt, str) else user_prompt or []),
                resumed,
            ]
        if instructions:
            user_prompt = [
                tagged("instructions", instructions),
                *([user_prompt] if isinstance(user_prompt, str) else user_prompt or []),
            ]
        if model is not None and not isinstance(model, str):
            raise ValueError("Outbound ACP requires a model identifier")
        return ReactEventStream(
            self.observe_run(
                self.stream(
                    user_prompt,
                    conversation_address,
                    invocation,
                    source_thread_address,
                    source_thread_message_ids,
                    run_name,
                    deferred_suspender if interactive else None,
                    self.resolve_model(model),
                    effort,
                )
            )
        )

    async def stream(
        self,
        user_prompt: str | Sequence[UserContent] | None,
        address: ChannelAddress,
        invocation: Invocation,
        source_address: ChannelAddress | None,
        source_message_ids: Sequence[UUID7] | None,
        run_name: str | None,
        suspender: DeferredSuspender | None,
        model: str | None,
        effort: str | None,
    ) -> AsyncGenerator[ReactStreamEvent[str]]:
        async with self.conversation_locks.hold(str(invocation.conversation.id)):
            conversation = await self.conversations.get(
                invocation.conversation.id, with_runs=False
            )
            self.check_conversation(conversation, thread_id=invocation.thread_id)
            if (
                conversation.external_id
                and not self.validates_session_cwd
                and await self.conversations.latest_cwd(conversation.id)
                != invocation.workspace.path
            ):
                raise ValueError(
                    "ACP cannot resume a session in a different or unverified workspace"
                )
            async with aclosing(
                self.execute(
                    user_prompt,
                    address,
                    replace(invocation, conversation=conversation),
                    source_address,
                    source_message_ids,
                    run_name,
                    suspender,
                    model,
                    effort,
                )
            ) as events:
                async for event in events:
                    yield event

    async def execute(
        self,
        user_prompt: str | Sequence[UserContent] | None,
        address: ChannelAddress,
        invocation: Invocation,
        source_address: ChannelAddress | None,
        source_message_ids: Sequence[UUID7] | None,
        run_name: str | None,
        suspender: DeferredSuspender | None,
        model: str | None,
        effort: str | None,
    ) -> AsyncGenerator[ReactStreamEvent[str]]:
        provider = self.config.provider
        conversation = invocation.conversation
        self.check_conversation(conversation, thread_id=invocation.thread_id)
        blocks: list[ContentBlock] = []
        for part in (
            [user_prompt] if isinstance(user_prompt, str) else user_prompt or []
        ):
            if isinstance(part, str | TextContent):
                blocks.append(
                    schema.TextContentBlock(
                        type="text",
                        text=part.content if isinstance(part, TextContent) else part,
                        field_meta={
                            COMMAND_METADATA_KEY: part.metadata.model_dump(mode="json")
                        }
                        if isinstance(part, TextContent)
                        and isinstance(part.metadata, AcpCommand)
                        else None,
                    )
                )
            elif isinstance(part, BinaryContent):
                data = base64.b64encode(part.data).decode("ascii")
                if part.media_type.startswith("image/"):
                    blocks.append(acp.image_block(data, part.media_type))
                else:
                    blocks.append(
                        schema.EmbeddedResourceContentBlock(
                            type="resource",
                            resource=schema.BlobResourceContents(
                                uri=f"attachment:{len(blocks)}",
                                blob=data,
                                mime_type=part.media_type,
                            ),
                        )
                    )
            else:
                raise ValueError(
                    "Unsupported ACP prompt content; provide text or inline file bytes"
                )
        if blocks and all(
            isinstance(block, schema.TextContentBlock) and not block.field_meta
            for block in blocks
        ):
            blocks = [
                acp.text_block(
                    "\n".join(
                        block.text
                        for block in blocks
                        if isinstance(block, schema.TextContentBlock)
                    )
                )
            ]
        if not blocks or all(
            isinstance(block, schema.TextContentBlock) and not block.text.strip()
            for block in blocks
        ):
            raise ValueError("ACP requires a non-empty prompt")
        effort = await self.resolve_effort(conversation, model=model, effort=effort)
        sender = await self.octomate.users.profile(
            address.channel_tentacle_id, address.user_id
        )
        if sender is None or invocation.owner_id is None:
            raise ValueError("Outbound ACP requires a registered user")
        if sender.user_id != invocation.owner_id:
            raise ValueError("ACP sender and invocation owners do not match")
        updates: asyncio.Queue[
            StreamEvent | ActionBatchEvent | ActionBatchAnsweredEvent | None
        ] = asyncio.Queue()
        session_id: str | None = None
        env = self.runtime_environment(invocation)
        state_paths = (
            (Path(env["HOME"]),)
            if provider.execution == "habitat"
            and isinstance(invocation.habitat, WorkspaceHabitat)
            else ()
        )

        async def handle(
            method: str, params: JsonValue | None, notification: bool
        ) -> JsonValue | None:
            if notification:
                return None
            if method == "session/request_permission":
                request = schema.RequestPermissionRequest.model_validate(params)
            elif method == "elicitation/create":
                if suspender is None:
                    raise acp.RequestError.invalid_params(
                        {"reason": "Form elicitation was not negotiated"}
                    )
                request = schema.CreateFormSessionElicitationRequest.model_validate(
                    params
                )
                if request.requested_schema.type != "object":
                    raise acp.RequestError.invalid_params(
                        {"reason": "ACP forms require an object schema"}
                    )
            else:
                if client_workspace is not None:
                    return await client_workspace.handle(method, params)
                raise acp.RequestError.method_not_found(method)
            if request.session_id != session_id:
                raise acp.RequestError.invalid_params({"reason": "Unknown session"})
            response = (
                await self.permission(request, suspender, updates)
                if isinstance(request, schema.RequestPermissionRequest)
                else await self.elicit(request, suspender, updates)
            )
            return json_value_adapter.validate_python(
                response.model_dump(mode="json", by_alias=True, exclude_none=True)
            )

        async with (
            workspace(
                invocation.habitat, str(invocation.cwd), state_paths=state_paths
            ) as client_workspace,
            NativeAcpClient.connect(
                provider,
                handle,
                schema.InitializeRequest(
                    protocol_version=acp.PROTOCOL_VERSION,
                    client_capabilities=schema.ClientCapabilities(
                        fs=schema.FileSystemCapabilities(
                            read_text_file=True, write_text_file=True
                        )
                        if client_workspace is not None
                        else None,
                        terminal=client_workspace is not None,
                        elicitation=schema.ElicitationCapabilities(
                            form=schema.ElicitationFormCapabilities()
                        )
                        if suspender is not None
                        else None,
                    ),
                ),
                habitat=client_workspace.habitat
                if provider.execution == "habitat" and client_workspace is not None
                else invocation.habitat,
                cwd=str(invocation.cwd),
                env=env,
            ) as client,
            AsyncExitStack() as credentials,
        ):
            if client_workspace is not None:
                client_workspace.session_id = conversation.external_id
            mcp_servers = await credentials.enter_async_context(
                self.mcp_servers(
                    client,
                    invocation.owner_id,
                    conversation.id,
                    habitat=invocation.habitat,
                )
            )
            native = await credentials.enter_async_context(
                self.ink.session(
                    client, str(invocation.cwd), mcp_servers, conversation.external_id
                )
            )
            session_id = native.session_id
            if conversation.external_id is None:
                await self.conversations.set_external_id(conversation, session_id)
            if client_workspace is not None:
                client_workspace.session_id = session_id
            selected_model = await native.select_model(client.connection, model)
            await native.select_effort(client.connection, effort)
            await native.select_mode(
                client.connection,
                conversation.permission_mode or self.config.permission_mode,
            )
            capabilities = client.initialization.agent_capabilities
            prompt_capabilities = (
                capabilities.prompt_capabilities if capabilities is not None else None
            )
            for block in blocks:
                if isinstance(block, schema.ImageContentBlock) and (
                    prompt_capabilities is None or not prompt_capabilities.image
                ):
                    raise ValueError("The ACP provider does not support image prompts")
                if isinstance(block, schema.EmbeddedResourceContentBlock) and (
                    prompt_capabilities is None
                    or not prompt_capabilities.embedded_context
                ):
                    raise ValueError("The ACP provider does not support embedded files")
            request = schema.PromptRequest(session_id=session_id, prompt=blocks)
            selection = AcpRunMetadata(
                phase="started",
                model=selected_model,
                effort=native.effort_option.current_value
                if native.effort_option
                else None,
                permission_mode=native.permission_mode,
            )
            async with (
                self.driving(session_id),
                aclosing(
                    self.invoke(
                        client,
                        invocation,
                        request,
                        address,
                        sender,
                        source_address,
                        source_message_ids,
                        run_name,
                        updates,
                        selected_model,
                        selection,
                    )
                ) as events,
            ):
                async for event in events:
                    yield event

    async def permission(
        self,
        request: schema.RequestPermissionRequest,
        suspender: DeferredSuspender | None,
        updates: asyncio.Queue[
            StreamEvent | ActionBatchEvent | ActionBatchAnsweredEvent | None
        ],
    ) -> schema.RequestPermissionResponse:
        """Route provider approvals through the existing live deferred-action flow."""
        if suspender is None:
            return schema.RequestPermissionResponse(
                outcome=schema.DeniedOutcome(outcome="cancelled")
            )
        # A boolean card cannot express a provider's remembered scope or distinguish
        # several options of the same kind. Present its exact options in that case.
        simple = len({option.kind for option in request.options}) == len(
            request.options
        ) and all(
            option.kind in {"allow_once", "reject_once"} for option in request.options
        )
        names = [option.name for option in request.options]
        labels = {
            option.name
            if names.count(option.name) == 1
            else f"{option.name} ({option.option_id})": option
            for option in request.options
        }
        call = ToolCallPart(
            tool_name=request.tool_call.title or "ACP tool",
            tool_call_id=request.tool_call.tool_call_id,
            args=request.tool_call.model_dump_json(by_alias=True, exclude_none=True)
            if simple
            else {
                "questions": [
                    {
                        "question": f"Permission: {request.tool_call.title or 'ACP tool'}",
                        "choices": list(labels)[:MAX_QUESTION_CHOICES],
                        "hint": request.tool_call.model_dump_json(
                            by_alias=True, exclude_none=True
                        )
                        + "\nOptions: "
                        + "; ".join(labels),
                    }
                ]
            },
        )
        batch = await self.await_human(
            DeferredToolRequests(approvals=[call])
            if simple
            else DeferredToolRequests(calls=[call]),
            suspender,
            updates,
        )
        option: schema.PermissionOption | None = None
        if batch is not None and simple:
            action = batch.approvals[0]
            # ACP's allow_always has provider-defined scope, not allow_session scope.
            if not action.metadata.get("allow_session"):
                kind = "allow_once" if action.result else "reject_once"
                option = next(
                    (option for option in request.options if option.kind == kind), None
                )
        elif batch is not None:
            answer = batch.questions[0].result
            option = labels.get(answer) if isinstance(answer, str) else None
        if option is None:
            return schema.RequestPermissionResponse(
                outcome=schema.DeniedOutcome(outcome="cancelled")
            )
        return schema.RequestPermissionResponse(
            outcome=schema.AllowedOutcome(
                outcome="selected", option_id=option.option_id
            )
        )

    async def elicit(
        self,
        request: schema.CreateFormSessionElicitationRequest,
        suspender: DeferredSuspender | None,
        updates: asyncio.Queue[
            StreamEvent | ActionBatchEvent | ActionBatchAnsweredEvent | None
        ],
    ) -> schema.CreateElicitationResponse:
        """Answer a negotiated form on its live ACP request, preserving field types."""
        if suspender is None:
            return schema.CancelElicitationResponse(action="cancel")
        form = AcpForm(request, self.id)
        batch = await self.await_human(
            DeferredToolRequests(
                calls=[
                    ToolCallPart(
                        tool_name="acp_elicitation",
                        tool_call_id=request.tool_call_id or str(uuid7()),
                        args={"questions": form.questions()},
                    )
                ]
            ),
            suspender,
            updates,
            form=form,
        )
        if batch is None:
            return schema.CancelElicitationResponse(action="cancel")
        decision = form.decision(batch)
        if decision in {"Decline", "Cancel"}:
            await self.octomate.deferred_actions.mark_batch(
                batch.id, "completed", completed=True
            )
            return (
                schema.DeclineElicitationResponse(action="decline")
                if decision == "Decline"
                else schema.CancelElicitationResponse(action="cancel")
            )
        if decision != "Submit":
            await self.octomate.deferred_actions.mark_batch(batch.id, "failed")
            raise ValueError("Select Submit, Decline, or Cancel for the ACP form")
        try:
            content = form.content(batch)
        except ValueError:
            await self.octomate.deferred_actions.mark_batch(batch.id, "failed")
            raise
        return schema.AcceptElicitationResponse(action="accept", content=content)

    async def await_human(
        self,
        requests: DeferredToolRequests,
        suspender: DeferredSuspender,
        updates: asyncio.Queue[
            StreamEvent | ActionBatchEvent | ActionBatchAnsweredEvent | None
        ],
        *,
        form: AcpForm | None = None,
    ) -> DeferredActionBatch | None:
        """Collect partial card replies without ending the provider's live request.

        Timeout or transport cancellation expires the batch so a late reply cannot
        be delivered to another request. Forms keep draft answers editable until
        an explicit submission passes validation.
        """
        batch_id = uuid7()
        future: asyncio.Future[DeferredActionBatchResponse] = (
            asyncio.get_running_loop().create_future()
        )
        self.pendings[batch_id] = future
        try:
            updates.put_nowait(await suspender.pause(requests, batch_id=batch_id))
            batch: DeferredActionBatch | None = None
            complete = False
            async with asyncio.timeout(self.config.approval_timeout):
                while not complete:
                    response = await future
                    future = asyncio.get_running_loop().create_future()
                    self.pendings[batch_id] = future
                    batch = await self.octomate.deferred_actions.resolve_batch(
                        response, finalize=form is None
                    )
                    complete = await self.review_response(
                        batch, response, form, updates
                    )
            return batch
        except (TimeoutError, asyncio.CancelledError) as error:
            cancelled = await drain_task(
                asyncio.create_task(
                    self.octomate.deferred_actions.mark_batch(batch_id, "expired")
                )
            )
            if cancelled or isinstance(error, asyncio.CancelledError):
                raise asyncio.CancelledError from error
            return None
        finally:
            self.pendings.pop(batch_id, None)
            future.cancel()

    async def review_response(
        self,
        batch: DeferredActionBatch,
        response: DeferredActionBatchResponse,
        form: AcpForm | None,
        updates: asyncio.Queue[
            StreamEvent | ActionBatchEvent | ActionBatchAnsweredEvent | None
        ],
    ) -> bool:
        """Settle permission replies; keep form drafts open until a valid submission."""
        if form is None:
            updates.put_nowait(ActionBatchAnsweredEvent.of(response))
            return batch.completed
        decision = form.decision(batch)
        if decision in {"Decline", "Cancel"}:
            return True
        if decision != "Submit":
            await self.octomate.deferred_actions.publish_update(batch)
            return False
        try:
            form.content(batch)
        except AcpFormValidationError as error:
            control = max(batch.questions, key=lambda action: action.position)
            await self.octomate.deferred_actions.review_questions(
                batch.id, errors=error.errors, reset=control.id
            )
            return False
        await self.octomate.deferred_actions.submit_questions(batch.id)
        return True

    @asynccontextmanager
    async def mcp_servers(
        self,
        client: NativeAcpClient,
        user_id: UUID7,
        conversation_id: UUID7,
        *,
        habitat: Habitat,
    ) -> AsyncGenerator[list[schema.HttpMcpServer]]:
        """Supply remote Octomate MCP with the caller's shared runtime API key."""
        if not self.gateway:
            yield []
            return
        capabilities = client.initialization.agent_capabilities
        if (
            capabilities is None
            or capabilities.mcp_capabilities is None
            or not capabilities.mcp_capabilities.http
        ):
            raise ValueError("The ACP provider must support HTTP MCP servers")
        auth = self.octomate.auth
        if auth is None or user_id is None:
            raise ValueError(
                "ACP MCP access requires a registered user and authentication"
            )
        issued = await auth.runtime_api_key(user_id, agent_id=self.id, scopes=["mcp"])
        if issued.bearer is None:
            raise RuntimeError("Issued runtime API key has no bearer")
        yield [
            schema.HttpMcpServer(
                name=OCTOMATE_SERVER_NAME,
                type="http",
                url=f"{habitat.core_url}{OCTOMATE_MCP_PATH}",
                headers=[
                    schema.HttpHeader(
                        name="Authorization",
                        value=f"Bearer {issued.bearer.get_secret_value()}",
                    ),
                    schema.HttpHeader(
                        name=CONVERSATION_HEADER, value=str(conversation_id)
                    ),
                ],
            )
        ]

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
        conversation = invocation.conversation
        interruption = invocation.interruption
        interruption.check()
        history = AcpHistory(request)
        history.response.model_name = model
        history.run_metadata = selection
        history.request.metadata = {
            **(history.request.metadata or {}),
            "selection": selection.model_dump(
                mode="json",
                include={"model", "effort", "permission_mode"},
                exclude_none=True,
            ),
        }
        run_id = str(uuid7())
        failed = False
        turn = self.ink.prompt(client, request, interruption, updates.put_nowait)
        prompt = await turn.__aenter__()
        try:
            while (event := await updates.get()) is not None:
                if isinstance(event, ActionBatchEvent | ActionBatchAnsweredEvent):
                    yield event
                    continue
                for wire in history.feed(
                    schema.SessionNotification.model_validate(event.message["params"])
                ):
                    yield wire
            for wire in history.end_part():
                yield wire
            response = await asyncio.shield(prompt)
            history.request.metadata = {
                **(history.request.metadata or {}),
                "stop_reason": response.stop_reason,
            }
            if response.usage is not None:
                history.set_usage(response.usage)
        except (asyncio.CancelledError, GeneratorExit):
            failed = True
            history.request.metadata = {
                **(history.request.metadata or {}),
                "stop_reason": "cancelled",
            }
            raise
        except Exception as error:
            failed = True
            if history.run_metadata is not None:
                info = history.run_metadata.model_copy(update={"phase": "failed"})
                history.run_metadata = info
                history.response.metadata = {
                    **(history.response.metadata or {}),
                    RUN_METADATA_KEY: info.model_dump(mode="json", exclude_none=True),
                }
                logger.warning(
                    "ACP run failed: run=%s session=%s turn=%s trace=%s",
                    run_id,
                    request.session_id,
                    info.turn_id,
                    info.trace_id,
                )
            history.request.metadata = {
                **(history.request.metadata or {}),
                "error": str(error),
            }
            raise
        finally:
            with CancelScope(shield=True):
                try:
                    await turn.__aexit__(None, None, None)
                finally:
                    await self.record(
                        invocation,
                        history,
                        run_id,
                        address,
                        sender,
                        source_address,
                        source_message_ids,
                        run_name,
                        updates,
                        model,
                        failed=failed or interruption.requested,
                        permission_mode=selection.permission_mode,
                    )
        interruption.check()
        yield AgentRunResultEvent(
            AgentRunResult(
                output=history.answer,
                _state=GraphAgentState(
                    message_history=history.messages,
                    usage=history.usage,
                    run_id=run_id,
                    conversation_id=str(conversation.id),
                ),
            )
        )

    async def record(
        self,
        invocation: Invocation,
        history: AcpHistory,
        run_id: str,
        address: ChannelAddress,
        sender: UserProfile,
        source_address: ChannelAddress | None,
        source_message_ids: Sequence[UUID7] | None,
        run_name: str | None,
        updates: asyncio.Queue[
            StreamEvent | ActionBatchEvent | ActionBatchAnsweredEvent | None
        ],
        model: str | None,
        *,
        failed: bool,
        permission_mode: str | None,
    ) -> None:
        """Bind existing inbound messages and preserve partial replies on failure."""
        while not updates.empty():
            pending = updates.get_nowait()
            if isinstance(pending, StreamEvent):
                history.feed(
                    schema.SessionNotification.model_validate(pending.message["params"])
                )
        info = history.run_metadata
        if info is not None:
            if info.phase == "started":
                info = info.model_copy(
                    update={
                        "phase": "failed" if failed else "completed",
                        "timestamp": datetime.now(UTC),
                    }
                )
            history.run_metadata = info
            history.response.metadata = {
                **(history.response.metadata or {}),
                RUN_METADATA_KEY: info.model_dump(mode="json", exclude_none=True),
            }
            history.response.timestamp = info.timestamp or datetime.now(UTC)
        run = await self.conversations.record_agent_run(
            invocation.conversation,
            run_id,
            history.messages,
            name=run_name,
            model_name=history.response.model_name or model,
            permission_mode=history.run_metadata.permission_mode
            if history.run_metadata
            else permission_mode,
            native_turn_id=history.run_metadata.turn_id
            if history.run_metadata
            else None,
            context_window=history.context_window,
            context_used=history.context_used,
            cwd=invocation.workspace.path,
            external_id=history.prompt.session_id,
            parent_run_id=invocation.parent_run_id,
            parent_tool_call_id=invocation.parent_tool_call_id,
        )
        if run is None:
            raise RuntimeError("ACP run did not retain its request")
        if source_message_ids:
            await self.threads.bind_messages(
                list(source_message_ids),
                run.messages[0].id,
                kind="request_source",
                run_id=run.id,
            )
            source_thread = await self.threads.ensure(source_address or address)
            await self.threads.advance_prompt_cursor(
                source_thread, source_message_ids[-1]
            )
        if failed and history.answer:
            reply = await self.threads.record_outbound(
                address,
                agent_tentacle_id=self.id,
                segments=[TextSegment(data={"text": history.answer})],
                sender=sender,
            )
            await self.threads.bind_messages(
                [reply.id],
                run.messages[1].id,
                kind="assistant_reply",
                run_id=run.id,
            )
