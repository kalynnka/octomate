"""One ACP agent over Octomate's registered model routes.

Public session IDs are thread UUIDs. Model option values identify a registered
agent and catalog model; provider session IDs remain on their conversations.
Sessions are private to their creating account, including before their first
message. A connection exclusively attaches the sessions it creates or reopens.

The cwd and additional directories select the owner's persistent project volumes.
Client tools and session-supplied MCP servers are unsupported. Agents use their
existing Octomate tools and linked MCP accounts.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

import acp
from acp import schema
from acp.connection import Connection
from anyio import CancelScope
from anyio.abc import ObjectReceiveStream
from pydantic import UUID7, JsonValue, TypeAdapter
from uuid_utils.compat import uuid7

from octomate.events import ActionBatchEvent, ReflexAsleepEvent, RunErrorEvent
from octomate.nerve import AgentTopic, Impulse, Nerves, ThreadTopic
from octomate.schemas.events import MessageEvent
from octomate.schemas.messages import ModelRequest, ModelResponse
from octomate.schemas.project import Project
from octomate.schemas.thread import Thread, ThreadKey, ThreadQuery
from octomate.schemas.triage import AgentRouteKey
from octomate.schemas.user import UserProfile
from octomate.signals import (
    DeferredActionBatchResponse,
    DrivenAwakeSignal,
    QuestionAnswer,
    StillAwake,
)
from octomate.tentacles.acp.adapter import (
    AcpTranslator,
    AcpUpdate,
    json_value_adapter,
    prompt_segments,
)
from octomate.tentacles.agent import AgentTentacle

if TYPE_CHECKING:
    from octomate.managers.conversation import ConversationManager
    from octomate.managers.deferred import DeferredActionManager
    from octomate.managers.invocation import InvocationManager, ResolvedPreferences
    from octomate.managers.project import ProjectManager
    from octomate.managers.thread import ThreadManager
    from octomate.managers.user import UserManager
    from octomate.managers.workspaces import WorkspaceManager
    from octomate.tentacles.acp.channel import AcpChannelTentacle
    from octomate.tentacles.base import Tentacle


@dataclass
class AcpSession:
    """A public thread's connection and active prompt state."""

    thread: Thread
    translator: AcpTranslator
    settings_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    prompt_scope: CancelScope | None = None
    running: bool = False  # A dispatched prompt has not emitted its asleep event.

    @property
    def selection(self) -> AgentRouteKey:
        """Read the selected agent and model from the active conversation."""
        agent_id = self.thread.active_agent_tentacle_id
        if agent_id is None:
            raise ValueError("The session has no selected agent")
        return AgentRouteKey(agent_id, self.thread.active_model)


@dataclass
class AcpBroker:
    """Serve one authenticated connection using kicks and a nerve subscription.

    Permission requests are answered directly with ACP request_permission.
    Questions use negotiated form elicitation; without that capability the prompt
    fails explicitly rather than fabricating answers. Disconnect and cancellation
    settle the graph before releasing session attachments.
    """

    tentacle: AcpChannelTentacle
    sender: UserProfile
    connection: Connection
    nerves: Nerves
    tentacles: dict[str, Tentacle]
    invocations: InvocationManager
    threads: ThreadManager
    conversations: ConversationManager
    projects: ProjectManager
    workspace_manager: WorkspaceManager
    users: UserManager
    deferred_actions: DeferredActionManager
    initialized: bool = False
    capabilities: schema.ClientCapabilities = field(
        default_factory=lambda: schema.ClientCapabilities()
    )
    sessions: dict[str, AcpSession] = field(default_factory=dict)
    disconnected: bool = False
    closed: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def agents(self) -> dict[str, AgentTentacle[Any, Any]]:
        return {
            id: tentacle
            for id, tentacle in self.tentacles.items()
            if isinstance(tentacle, AgentTentacle)
        }

    def routes(self, prepared: ResolvedPreferences) -> dict[str, AgentRouteKey]:
        agents = self.agents
        return {
            f"{agent_id}:{model or ''}": AgentRouteKey(agent_id, model)
            for agent_id, catalog in prepared.catalogs.items()
            if catalog.models and not agents[agent_id].closing
            for model in [None, *catalog.models]
        }

    def session(self, session_id: str) -> AcpSession:
        session = self.sessions.get(session_id)
        if session is None:
            raise ValueError("Session is not attached to this connection")
        return session

    def config_options(
        self,
        session: AcpSession,
        routes: dict[str, AgentRouteKey],
        modes: schema.SessionModeState | None,
    ) -> list[schema.SessionConfigOptionSelect | schema.SessionConfigOptionBoolean]:
        options: list[
            schema.SessionConfigOptionSelect | schema.SessionConfigOptionBoolean
        ] = [
            schema.SessionConfigOptionSelect(
                id="model",
                name="Model",
                category="model",
                type="select",
                current_value=f"{session.selection.agent_id}:{session.selection.model or ''}",
                options=[
                    schema.SessionConfigSelectOption(
                        value=value,
                        name=f"{route.agent_id} / {route.model or 'Default'}",
                    )
                    for value, route in routes.items()
                ],
            )
        ]
        if modes is not None:
            options.append(
                schema.SessionConfigOptionSelect(
                    id="mode",
                    name="Permissions",
                    category="mode",
                    type="select",
                    current_value=modes.current_mode_id,
                    options=[
                        schema.SessionConfigSelectOption(
                            value=mode.id, name=mode.name, description=mode.description
                        )
                        for mode in modes.available_modes
                    ],
                )
            )
        return options

    async def handle(
        self, method: str, params: JsonValue | None, notification: bool
    ) -> JsonValue | None:
        """Validate protocol payloads once, then dispatch typed session operations."""
        if notification:
            if method == "session/cancel" and self.initialized:
                request = schema.CancelNotification.model_validate(params)
                session = self.sessions.get(request.session_id)
                if session is not None and session.prompt_scope is not None:
                    session.prompt_scope.cancel()
            return None
        try:
            response = await self.request(method, params)
        except (ValueError, PermissionError, StillAwake) as error:
            raise acp.RequestError.invalid_params({"reason": str(error)}) from error
        return json_value_adapter.validate_python(
            response.model_dump(mode="json", by_alias=True, exclude_none=True)
        )

    async def request(
        self, method: str, params: JsonValue | None
    ) -> (
        schema.InitializeResponse
        | schema.NewSessionResponse
        | schema.LoadSessionResponse
        | schema.ResumeSessionResponse
        | schema.ListSessionsResponse
        | schema.PromptResponse
        | schema.SetSessionConfigOptionResponse
        | schema.SetSessionModeResponse
    ):
        if method == "initialize":
            if self.initialized:
                raise acp.RequestError.invalid_request(
                    {"reason": "Already initialized"}
                )
            request = schema.InitializeRequest.model_validate(params)
            self.capabilities = (
                request.client_capabilities or schema.ClientCapabilities()
            )
            self.initialized = True
            return schema.InitializeResponse(
                protocol_version=acp.PROTOCOL_VERSION,
                agent_info=schema.Implementation(name="octomate", version="1"),
                auth_methods=[],
                agent_capabilities=schema.AgentCapabilities(
                    auth=None,
                    load_session=True,
                    session_capabilities=schema.SessionCapabilities(
                        additional_directories=schema.SessionAdditionalDirectoriesCapabilities(),
                        list=schema.SessionListCapabilities(),
                        resume=schema.SessionResumeCapabilities(),
                    ),
                    mcp_capabilities=schema.McpCapabilities(),
                    prompt_capabilities=schema.PromptCapabilities(),
                ),
            )
        if not self.initialized:
            raise acp.RequestError.invalid_request({"reason": "Initialize first"})
        if method == "session/prompt":
            return await self.prompt(schema.PromptRequest.model_validate(params))
        prepared = await self.invocations.prepare(self.sender.user_id, self.agents, {})
        if method == "session/new":
            return await self.new_session(
                schema.NewSessionRequest.model_validate(params), prepared
            )
        if method in {"session/load", "session/resume"}:
            request_type = (
                schema.LoadSessionRequest
                if method == "session/load"
                else schema.ResumeSessionRequest
            )
            return await self.reopen(request_type.model_validate(params), prepared)
        if method == "session/list":
            return await self.list_sessions(
                schema.ListSessionsRequest.model_validate(params), prepared
            )
        routes = self.routes(prepared)
        if method == "session/set_config_option":
            request = schema.SetSessionConfigOptionSelectRequest.model_validate(
                params, strict=True
            )
            session = self.session(request.session_id)
            if request.config_id == "model" and request.value in routes:
                await self.select(session, routes[request.value], prepared)
            elif request.config_id == "mode":
                await self.set_mode(session, request.value)
            else:
                raise ValueError("Unknown configuration option")
            options = self.config_options(
                session, routes, await self.modes(session, prepared)
            )
            await self.update(
                request.session_id,
                schema.ConfigOptionUpdate(
                    session_update="config_option_update", config_options=options
                ),
            )
            return schema.SetSessionConfigOptionResponse(config_options=options)
        if method == "session/set_mode":
            request = schema.SetSessionModeRequest.model_validate(params)
            session = self.session(request.session_id)
            await self.set_mode(session, request.mode_id)
            await self.update(
                request.session_id,
                schema.ConfigOptionUpdate(
                    session_update="config_option_update",
                    config_options=self.config_options(
                        session, routes, await self.modes(session, prepared)
                    ),
                ),
            )
            return schema.SetSessionModeResponse()
        raise acp.RequestError.method_not_found(method)

    async def update(
        self,
        session_id: str,
        update: AcpUpdate | schema.UserMessageChunk | schema.ConfigOptionUpdate,
    ) -> None:
        payload = schema.SessionNotification(session_id=session_id, update=update)
        params = payload.model_dump(mode="json", by_alias=True, exclude_none=True)
        # The SDK's v1.16 schema uses id for the wire field planId.
        if isinstance(update, schema.AgentPlanContentUpdate):
            plan = params["update"]["plan"]
            plan["planId"] = plan.pop("id")
        elif isinstance(update, schema.AgentPlanRemovedUpdate):
            params["update"]["planId"] = params["update"].pop("id")
        await self.connection.send_notification(
            "session/update", json_value_adapter.validate_python(params)
        )

    async def new_session(
        self, request: schema.NewSessionRequest, prepared: ResolvedPreferences
    ) -> schema.NewSessionResponse:
        if request.mcp_servers:
            raise ValueError("Session-supplied MCP servers are not supported")
        owner_id = self.sender.user_id
        if owner_id is None:
            raise ValueError("Creating a session requires a registered owner")
        routes = self.routes(prepared)
        if not routes:
            raise ValueError("No agent models are available")
        entry = prepared.agent or next(iter(prepared.agents))
        selection = routes.get(f"{entry}:")
        if selection is None:
            if isinstance(reason := prepared.agents.get(entry), str):
                raise ValueError(reason)
            if prepared.agent is not None:
                raise ValueError("The preferred agent is unavailable")
            selection = next(iter(routes.values()))
        primary, additionals = await self.workspaces(
            selection, request.cwd, request.additional_directories, prepared
        )
        thread = await self.threads.ensure(
            ThreadKey(
                channel_tentacle_id=self.tentacle.id,
                chat_type="thread",
                chat_id=str(self.sender.user_id),
                channel_thread_id=uuid7().hex,
            ),
            project=primary,
            additional_projects=additionals,
            new=True,
            owner_id=self.sender.user_id,
        )
        session = AcpSession(
            thread, AcpTranslator(supports_plans=self.capabilities.plan is not None)
        )
        await self.select(session, selection, prepared)
        modes = await self.modes(session, prepared)
        self.sessions[str(thread.id)] = session
        self.tentacle.clients[thread.id] = self
        return schema.NewSessionResponse(
            session_id=str(thread.id),
            config_options=self.config_options(session, routes, modes),
            modes=modes,
        )

    async def workspaces(
        self,
        selection: AgentRouteKey,
        cwd: str,
        additional: list[str] | None,
        prepared: ResolvedPreferences,
    ) -> tuple[Project, list[Project]]:
        owner_id = self.sender.user_id
        if owner_id is None:
            raise ValueError("Workspace access requires a registered owner")
        paths = [PurePosixPath(path) for path in [cwd, *(additional or [])]]
        if any(not path.is_absolute() or ".." in path.parts for path in paths):
            raise ValueError("Workspace directories must be absolute")
        if len(set(paths)) != len(paths):
            raise ValueError("Workspace directories contain duplicates")
        habitat = self.invocations.habitat(prepared, selection.agent_id)
        available: dict[Path | PurePosixPath, Project] = {}
        cursor: str | None = None
        while True:
            page = await self.projects.list(
                owner_id, cursor=cursor, limit=100, enabled=True
            )
            for project in page.items:
                volume = project.volume.value
                if not volume.ephemeral:
                    available[habitat.path(volume)] = project
            if not page.has_more:
                break
            cursor = page.next_cursor
        projects: list[Project] = []
        for path in paths:
            project = available.get(path)
            if project is None:
                raise ValueError("Directory is not an owned project workspace")
            projects.append(project)
        if len({project.id for project in projects}) != len(projects):
            raise ValueError("Workspace projects contain duplicates")
        return projects[0], projects[1:]

    async def select(
        self,
        session: AcpSession,
        selection: AgentRouteKey,
        prepared: ResolvedPreferences,
    ) -> None:
        async with session.settings_lock:
            agent = self.agents[selection.agent_id]
            previous = session.thread.active_agent_tentacle_id
            projects = (
                await self.workspace_manager.projects_for(
                    session.thread, session.thread.owner_id
                )
                if session.thread.owner_id is not None
                else []
            )
            if previous is not None and projects:
                current = self.invocations.habitat(prepared, previous)
                target = self.invocations.habitat(prepared, agent.id)
                if any(
                    current.path(project.volume.value)
                    != target.path(project.volume.value)
                    for project in projects
                ):
                    raise ValueError(
                        "The selected model uses different workspace paths"
                    )
            conversation = await agent.resolve_conversation(
                session.thread.id,
                conversation_address=session.thread.key.address(
                    self.sender.channel_user_id
                ),
            )
            if (
                session.thread.active_agent_tentacle_id,
                session.thread.active_model,
            ) != selection:
                await self.threads.record_handoff(
                    session.thread,
                    to_agent_tentacle_id=selection.agent_id,
                    to_model=selection.model,
                    source_agent_tentacle_id=session.thread.active_agent_tentacle_id,
                    target_conversation_id=conversation.id,
                    reason="The ACP caller selected this model.",
                )

    async def set_mode(self, session: AcpSession, mode: str) -> None:
        async with session.settings_lock:
            agent = self.agents[session.selection.agent_id]
            conversation = await agent.resolve_conversation(
                session.thread.id,
                conversation_address=session.thread.key.address(
                    self.sender.channel_user_id
                ),
            )
            await agent.set_permission_mode(conversation, mode)

    async def modes(
        self, session: AcpSession, prepared: ResolvedPreferences
    ) -> schema.SessionModeState | None:
        agent = self.agents[session.selection.agent_id]
        if not agent.permission_modes:
            return None
        conversation = await agent.resolve_conversation(
            session.thread.id,
            conversation_address=session.thread.key.address(
                self.sender.channel_user_id
            ),
        )
        current = conversation.permission_mode
        if current is None:
            defaults = prepared.agents[agent.id]
            if isinstance(defaults, str):
                raise ValueError(defaults)
            current = defaults.get("permission_mode")
        if current is None:
            return None
        return schema.SessionModeState(
            current_mode_id=current,
            available_modes=[
                schema.SessionMode(
                    id=mode.value, name=mode.name, description=mode.description
                )
                for mode in agent.permission_modes
            ],
        )

    async def reopen(
        self,
        request: schema.LoadSessionRequest | schema.ResumeSessionRequest,
        prepared: ResolvedPreferences,
    ) -> schema.LoadSessionResponse | schema.ResumeSessionResponse:
        if request.mcp_servers:
            raise ValueError("Session-supplied MCP servers are not supported")
        thread_id = TypeAdapter(UUID7).validate_python(request.session_id)
        thread = await self.threads.get(thread_id, with_messages=True)
        if (
            thread is None
            or thread.channel_tentacle_id != self.tentacle.id
            or thread.chat_id != str(self.sender.user_id)
        ):
            raise ValueError("Session is unavailable")
        if thread.owner_id is None or thread.owner_id != self.sender.user_id:
            raise PermissionError("Only the thread owner may control this task")
        if thread.id in self.tentacle.clients:
            owner = self.tentacle.clients[thread.id]
            if not owner.disconnected:
                raise ValueError("Session is already attached to an ACP connection")
            await owner.closed.wait()
        session = AcpSession(
            thread, AcpTranslator(supports_plans=self.capabilities.plan is not None)
        )
        routes = self.routes(prepared)
        if session.selection not in routes.values():
            raise ValueError("The session's selected model is unavailable")
        primary, additionals = await self.workspaces(
            session.selection, request.cwd, request.additional_directories, prepared
        )
        if primary.id != thread.project_id:
            raise ValueError("Session cwd does not belong to its project")
        cwd = await self.session_cwd(thread, prepared)
        if cwd is not None and PurePosixPath(request.cwd) != cwd:
            raise ValueError("Session cwd does not match its working directory")
        # No await between checking and claiming the attachment.
        if thread.id in self.tentacle.clients:
            raise ValueError("Session is already attached to an ACP connection")
        self.tentacle.clients[thread.id] = self
        try:
            session.thread = await self.threads.set_additional_projects(
                thread, additionals
            )
        except BaseException:
            self.tentacle.clients.pop(thread.id)
            raise
        self.sessions[str(thread.id)] = session
        modes = await self.modes(session, prepared)
        if isinstance(request, schema.LoadSessionRequest):
            await self.replay(thread, session.translator)
            return schema.LoadSessionResponse(
                config_options=self.config_options(session, routes, modes),
                modes=modes,
            )
        return schema.ResumeSessionResponse(
            config_options=self.config_options(session, routes, modes),
            modes=modes,
        )

    async def replay(self, thread: Thread, translator: AcpTranslator) -> None:
        """Project the thread's original run archive and chat ledger into ACP history."""
        messages: list[ModelRequest | ModelResponse] = []
        cursor: str | None = None
        while True:
            page = await self.conversations.messages_page(thread.id, cursor, limit=100)
            messages.extend(page.items)
            if not page.has_more:
                break
            cursor = page.next_cursor
        represented = {
            reply.id
            for message in messages
            if isinstance(message, ModelResponse) and message.message_text
            for reply in message.thread_messages
            if reply.direction == "outbound"
            and reply.message_text == message.message_text
        }
        history = sorted(
            [
                *messages,
                *(
                    message
                    for message in thread.messages
                    if message.id not in represented
                ),
            ]
        )
        for message in history:
            for update in translator.replay(message):
                await self.update(str(thread.id), update)

    async def session_cwd(
        self, thread: Thread, prepared: ResolvedPreferences
    ) -> Path | PurePosixPath | None:
        for conversation in thread.conversations:
            if conversation.subagent_id:
                continue
            cwd = await self.conversations.latest_cwd(conversation.id)
            if cwd is not None:
                return cwd
        if thread.owner_id is None:
            return None
        agent = self.agents.get(thread.active_agent_tentacle_id or "")
        if agent is None:
            return None
        project = await self.projects.get(thread.owner_id, thread=thread)
        if project is None:
            return None
        habitat = self.invocations.habitat(prepared, agent.id)
        return habitat.path(project.volume.value)

    async def list_sessions(
        self, request: schema.ListSessionsRequest, prepared: ResolvedPreferences
    ) -> schema.ListSessionsResponse:
        owner_id = self.sender.user_id
        if owner_id is None:
            raise ValueError("Listing sessions requires a registered owner")
        offset = int(request.cursor or "0")
        if offset < 0:
            raise ValueError("Invalid session cursor")
        cwd = PurePosixPath(request.cwd) if request.cwd else None
        if cwd is not None and not cwd.is_absolute():
            raise ValueError("Workspace directory must be absolute")
        page = await self.threads.list_thread(
            ThreadQuery.model_validate(
                {
                    "limit": 100,
                    "offset": offset,
                    "order_by": ("-updated_at", "-id"),
                    "parent_thread_id": '{"is_null":true}',
                    "owner_id": json.dumps({"eq": str(owner_id)}),
                    "channel_tentacle_id": json.dumps({"eq": self.tentacle.id}),
                    "chat_id": json.dumps({"eq": str(owner_id)}),
                }
            )
        )
        sessions: list[schema.SessionInfo] = []
        for thread in page.items:
            workspace = await self.session_cwd(thread, prepared)
            if workspace is None:
                continue
            if cwd is not None and cwd != workspace:
                continue
            sessions.append(
                schema.SessionInfo(
                    session_id=str(thread.id),
                    cwd=str(workspace),
                    title=thread.title,
                    updated_at=thread.updated_at.isoformat(),
                )
            )
        return schema.ListSessionsResponse(
            sessions=sessions,
            next_cursor=str(offset + len(page.items)) if page.has_more else None,
        )

    async def prompt(self, request: schema.PromptRequest) -> schema.PromptResponse:
        session = self.session(request.session_id)
        if (
            session.prompt_scope is not None
            or session.thread.key in self.tentacle.octomate.active_reflexes
        ):
            raise StillAwake()
        stop_reason: schema.StopReason = "cancelled"
        with CancelScope() as scope:
            session.prompt_scope = scope
            try:
                prepared = await self.invocations.prepare(
                    self.sender.user_id, self.agents, {}
                )
                if session.selection not in self.routes(prepared).values():
                    raise ValueError("The selected model is unavailable")
                stop_reason = await self.run_prompt(session, request)
            finally:
                session.prompt_scope = None
        return schema.PromptResponse(stop_reason=stop_reason)

    async def settle(self, session: AcpSession) -> None:
        """Interrupt via the signal nerve and observe cleanup before detaching."""
        if not session.running:
            return
        with CancelScope(shield=True):
            async with self.nerves.events.subscribe(
                ThreadTopic(session.thread.key), replay=0
            ) as events:
                if self.tentacle.octomate.interrupt_thread(session.thread.key):
                    async for impulse in events:
                        if isinstance(impulse.event, ReflexAsleepEvent):
                            break
                session.running = False

    async def run_prompt(
        self, session: AcpSession, request: schema.PromptRequest
    ) -> schema.StopReason:
        event = MessageEvent(
            tentacle_id=self.tentacle.id,
            chat_type="thread",
            chat_id=session.thread.chat_id,
            channel_thread_id=session.thread.channel_thread_id,
            user_id=self.sender.channel_user_id,
            sender=self.sender,
            message_id=uuid7().hex,
            segments=prompt_segments(request),
            raw=request.model_dump_json(),
        )
        user = self.sender.user.value
        if user is None:
            raise ValueError("An ACP prompt requires a registered owner")
        await self.users.link_verified_profile(self.tentacle.id, user.username, user)
        session.translator.start_prompt()
        try:
            [inbound] = await self.threads.record_inbounds([event])
            signal: DrivenAwakeSignal | DeferredActionBatchResponse = DrivenAwakeSignal(
                [event],
                trigger_message=inbound,
            )
            while True:
                response = await self.drive(session, signal)
                if not isinstance(response, DeferredActionBatchResponse):
                    return response
                signal = response
        finally:
            await self.settle(session)

    async def drive(
        self,
        session: AcpSession,
        signal: DrivenAwakeSignal | DeferredActionBatchResponse,
    ) -> DeferredActionBatchResponse | schema.StopReason:
        async with self.nerves.events.subscribe(
            ThreadTopic(session.thread.key)
        ) as stream:
            recipient = session.selection.agent_id
            if isinstance(signal, DeferredActionBatchResponse):
                batch = await self.deferred_actions.get_batch(signal.batch_id)
                recipient = batch.agent_tentacle_id
            self.nerves.signals.dispatch(AgentTopic(recipient), signal)
            session.running = True
            response = await self.read_events(session, stream)
        return response

    async def read_events(
        self,
        session: AcpSession,
        stream: ObjectReceiveStream[Impulse],
    ) -> DeferredActionBatchResponse | schema.StopReason:
        """Translate the turn and answer live actions before awaiting its completion."""
        response: DeferredActionBatchResponse | None = None
        failure: RunErrorEvent | None = None
        async for impulse in stream:
            event = impulse.event
            if isinstance(event, ReflexAsleepEvent):
                session.running = False
                if event.outcome == "failed":
                    if failure is None:
                        error_data: dict[str, str] = {"reason": "Agent run failed"}
                    else:
                        error_data = {"reason": failure.message}
                        if failure.trace_id is not None:
                            error_data["trace_id"] = failure.trace_id
                    raise acp.RequestError.internal_error(error_data)
                if event.outcome == "cancelled":
                    return "cancelled"
                return response or "end_turn"
            if isinstance(event, RunErrorEvent):
                failure = event
            if isinstance(event, ActionBatchEvent):
                answer = await self.answer(str(session.thread.id), event)
                batch = await self.deferred_actions.get_batch(answer.batch_id)
                if batch.response_mode == "live":
                    self.nerves.signals.dispatch(
                        AgentTopic(batch.agent_tentacle_id), answer
                    )
                else:
                    response = answer
            for update in session.translator.translate(event):
                await self.update(str(session.thread.id), update)
        raise RuntimeError("The event stream ended before the turn settled")

    async def answer(
        self, session_id: str, event: ActionBatchEvent
    ) -> DeferredActionBatchResponse:
        response = DeferredActionBatchResponse(
            batch_id=TypeAdapter(UUID7).validate_python(event.batch_id),
            responder_id=self.sender.channel_user_id,
        )
        for approval in event.approvals:
            request = schema.RequestPermissionRequest(
                session_id=session_id,
                tool_call=schema.ToolCallUpdate(
                    tool_call_id=approval.tool_call_id,
                    title=approval.args.title,
                    status="pending",
                    raw_input=approval.args.args,
                    content=[
                        schema.ContentToolCallContent(
                            type="content",
                            content=acp.text_block(approval.args.description),
                        )
                    ]
                    if approval.args.description
                    else None,
                ),
                options=[
                    schema.PermissionOption(
                        option_id="allow", name="Allow once", kind="allow_once"
                    ),
                    schema.PermissionOption(
                        option_id="deny", name="Deny", kind="reject_once"
                    ),
                ],
            )
            result = schema.RequestPermissionResponse.model_validate(
                await self.connection.send_request(
                    "session/request_permission",
                    json_value_adapter.validate_python(
                        request.model_dump(
                            mode="json", by_alias=True, exclude_none=True
                        )
                    ),
                )
            )
            response.approvals[approval.id] = (
                result.outcome.outcome == "selected"
                and result.outcome.option_id == "allow"
            )
        for question in event.questions:
            elicitation = self.capabilities.elicitation
            if elicitation is None or elicitation.form is None:
                raise ValueError(
                    "This agent asked a question; the client must support form elicitation"
                )
            choices = question.args.get("choices") or []
            description = question.args.get("hint", "")
            if choices:
                description += "\nSuggested answers: " + "; ".join(choices)
            request = schema.CreateFormSessionElicitationRequest(
                session_id=session_id,
                tool_call_id=question.tool_call_id,
                message=question.args["question"],
                mode="form",
                requested_schema=schema.ElicitationSchema(
                    type="object",
                    properties={
                        "answer": schema.ElicitationStringPropertySchema(
                            type="string", description=description
                        )
                    },
                    required=["answer"],
                ),
            )
            result = TypeAdapter(schema.CreateElicitationResponse).validate_python(
                await self.connection.send_request(
                    "elicitation/create",
                    json_value_adapter.validate_python(
                        request.model_dump(
                            mode="json", by_alias=True, exclude_none=True
                        )
                    ),
                )
            )
            if isinstance(result, schema.AcceptElicitationResponse):
                response.answers[question.id] = TypeAdapter(
                    QuestionAnswer
                ).validate_python((result.content or {}).get("answer"))
            else:
                response.answers[question.id] = ""
        return response

    async def close(self) -> None:
        """Cancel active prompts before releasing this connection's attachments."""
        for session in self.sessions.values():
            if session.prompt_scope is not None:
                session.prompt_scope.cancel()
            await self.settle(session)
        for session in self.sessions.values():
            self.tentacle.clients.pop(session.thread.id, None)
        self.sessions.clear()
        self.closed.set()
