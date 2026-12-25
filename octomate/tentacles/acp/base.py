"""Run outbound ACP providers through the agent interface."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Sequence
from contextlib import (
    AsyncExitStack,
    aclosing,
    asynccontextmanager,
)
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, ClassVar, Self

import acp
from acp import schema
from acp.connection import StreamDirection, StreamEvent
from acp.utils import notify_model, request_model
from anyio import CancelScope
from pydantic import UUID7, JsonValue
from pydantic_ai import (
    AgentCapability,
    AgentModelSettings,
    AgentNativeTool,
    AgentRunResult,
    AgentRunResultEvent,
    RunUsage,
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
from pydantic_ai.messages import ToolCallPart, UserContent
from pydantic_ai.models import KnownModelName, Model
from pydantic_ai.output import OutputSpec
from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults
from pydantic_ai.toolsets import AbstractToolset
from uuid_utils.compat import uuid7

from octomate.config.acp import AcpAgentConfig
from octomate.config.habitat import HabitatMode
from octomate.events import (
    ActionBatchAnsweredEvent,
    ActionBatchEvent,
    RunReadyEvent,
)
from octomate.managers.habitat import Invocation, RunInterrupted
from octomate.mcp.gateway import CONVERSATION_HEADER
from octomate.mcp.reh import RehMcpGateway
from octomate.mcp.server import (
    OCTOMATE_MCP_PATH,
    OCTOMATE_SERVER_NAME,
    octomate_instructions,
)
from octomate.providers import ProviderRegistry
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.deferred import MAX_QUESTION_CHOICES, DeferredActionBatch
from octomate.schemas.model import ModelMeta
from octomate.schemas.segments import TextSegment
from octomate.schemas.user import UserProfile
from octomate.signals import DeferredActionBatchResponse
from octomate.tentacles.acp.adapter import json_value_adapter
from octomate.tentacles.acp.client import (
    AcpProviderRoute,
    NativeAcpClient,
    NativeAcpSession,
)
from octomate.tentacles.acp.elicitation import AcpForm, AcpFormValidationError
from octomate.tentacles.acp.history import AcpHistory
from octomate.tentacles.acp.ink import AcpInk
from octomate.tentacles.acp.workspace import workspace
from octomate.tentacles.agent import AgentSpecInput, AgentTentacle
from octomate.tentacles.deferred import DeferredSuspender
from octomate.tentacles.stream import ReactEventStream, ReactStreamEvent
from octomate.types.providers import HostProvider
from octomate.utils import complete_on_cancel

if TYPE_CHECKING:
    from octomate.base import Octomate
    from octomate.managers.auth import AuthManager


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
    habitable: ClassVar[tuple[HabitatMode, ...]] = ("native", "hosted")
    in_process: ClassVar[bool] = True

    config: AcpAgentConfig  # ty: ignore[incompatible-mutable-override]
    ink: AcpInk  # ty: ignore[incompatible-mutable-override]
    providers: ProviderRegistry
    provider_routes: list[AcpProviderRoute]
    provider_permission_mode: str | None = None

    def __init__(
        self,
        id: str,
        octomate: Octomate,
        *,
        config: AcpAgentConfig,
        auth: AuthManager | None,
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
            config=config,
        )
        self.ink = AcpInk()
        self.providers = octomate.providers
        self.provider_routes = []
        self.gateway = config.gateway
        self.pendings = {}
        self.conversations = octomate.conversations
        self.workspaces = octomate.workspaces
        self.models = {}

    async def __aenter__(self) -> Self:
        """Discover a harness catalog without prompting or creating Octomate history."""

        async def handle(
            method: str, params: JsonValue | None, notification: bool
        ) -> JsonValue | None:
            if notification:
                return None
            raise acp.RequestError.method_not_found(method)

        # Request per-model recommendations only during discovery.
        discovery = schema.ClientCapabilities(
            field_meta={
                "jetbrains": {
                    "air": {"version": 1, "capabilities": ["recommendedValue"]}
                }
            }
        )
        with TemporaryDirectory(prefix="octomate-acp-") as cwd:
            async with NativeAcpClient.connect(
                self.config.provider,
                handle,
                schema.InitializeRequest(
                    protocol_version=acp.PROTOCOL_VERSION,
                    client_capabilities=discovery,
                ),
            ) as client:
                identity = client.initialization.agent_info
                if identity:
                    self.providers.discovered[self.id] = HostProvider(identity.name)
                else:
                    self.providers.discovered.pop(self.id, None)
                self.provider_routes = await client.provider_routes()
                session = await client.new_session(
                    schema.NewSessionRequest(cwd=cwd, mcp_servers=[])
                )
                self.permission_modes = session.permission_modes
                self.provider_permission_mode = session.permission_mode
                if self.config.permission_mode is not None:
                    self.check_permission_mode(self.config.permission_mode)
                self.models = (
                    {option.value: option.value for option in session.models}
                    if session.model_option is not None
                    else {"default": "default"}
                )
                self.default_model = (
                    session.model_option.current_value
                    if session.model_option is not None
                    else None
                )
                abilities = {
                    option.value: option.description or option.name
                    for option in session.models
                }
                self.model_meta = {}
                for model in self.models:
                    await session.select_model(client.connection, model)
                    self.model_meta[model] = ModelMeta(
                        abilities.get(model, self.description),
                        efforts=session.efforts,
                        default_effort=session.recommended_effort,
                    )
                capabilities = client.initialization.agent_capabilities
                if (
                    capabilities is not None
                    and capabilities.session_capabilities is not None
                    and capabilities.session_capabilities.close is not None
                ):
                    # Stop background session updates before closing the transport.
                    await request_model(
                        client.connection,
                        acp.AGENT_METHODS["session_close"],
                        schema.CloseSessionRequest(session_id=session.session_id),
                        schema.CloseSessionResponse,
                    )
        return await super().__aenter__()

    @property
    def default_permission_mode(self) -> str | None:
        return self.config.permission_mode or self.provider_permission_mode

    async def run(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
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
        stream: ReactEventStream[str | RunOutputDataT] = self.run_stream_events(
            user_prompt,
            conversation_address=conversation_address,
            invocation=invocation,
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
        )
        async with stream as events:
            async for event in events:
                if isinstance(event, AgentRunResultEvent):
                    result = event.result
        if result is None:
            raise RuntimeError("The ACP stream ended without a result")
        # ty loses the stream's output type when narrowing with isinstance.
        return result  # ty: ignore[unsound-return]

    def run_stream_events(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        conversation_address: ChannelAddress,
        invocation: Invocation,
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
                    deferred_tool_results,
                    instructions,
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
        if model is not None and not isinstance(model, str):
            raise ValueError("Outbound ACP requires a model identifier")
        return ReactEventStream(
            self.stream(
                user_prompt,
                conversation_address,
                invocation,
                source_thread_message_ids,
                run_name,
                deferred_suspender if interactive else None,
                self.resolve_model(model),
                effort,
            )
        )

    async def stream(
        self,
        user_prompt: str | Sequence[UserContent] | None,
        address: ChannelAddress,
        invocation: Invocation,
        source_message_ids: Sequence[UUID7] | None,
        run_name: str | None,
        suspender: DeferredSuspender | None,
        model: str | None,
        effort: str | None,
    ) -> AsyncGenerator[ReactStreamEvent[str]]:
        conversation = invocation.conversation
        self.check_conversation(conversation, thread_id=invocation.thread_id)
        effort = await self.resolve_effort(conversation, model=model, effort=effort)
        sender = await self.octomate.users.profile(
            address.channel_tentacle_id, address.user_id
        )
        if sender is None or invocation.owner_id is None:
            raise ValueError("Outbound ACP requires a registered user")
        updates: asyncio.Queue[
            StreamEvent | ActionBatchEvent | ActionBatchAnsweredEvent | None
        ] = asyncio.Queue()
        session_id: str | None = None
        env = invocation.habitat.environment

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

        if invocation.habitat.mode == "workspace":
            # The ACP adapter runs on the host. Only delegated tools use the sandbox PATH.
            env.pop("PATH", None)
            logger.warning(
                "ACP agent %s uses a workspace habitat: only filesystem and terminal "
                "operations delegated to the client are confined. The provider and "
                "its direct tools remain on the host. ACP cannot verify delegation; "
                "confirm provider support or choose a native or hosted habitat.",
                self.id,
            )

        async with (
            workspace(
                invocation.habitat if invocation.habitat.mode == "workspace" else None,
                str(invocation.cwd),
                additional_dirs=tuple(map(str, invocation.writable_dirs)),
            ) as client_workspace,
            AsyncExitStack() as credentials,
            NativeAcpClient.connect(
                self.config.provider,
                handle,
                schema.InitializeRequest(
                    protocol_version=acp.PROTOCOL_VERSION,
                    client_capabilities=schema.ClientCapabilities(
                        plan=schema.PlanCapabilities(),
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
                habitat=invocation.habitat
                if invocation.habitat.mode == "hosted"
                else None,
                cwd=str(invocation.cwd),
                env=env,
            ) as client,
        ):
            if provider_name := invocation.preferences.get("provider"):
                configured = self.providers.resolve(provider_name, configured_only=True)
                route = self.config.validate_provider(
                    configured, invocation.habitat.mode, self.provider_routes
                )
                await client.set_provider(
                    route, self.providers.build_provider(configured)
                )
            additional_directories = client.additional_directories(
                list(map(str, invocation.writable_dirs)) or None,
                required=bool(invocation.additional_dirs),
            )
            if client_workspace is not None:
                client_workspace.session_id = conversation.external_id
            mcp_servers = await credentials.enter_async_context(
                self.mcp_servers(client, invocation)
            )
            if conversation.external_id is None:
                native = await client.new_session(
                    schema.NewSessionRequest(
                        cwd=str(invocation.cwd),
                        additional_directories=additional_directories,
                        mcp_servers=[*mcp_servers],
                    )
                )
                session_id = native.session_id
                await self.conversations.set_external_id(conversation, session_id)
            else:
                capabilities = client.initialization.agent_capabilities
                session_id = conversation.external_id
                response: schema.LoadSessionResponse | schema.ResumeSessionResponse
                if capabilities is not None and capabilities.load_session:
                    response = await request_model(
                        client.connection,
                        acp.AGENT_METHODS["session_load"],
                        schema.LoadSessionRequest(
                            session_id=session_id,
                            cwd=str(invocation.cwd),
                            additional_directories=additional_directories,
                            mcp_servers=[*mcp_servers],
                        ),
                        schema.LoadSessionResponse,
                    )
                elif (
                    capabilities is not None
                    and capabilities.session_capabilities is not None
                    and capabilities.session_capabilities.resume is not None
                ):
                    response = await request_model(
                        client.connection,
                        acp.AGENT_METHODS["session_resume"],
                        schema.ResumeSessionRequest(
                            session_id=session_id,
                            cwd=str(invocation.cwd),
                            additional_directories=additional_directories,
                            mcp_servers=[*mcp_servers],
                        ),
                        schema.ResumeSessionResponse,
                    )
                else:
                    raise ValueError("The ACP provider cannot reopen this conversation")
                native = NativeAcpSession(
                    self.config.provider, str(invocation.cwd), session_id, response
                )
            if client_workspace is not None:
                client_workspace.session_id = session_id
            selected_model = await native.select_model(client.connection, model)
            await native.select_effort(client.connection, effort)
            await native.select_mode(
                client.connection,
                conversation.permission_mode
                or invocation.preferences.get("permission_mode"),
            )
            request = schema.PromptRequest(
                session_id=session_id,
                prompt=self.ink.prepare_prompt(
                    user_prompt,
                    client.initialization.agent_capabilities,
                    context="\n\n".join(
                        part
                        for part in (
                            invocation.project_context,
                            invocation.habitat.environment_instruction,
                            octomate_instructions()
                            if mcp_servers and invocation.habitat.mode == "hosted"
                            else None,
                        )
                        if part
                    ),
                ),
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
                        source_message_ids,
                        run_name,
                        updates,
                        selected_model,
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
            await complete_on_cancel(
                self.octomate.deferred_actions.mark_batch(batch_id, "expired")
            )
            if isinstance(error, asyncio.CancelledError):
                raise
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
        invocation: Invocation,
    ) -> AsyncGenerator[list[schema.HttpMcpServer]]:
        """Supply the MCP endpoint reachable by this harness."""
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
        habitat = invocation.habitat
        if invocation.habitat.mode == "hosted":
            yield [
                schema.HttpMcpServer(
                    name=OCTOMATE_SERVER_NAME,
                    type="http",
                    url=await RehMcpGateway.endpoint(self.octomate, invocation),
                    headers=[],
                )
            ]
            return
        user_id = invocation.owner_id
        conversation_id = invocation.conversation.id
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
        source_message_ids: Sequence[UUID7] | None,
        run_name: str | None,
        updates: asyncio.Queue[
            StreamEvent | ActionBatchEvent | ActionBatchAnsweredEvent | None
        ],
        model: str | None,
    ) -> AsyncGenerator[ReactStreamEvent[str]]:
        conversation = invocation.conversation
        interruption = invocation.interruption
        interruption.check()
        sent = asyncio.Event()
        history = AcpHistory(request, conversation.id)
        run_id = str(uuid7())

        def observe(event: StreamEvent) -> None:
            if (
                event.direction == StreamDirection.OUTGOING
                and event.message.get("method") == "session/prompt"
            ):
                sent.set()
            params = event.message.get("params")
            if (
                event.direction == StreamDirection.INCOMING
                and event.message.get("method") == "session/update"
                and isinstance(params, dict)
                and params.get("sessionId") == request.session_id
            ):
                updates.put_nowait(event)

        client.connection.add_observer(observe)
        prompt = asyncio.create_task(
            request_model(
                client.connection,
                acp.AGENT_METHODS["session_prompt"],
                request,
                schema.PromptResponse,
            )
        )
        prompt.add_done_callback(lambda task: updates.put_nowait(None))

        async def interrupt() -> None:
            await sent.wait()
            await notify_model(
                client.connection,
                acp.AGENT_METHODS["session_cancel"],
                schema.CancelNotification(session_id=request.session_id),
            )

        failed = False
        handling = interruption.handling(interrupt)
        await handling.__aenter__()
        try:
            ready = False
            while (event := await updates.get()) is not None:
                if not ready:
                    ready = True
                    yield RunReadyEvent()
                if isinstance(event, ActionBatchEvent | ActionBatchAnsweredEvent):
                    yield event
                    continue
                for wire in history.feed(event.message["params"]):
                    yield wire
            for wire in history.end_part():
                yield wire
            response = await asyncio.shield(prompt)
            assert history.request.metadata is not None
            history.request.metadata["stop_reason"] = response.stop_reason
            if response.usage is not None:
                assert history.response.metadata is not None
                # ACP agents disagree on whether these totals cover a turn or a session.
                history.response.metadata["usage"] = json_value_adapter.validate_json(
                    response.usage.model_dump_json(by_alias=True, exclude_none=True)
                )
        except (asyncio.CancelledError, GeneratorExit):
            failed = True
            assert history.request.metadata is not None
            history.request.metadata["stop_reason"] = "cancelled"
            with CancelScope(shield=True):
                await notify_model(
                    client.connection,
                    acp.AGENT_METHODS["session_cancel"],
                    schema.CancelNotification(session_id=request.session_id),
                )
                await prompt
            raise
        except Exception as error:
            failed = True
            assert history.request.metadata is not None
            history.request.metadata["error"] = str(error)
            if not prompt.done():
                await notify_model(
                    client.connection,
                    acp.AGENT_METHODS["session_cancel"],
                    schema.CancelNotification(session_id=request.session_id),
                )
                await prompt
            raise
        else:
            if response.stop_reason == "cancelled":
                failed = True
                raise RunInterrupted
        finally:
            await handling.__aexit__(None, None, None)
            with CancelScope(shield=True):
                await self.record(
                    invocation,
                    history,
                    run_id,
                    address,
                    sender,
                    source_message_ids,
                    run_name,
                    updates,
                    model,
                    failed=failed or interruption.requested,
                )
        interruption.check()
        yield AgentRunResultEvent(
            AgentRunResult(
                output=history.answer,
                _state=GraphAgentState(
                    message_history=history.messages,
                    usage=RunUsage(),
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
        source_message_ids: Sequence[UUID7] | None,
        run_name: str | None,
        updates: asyncio.Queue[
            StreamEvent | ActionBatchEvent | ActionBatchAnsweredEvent | None
        ],
        model: str | None,
        *,
        failed: bool,
    ) -> None:
        """Bind existing inbound messages and preserve partial replies on failure."""
        while not updates.empty():
            pending = updates.get_nowait()
            if isinstance(pending, StreamEvent):
                history.feed(pending.message["params"])
        if history.checklists:
            history.response.metadata = {
                **(history.response.metadata or {}),
                "todo_snapshots": [
                    snapshot.model_dump(mode="json")
                    for snapshot in history.checklists.values()
                ],
            }
        run = await self.conversations.record_agent_run(
            invocation.conversation,
            run_id,
            history.messages,
            name=run_name,
            model_name=model,
            context_window=history.context_window,
            context_used=history.context_used,
            cwd=Path(invocation.cwd),
            external_id=history.prompt.session_id,
            parent_run_id=invocation.parent_run_id,
            parent_tool_call_id=invocation.parent_tool_call_id,
        )
        assert run is not None
        await self.threads.bind_prompt_sources(
            source_message_ids,
            run_id=run.id,
            messages=run.messages,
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
