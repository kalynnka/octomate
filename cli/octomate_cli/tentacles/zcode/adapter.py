"""Translate ZCode's resident app-server into an ACP v1 agent."""

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import acp
import anyio
from acp import schema
from acp.connection import Connection
from acp.exceptions import RequestError
from acp.utils import notify_model, request_model
from anyio.to_thread import run_sync
from octomate_protocol.acp import (
    COMMAND_METADATA_KEY,
    RUN_METADATA_KEY,
    AcpCommand,
    AcpRunMetadata,
)
from octomate_protocol.zcode import ZcodeCommandProbe, ZcodeCommands
from octomate_protocol.zcode_history import ForkRequest, ForkResult, HistoryRequest
from pydantic import JsonValue, TypeAdapter, ValidationError
from uuid_utils.compat import uuid7

from octomate_cli.tentacles.zcode.auth import CodingPlan
from octomate_cli.tentacles.zcode.content import (
    ToolResult,
    prompt_content,
    tool_content,
)
from octomate_cli.tentacles.zcode.history import HistoryStore
from octomate_cli.tentacles.zcode.wire import (
    AcceptedFork,
    AuthRequest,
    CompletedEvent,
    Event,
    ExecutionState,
    FailedEvent,
    ForkSnapshot,
    PermissionRequest,
    RuntimeCapabilities,
    Snapshot,
    StartedEvent,
    StreamingEvent,
    Subscription,
    Tool,
    ToolEvent,
    UserInputRequest,
    json_adapter,
    object_adapter,
    run_event_adapter,
)

elicitation_response_adapter = TypeAdapter(schema.CreateElicitationResponse)


@dataclass
class Session:
    cwd: str
    snapshot: Snapshot | None = None
    completion: asyncio.Future[JsonValue] | None = None
    configuration: asyncio.Future[ExecutionState] | None = None
    last_sequence: int = -1
    product_turn_id: str | None = None
    text_emitted: bool = False
    tool_inputs: dict[str, JsonValue] = field(default_factory=dict)
    tools: set[str] = field(default_factory=set)
    tool_updates: dict[str, Tool] = field(default_factory=dict)


@dataclass
class ZcodeAdapter:
    backend: Connection | None = None
    client: Connection | None = None
    account: CodingPlan | None = None
    initialized: bool = False
    fork_snapshots: dict[str, asyncio.Future[ForkSnapshot]] = field(
        default_factory=dict
    )
    elicitation: bool = False
    sessions: dict[str, Session] = field(default_factory=dict)

    async def rpc(self, method: str, params: dict[str, JsonValue]) -> JsonValue:
        if self.backend is None:
            raise RuntimeError("ZCode app-server is not connected")
        async with asyncio.timeout(60):
            try:
                return json_adapter.validate_python(
                    await self.backend.send_request(method, params)
                )
            except RequestError as error:
                raise RequestError.internal_error(
                    {"reason": f"ZCode request {method} failed", "code": error.code}
                ) from None

    def session(self, session_id: str) -> Session:
        if session_id not in self.sessions:
            raise RequestError.invalid_params(
                {"reason": "Session is not open on this connection"}
            )
        return self.sessions[session_id]

    async def refresh(self, session_id: str) -> list[schema.SessionConfigOptionSelect]:
        session = self.session(session_id)
        if session.snapshot is None:
            raise RuntimeError("ZCode session has no settings")
        snapshot = Snapshot.model_validate(
            await self.rpc("session/read", {"sessionId": session_id})
        )
        # session/read only describes the current model; create/resume supplies
        # the complete catalog. A partial snapshot does not remove other models.
        models = {
            model.ref.id: model for model in session.snapshot.settings.model.available
        }
        models.update(
            {model.ref.id: model for model in snapshot.settings.model.available}
        )
        snapshot.settings.model.available = list(models.values())
        session.snapshot = snapshot
        await self.read_execution_state(session_id)
        return self.options(snapshot)

    async def read_execution_state(self, session_id: str) -> None:
        """Read independent Plan state from a fresh native snapshot, without a turn."""
        session = self.session(session_id)
        if session.snapshot is None:
            raise RuntimeError("ZCode session has no settings")
        if session.configuration is not None:
            raise RequestError.invalid_request(
                {"reason": "Configuration read in progress"}
            )
        session.configuration = asyncio.get_running_loop().create_future()
        connection_id = str(uuid7())
        topic = f"conversation/{session_id}"
        subscription: Subscription | None = None
        try:
            subscription = Subscription.model_validate(
                await self.rpc(
                    "v4/conversation/subscribe",
                    {
                        "topic": topic,
                        "connectionId": connection_id,
                        "clientMode": "desktop-continuous",
                    },
                )
            )
            async with asyncio.timeout(30):
                state = await session.configuration
            session.snapshot.settings.mode.current = state.mode
            session.snapshot.settings.plan_enabled = state.plan_enabled
        finally:
            session.configuration.cancel()
            session.configuration = None
            if subscription is not None:
                await self.rpc(
                    "v4/conversation/unsubscribe",
                    {
                        "topic": topic,
                        "connectionId": connection_id,
                        "subscriptionId": subscription.ack.subscription_id,
                    },
                )

    def options(self, snapshot: Snapshot) -> list[schema.SessionConfigOptionSelect]:
        settings = snapshot.settings
        available = [
            model for model in settings.model.available if model.disabled_reason is None
        ]
        if not available or settings.model.current is None:
            raise RequestError.invalid_params(
                {
                    "reason": "ZCode advertised no available default model; configure a provider or sign in"
                }
            )
        if settings.model.current.id not in {model.ref.id for model in available}:
            raise RequestError.invalid_params(
                {
                    "reason": "ZCode's default model is unavailable; select an available model in ZCode"
                }
            )
        modes = ["build", "edit", "guarded", "yolo"]
        result = [
            schema.SessionConfigOptionSelect(
                id="mode",
                name="Permissions",
                category="mode",
                type="select",
                current_value=settings.mode.current,
                options=[
                    schema.SessionConfigSelectOption(value=mode, name=mode)
                    for mode in modes
                ],
            )
        ]
        if settings.plan_enabled is not None:
            result.append(
                schema.SessionConfigOptionSelect(
                    id="plan",
                    name="Plan",
                    description="Plan work before executing it. This does not grant tool permissions.",
                    type="select",
                    current_value="on" if settings.plan_enabled else "off",
                    options=[
                        schema.SessionConfigSelectOption(value="off", name="Off"),
                        schema.SessionConfigSelectOption(value="on", name="On"),
                    ],
                )
            )
        result.append(
            schema.SessionConfigOptionSelect(
                id="model",
                name="Model",
                category="model",
                type="select",
                current_value=settings.model.current.id,
                options=[
                    schema.SessionConfigSelectOption(
                        value=m.ref.id, name=m.label, description=m.description
                    )
                    for m in available
                ],
            )
        )
        thoughts = settings.thought_level
        if thoughts.enabled and thoughts.current is not None:
            result.append(
                schema.SessionConfigOptionSelect(
                    id="thought_level",
                    name="Thinking",
                    category="thought_level",
                    type="select",
                    current_value=thoughts.current,
                    options=[
                        schema.SessionConfigSelectOption(
                            value=level.value, name=level.label
                        )
                        for level in thoughts.available
                    ],
                )
            )
        return result

    async def handle(
        self, method: str, params: JsonValue | None, notification: bool
    ) -> JsonValue | None:
        if method == "initialize":
            request = schema.InitializeRequest.model_validate(params)
            if request.protocol_version != acp.PROTOCOL_VERSION:
                raise RequestError.invalid_params({"reason": "ACP v1 is required"})
            try:
                RuntimeCapabilities.model_validate(
                    await self.rpc("runtime/capabilities", {})
                )
            except ValidationError:
                raise RequestError.invalid_params(
                    {
                        "reason": "ZCode requires app-server sessionLifecycleWorkspace support"
                    }
                ) from None
            if self.account is not None:
                try:
                    account_config = await self.account.initialize()
                except ValidationError:
                    raise RequestError.invalid_params(
                        {
                            "reason": "ZCode login or provider configuration has an unsupported format"
                        }
                    ) from None
                await self.rpc("provider/updateAccountConfig", account_config)
            self.elicitation = (
                request.client_capabilities is not None
                and request.client_capabilities.elicitation is not None
                and request.client_capabilities.elicitation.form is not None
            )
            self.initialized = True
            return {
                "protocolVersion": acp.PROTOCOL_VERSION,
                "agentInfo": {"name": "octomate-zcode", "version": "0.1.0"},
                "agentCapabilities": {
                    "mcpCapabilities": {"http": True},
                    "promptCapabilities": {"image": True, "embeddedContext": True},
                    "sessionCapabilities": {"resume": {}, "close": {}},
                },
            }
        if not self.initialized:
            raise RequestError.invalid_request({"reason": "Initialize first"})
        if method == "_zcode/fork":
            try:
                result = await self.fork(ForkRequest.model_validate(params))
            except (ValueError, OSError) as error:
                raise RequestError.invalid_params({"reason": str(error)}) from error
            return result.model_dump(mode="json")
        if method == "_zcode/compactions":
            history = HistoryRequest.model_validate(params)
            result = await run_sync(HistoryStore().compactions, history.session_id)
            return result.model_dump(mode="json")
        if method == "_zcode/commands":
            catalog = await self.commands(ZcodeCommandProbe.model_validate(params))
            return json_adapter.validate_python(
                catalog.model_dump(mode="json", by_alias=True)
            )
        if method in {"session/new", "session/resume"}:
            return await self.open_session(method, params)
        if method == "session/prompt":
            return await self.prompt(schema.PromptRequest.model_validate(params))
        if method == "session/cancel":
            request = schema.CancelNotification.model_validate(params)
            self.session(request.session_id)
            await self.rpc("session/stop", {"sessionId": request.session_id})
            return None
        if method == "session/set_config_option":
            return await self.configure(
                schema.SetSessionConfigOptionSelectRequest.model_validate(params)
            )
        if method == "session/close":
            request = schema.CloseSessionRequest.model_validate(params)
            session = self.session(request.session_id)
            if session.completion is not None:
                raise RequestError.invalid_request(
                    {"reason": "Cancel the active turn before closing"}
                )
            await self.rpc("session/close", {"sessionId": request.session_id})
            del self.sessions[request.session_id]
            return {}
        raise RequestError.method_not_found(method)

    async def fork(self, request: ForkRequest) -> ForkResult:
        """Stage owned history and use upstream's identity remapping at a stable row.

        The runtime must advertise target-cwd support. A fork never reuses the
        source session, rewinds files or carries a source MCP gateway binding.
        """
        capabilities = object_adapter.validate_python(
            await self.rpc("runtime/capabilities", {})
        )
        if capabilities.get("worktreeCwd") is not True:
            raise ValueError(
                "ZCode runtime does not support forks into a destination cwd"
            )
        destination = Path(request.cwd)
        if not destination.is_absolute() or not await anyio.Path(destination).is_dir():
            raise ValueError("ZCode fork requires an existing absolute destination cwd")
        git = await anyio.run_process(
            ["git", "-C", str(destination), "rev-parse", "HEAD"], check=False
        )
        if git.returncode:
            raise ValueError(
                "ZCode target-cwd forks require a readable Git workspace: "
                + git.stderr.decode(errors="replace").strip()
            )
        sha = git.stdout.decode().strip()
        store = HistoryStore()
        staged = request.history is not None
        if request.history is not None:
            if request.history.session_id != request.session_id:
                raise ValueError("Import source does not match the requested session")
            await run_sync(store.stage, request.history)
        topic = f"conversation/{request.session_id}"
        connection_id = str(uuid7())
        subscription: Subscription | None = None
        future: asyncio.Future[ForkSnapshot] = (
            asyncio.get_running_loop().create_future()
        )
        self.fork_snapshots[request.session_id] = future
        try:
            history = await run_sync(store.export, request.session_id)
            subscription = Subscription.model_validate(
                await self.rpc(
                    "v4/conversation/subscribe",
                    {
                        "topic": topic,
                        "connectionId": connection_id,
                        "clientMode": "desktop-continuous",
                        "workspace": {
                            "workspacePath": history.cwd,
                            "workspaceKey": history.cwd,
                        },
                    },
                )
            )
            async with asyncio.timeout(30):
                snapshot = await future
            candidates = [
                row
                for row in snapshot.rows.window
                if row.kind == "assistantText"
                and row.entity_id
                and row.actions
                and row.actions.can_fork
                and (request.entity_id is None or row.entity_id == request.entity_id)
            ]
            if not candidates:
                raise ValueError(
                    "ZCode history has no requested stable forkable assistant boundary"
                )
            row = candidates[-1]
            child = str(uuid7())
            result = AcceptedFork.model_validate(
                await self.rpc(
                    "v4/command",
                    {
                        "commandId": str(uuid7()),
                        "clientId": "octomate",
                        "sessionId": request.session_id,
                        "baseRevision": snapshot.revision,
                        "baseLogEpoch": snapshot.log_epoch,
                        "type": "forkAssistant",
                        "issuedAt": int(time.time() * 1000),
                        "payload": {
                            "target": {"rowId": row.row_id, "entityId": row.entity_id},
                            "targetCwd": {
                                "cwd": str(destination),
                                "childSessionId": child,
                                "worktreeCreation": {
                                    "path": str(destination),
                                    "sha": sha,
                                    "ref": None,
                                    "output": "",
                                },
                            },
                        },
                    },
                )
            )
            if result.result.session_id != child:
                raise ValueError(
                    "ZCode did not return the requested independent session"
                )
            return ForkResult(session_id=child)
        finally:
            self.fork_snapshots.pop(request.session_id, None)
            future.cancel()
            try:
                if subscription is not None:
                    await self.rpc(
                        "v4/conversation/unsubscribe",
                        {
                            "topic": topic,
                            "connectionId": connection_id,
                            "subscriptionId": subscription.ack.subscription_id,
                        },
                    )
            finally:
                if staged:
                    await run_sync(store.remove_staged, request.session_id)

    async def open_session(self, method: str, params: JsonValue | None) -> JsonValue:
        request = (
            schema.NewSessionRequest.model_validate(params)
            if method == "session/new"
            else schema.ResumeSessionRequest.model_validate(params)
        )
        if not Path(request.cwd).is_absolute():
            raise RequestError.invalid_params({"reason": "Workspace must be absolute"})
        if request.additional_directories:
            raise RequestError.invalid_params(
                {"reason": "Additional workspace directories are not supported"}
            )
        if any(
            not isinstance(server, schema.HttpMcpServer)
            for server in request.mcp_servers or []
        ):
            raise RequestError.invalid_params({"reason": "Only HTTP MCP is supported"})
        session_id = (
            str(uuid7())
            if isinstance(request, schema.NewSessionRequest)
            else request.session_id
        )
        if session_id in self.sessions:
            raise RequestError.invalid_params({"reason": "Session is already open"})
        cwd = str(await anyio.Path(request.cwd).resolve())
        self.sessions[session_id] = Session(cwd=cwd)
        payload: dict[str, JsonValue] = {
            "sessionId": session_id,
            "workspace": {"workspacePath": cwd, "workspaceKey": cwd},
            "mcpServers": [
                {
                    "type": "http",
                    "name": server.name,
                    "url": server.url,
                    "headers": [
                        {"name": h.name, "value": h.value} for h in server.headers
                    ],
                }
                for server in request.mcp_servers or []
                if isinstance(server, schema.HttpMcpServer)
            ],
        }
        if isinstance(request, schema.NewSessionRequest):
            payload.update(mode="build", titleGenerationEnabled=False)
        try:
            snapshot = Snapshot.model_validate(
                await self.rpc(
                    "session/create"
                    if isinstance(request, schema.NewSessionRequest)
                    else "session/resume",
                    payload,
                )
            )
            if (
                snapshot.session.session_id != session_id
                or await anyio.Path(snapshot.session.workspace.workspace_path).resolve()
                != await anyio.Path(request.cwd).resolve()
            ):
                raise ValueError("ZCode returned a session for another workspace")
            self.sessions[session_id].snapshot = snapshot
            await self.read_execution_state(session_id)
            await self.rpc(
                "session/subscribe",
                {
                    "sessionId": session_id,
                    "deliveryKind": "desktop-continuous",
                    "includeSnapshot": False,
                },
            )
        except BaseException:
            del self.sessions[session_id]
            raise
        result: dict[str, JsonValue] = {
            "configOptions": [
                json_adapter.validate_python(
                    option.model_dump(mode="json", by_alias=True, exclude_none=True)
                )
                for option in self.options(snapshot)
            ]
        }
        if isinstance(request, schema.NewSessionRequest):
            result["sessionId"] = session_id
        return result

    async def configure(
        self, request: schema.SetSessionConfigOptionSelectRequest
    ) -> JsonValue:
        session = self.session(request.session_id)
        if session.completion is not None:
            raise RequestError.invalid_request(
                {"reason": "Configuration cannot change during a turn"}
            )
        if session.snapshot is None:
            raise RuntimeError("ZCode session has no settings")
        option = next(
            (o for o in self.options(session.snapshot) if o.id == request.config_id),
            None,
        )
        if option is None or not any(
            isinstance(o, schema.SessionConfigSelectOption) and o.value == request.value
            for o in option.options
        ):
            raise RequestError.invalid_params({"reason": "Unknown configuration value"})
        payload: dict[str, JsonValue] = {"sessionId": request.session_id}
        if request.config_id == "model":
            selected = next(
                m
                for m in session.snapshot.settings.model.available
                if m.ref.id == request.value
            )
            selection = selected.ref.model_dump(
                mode="json", by_alias=True, exclude_none=True
            )
            if (
                selected.ref.options is None
                and selected.reasoning is not None
                and selected.reasoning.default_level is not None
            ):
                selection["options"] = {
                    "reasoningLevel": selected.reasoning.default_level
                }
            payload["model"] = selection
            method = "session/setModel"
        elif request.config_id == "mode":
            payload["mode"] = request.value
            method = "session/setMode"
        elif request.config_id == "plan":
            payload["mode"] = (
                "plan"
                if request.value == "on"
                else session.snapshot.settings.mode.current
            )
            method = "session/setMode"
        else:
            payload["thoughtLevel"] = request.value
            method = "session/setThoughtLevel"
        await self.rpc(method, payload)
        return {
            "configOptions": [
                json_adapter.validate_python(
                    option.model_dump(mode="json", by_alias=True, exclude_none=True)
                )
                for option in await self.refresh(request.session_id)
            ]
        }

    async def commands(self, request: ZcodeCommandProbe) -> ZcodeCommands:
        if not Path(request.cwd).is_absolute():
            raise RequestError.invalid_params({"reason": "Workspace must be absolute"})
        cwd = str(await anyio.Path(request.cwd).resolve())
        payload: dict[str, JsonValue] = {
            "workspace": {"workspacePath": cwd, "workspaceKey": cwd}
        }
        if (
            request.session_id is not None
            and self.session(request.session_id).cwd != cwd
        ):
            raise RequestError.invalid_params(
                {"reason": "Command workspace does not match session"}
            )
        presentation = await self.rpc("workspace/readPresentation", payload)
        if request.session_id is not None:
            payload["sessionId"] = request.session_id
        return ZcodeCommands.model_validate(
            {
                "presentation": presentation,
                "skills": await self.rpc("skills/referenceCatalog", payload),
            }
        )

    async def command_payload(
        self,
        request: schema.PromptRequest,
        payload: dict[str, JsonValue],
        intent: AcpCommand,
    ) -> tuple[str, dict[str, JsonValue]]:
        catalog = await self.commands(
            ZcodeCommandProbe(
                cwd=self.session(request.session_id).cwd, sessionId=request.session_id
            )
        )
        skills = {skill.command_id: skill for skill in catalog.skills.skills}
        if intent.command_id in skills:
            skill = skills[intent.command_id]
            label = (
                skill.name.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
            )
            path = skill.path.replace("\\", "\\\\").replace(">", "\\>")
            payload["content"] = f"[${label}](<{path}>)" + (
                f" {intent.arguments}" if intent.arguments else ""
            )
            return "session/send", payload
        commands = {
            command.command_id: command
            for command in catalog.presentation.slash_commands
        }
        command = commands.get(intent.command_id)
        if command is None:
            raise RequestError.invalid_params(
                {"reason": "Command is no longer available in this session"}
            )
        if command.name in {"goal", "workflow"}:
            raise RequestError.invalid_params(
                {"reason": "Command requires an unsupported continuation lifecycle"}
            )
        if command.source != "custom" and not (
            command.source == "builtin" and command.name in {"init", "compact"}
        ):
            raise RequestError.invalid_params({"reason": "Unsupported native command"})
        if command.name == "compact" and command.source == "builtin":
            if payload["attachments"]:
                raise RequestError.invalid_params(
                    {"reason": "Compact does not accept attachments"}
                )
            return "session/compact", {
                "sessionId": request.session_id,
                "instructions": intent.arguments,
                "inputId": str(uuid7()),
            }
        payload["content"] = f"/{command.name}" + (
            f" {intent.arguments}" if intent.arguments else ""
        )
        return "session/send", payload

    async def prompt(self, request: schema.PromptRequest) -> JsonValue:
        session = self.session(request.session_id)
        if session.completion is not None:
            raise RequestError.invalid_request(
                {"reason": "The session already has an active turn"}
            )
        payload = prompt_content(request)
        method = "session/send"
        intents = [
            AcpCommand.model_validate(block.field_meta[COMMAND_METADATA_KEY])
            for block in request.prompt
            if block.field_meta is not None and COMMAND_METADATA_KEY in block.field_meta
        ]
        if len(intents) > 1:
            raise RequestError.invalid_params(
                {"reason": "Only one command can run at a time"}
            )
        if intents:
            method, payload = await self.command_payload(request, payload, intents[0])
        session.completion = asyncio.get_running_loop().create_future()
        session.text_emitted = False
        session.product_turn_id = None
        session.tools.clear()
        session.tool_updates.clear()
        session.tool_inputs.clear()
        try:
            await self.rpc(method, payload)
            return await session.completion
        finally:
            if not session.completion.done():
                session.completion.cancel()
            elif not session.completion.cancelled():
                # Sending and child-exit monitoring can fail concurrently.
                session.completion.exception()
            session.completion = None

    def configuration_frame(self, params: JsonValue | None) -> None:
        envelope = object_adapter.validate_python(params)
        frame = object_adapter.validate_python(envelope["frame"])
        topic = frame.get("topic")
        pending = self.fork_snapshots.get(str(topic).removeprefix("conversation/"))
        payload = object_adapter.validate_python(frame["payload"])
        if (
            pending is not None
            and not pending.done()
            and payload.get("kind") == "snapshot"
        ):
            try:
                pending.set_result(ForkSnapshot.model_validate(payload["snapshot"]))
            except ValidationError as error:
                pending.set_exception(error)
        session = self.sessions.get(str(topic).removeprefix("conversation/"))
        if (
            session is None
            or session.configuration is None
            or session.configuration.done()
        ):
            return None
        payload = object_adapter.validate_python(frame["payload"])
        if payload.get("kind") == "snapshot":
            snapshot = object_adapter.validate_python(payload["snapshot"])
            try:
                state = ExecutionState.model_validate(snapshot["config"])
            except ValidationError as error:
                session.configuration.set_exception(error)
            else:
                session.configuration.set_result(state)

    async def backend_message(
        self, method: str, params: JsonValue | None, notification: bool
    ) -> JsonValue | None:
        if notification:
            if method == "v4/conversation/frame":
                self.configuration_frame(params)
                return None
            if method == "session/event":
                try:
                    await self.event(params)
                except (ValidationError, ValueError):
                    self.disconnected("ZCode emitted an invalid session event")
            return None
        payload = object_adapter.validate_python(params)
        if method == "session/readReplyLanguage":
            return {"language": None}
        if method == "session/requestRuntimePreferences":
            return {
                "nativeSearchEnhancementsEnabled": False,
                "askUserQuestionAutoResolutionEnabled": False,
                "memoryEnabled": False,
                "agentAlwaysBackgroundEnabled": False,
            }
        if method == "interaction/requestOfficialMcpAuthHeaders":
            return {"ok": False, "reason": "official_auth_unavailable"}
        if method == "interaction/requestProviderRuntimeHeaders":
            request = AuthRequest.model_validate(payload)
            session = self.session(request.session_id)
            if (
                self.account is None
                or request.account_access.account_type != self.account.family
                or await anyio.Path(request.workspace.workspace_path).resolve()
                != Path(session.cwd)
            ):
                raise RequestError.invalid_request(
                    {"reason": "ZCode requested an unconfigured account or workspace"}
                )
            try:
                return await self.account.headers(
                    request.provider_id,
                    request.expected_account_scope,
                    request.rejected_project_token_fingerprint,
                )
            except ValidationError:
                raise RequestError.invalid_params(
                    {"reason": "ZCode account returned an invalid credential response"}
                ) from None
        if method == "interaction/requestPermission":
            return await self.permission(PermissionRequest.model_validate(payload))
        if method == "interaction/requestUserInput":
            return await self.question(UserInputRequest.model_validate(payload))
        logging.getLogger(__name__).warning("Unsupported ZCode callback: %s", method)
        raise RequestError.method_not_found(method)

    async def update(
        self,
        session_id: str,
        update: schema.AgentMessageChunk
        | schema.AgentThoughtChunk
        | schema.ToolCallStart
        | schema.ToolCallProgress
        | schema.SessionInfoUpdate,
    ) -> None:
        if self.client is None:
            raise RuntimeError("ACP client is not connected")
        await notify_model(
            self.client,
            "session/update",
            schema.SessionNotification(session_id=session_id, update=update),
        )

    async def event(self, params: JsonValue | None) -> None:
        payload = object_adapter.validate_python(params)
        if payload.get("type") not in {
            "turn.started",
            "model.streaming",
            "tool.updated",
            "turn.completed",
            "turn.failed",
        }:
            return
        event = run_event_adapter.validate_python(payload)
        session = self.sessions.get(event.session_id)
        if (
            session is None
            or session.completion is None
            or session.completion.done()
            or event.seq <= session.last_sequence
        ):
            return
        session.last_sequence = event.seq
        if isinstance(event, StartedEvent):
            # v4 groups rows by the persisted trigger message, not the runtime turn.
            session.product_turn_id = event.payload.message_id or event.turn_id
            await self.run_info(event, session, "started")
        elif isinstance(event, StreamingEvent):
            if event.payload.kind == "tool_call" and event.payload.tool_call_id:
                session.tool_inputs[event.payload.tool_call_id] = event.payload.input
                return
            if (
                event.payload.kind not in {"text_delta", "reasoning_delta"}
                or not event.payload.delta
            ):
                return
            update = (
                acp.update_agent_thought_text(event.payload.delta)
                if event.payload.kind == "reasoning_delta"
                else acp.update_agent_message_text(event.payload.delta)
            )
            update.message_id = event.payload.assistant_message_id
            session.text_emitted |= event.payload.kind == "text_delta"
            await self.update(event.session_id, update)
        elif isinstance(event, ToolEvent):
            key = event.payload.tool_call_id
            if key is None or session.tool_updates.get(key) == event.payload:
                return
            session.tool_updates[key] = event.payload
            if event.payload.kind in {"scheduled", "result", "error"}:
                session.text_emitted = False
            await self.tool(event, session)
        elif isinstance(event, FailedEvent):
            await self.run_info(event, session, "failed")
            session.completion.set_exception(
                RequestError.internal_error(
                    {"reason": "ZCode turn failed", "traceId": event.trace_id}
                )
            )
        else:
            info = await self.run_info(
                event,
                session,
                "completed"
                if event.payload.result_type in {"success", "cancelled"}
                else "failed",
            )
            if not session.text_emitted and event.payload.response:
                await self.update(
                    event.session_id,
                    acp.update_agent_message_text(event.payload.response),
                )
            if event.payload.result_type not in {"success", "cancelled"}:
                session.completion.set_exception(
                    RequestError.internal_error({"reason": event.payload.result_type})
                )
            else:
                result: dict[str, JsonValue] = {
                    "stopReason": "cancelled"
                    if event.payload.result_type == "cancelled"
                    else "end_turn"
                }
                if info.usage is not None:
                    result["usage"] = json_adapter.validate_python(info.usage)
                session.completion.set_result(result)

    async def run_info(
        self,
        event: Event,
        session: Session,
        phase: Literal["started", "completed", "failed"],
    ) -> AcpRunMetadata:
        snapshot = session.snapshot
        settings = snapshot.settings if snapshot is not None else None
        info = AcpRunMetadata(
            phase=phase,
            timestamp=datetime.fromtimestamp(event.timestamp / 1000, UTC)
            if event.timestamp is not None
            else None,
            turn_id=session.product_turn_id or event.turn_id,
            trace_id=event.trace_id,
            model=settings.model.current.id
            if settings is not None and settings.model.current is not None
            else None,
            effort=settings.thought_level.current if settings is not None else None,
            permission_mode=settings.mode.current if settings is not None else None,
        )
        if isinstance(event, CompletedEvent):
            info.result_type = event.payload.result_type
            usage = event.payload.usage
            if usage is not None:
                info.usage = {
                    "inputTokens": usage.input_tokens,
                    "outputTokens": usage.output_tokens,
                    "totalTokens": usage.total_tokens,
                }
                if usage.cache_read_tokens is not None:
                    info.usage["cachedReadTokens"] = usage.cache_read_tokens
                if usage.cache_write_tokens is not None:
                    info.usage["cachedWriteTokens"] = usage.cache_write_tokens
                if usage.reasoning_tokens is not None:
                    info.usage["thoughtTokens"] = usage.reasoning_tokens
                info.requests = usage.model_request_count
        await self.update(
            event.session_id,
            schema.SessionInfoUpdate(
                session_update="session_info_update",
                updated_at=info.timestamp.isoformat()
                if info.timestamp is not None
                else None,
                field_meta={
                    RUN_METADATA_KEY: info.model_dump(mode="json", exclude_none=True)
                },
            ),
        )
        return info

    async def tool(self, event: ToolEvent, session: Session) -> None:
        tool = event.payload
        if tool.tool_call_id is None:
            return
        status: schema.ToolCallStatus = (
            "completed"
            if tool.kind == "result"
            else "failed"
            if tool.kind == "error"
            else "in_progress"
        )
        content: list[
            schema.ContentToolCallContent
            | schema.FileEditToolCallContent
            | schema.TerminalToolCallContent
        ] = []
        result = (
            ToolResult.model_validate(tool.result)
            if isinstance(tool.result, dict)
            else None
        )
        if result is not None and result.success is False:
            status = "failed"
        if result is not None:
            content.extend(tool_content(result))
        if tool.result is not None and not content:
            content.append(
                schema.ContentToolCallContent(
                    type="content",
                    content=acp.text_block(json.dumps(tool.result, ensure_ascii=False)),
                )
            )
        for tail in (tool.stdout_tail, tool.stderr_tail):
            if tail:
                content.append(
                    schema.ContentToolCallContent(
                        type="content", content=acp.text_block(tail)
                    )
                )
        if tool.error is not None:
            content.append(
                schema.ContentToolCallContent(
                    type="content", content=acp.text_block("ZCode tool failed")
                )
            )
        if tool.tool_call_id not in session.tools:
            session.tools.add(tool.tool_call_id)
            await self.update(
                event.session_id,
                schema.ToolCallStart(
                    session_update="tool_call",
                    tool_call_id=tool.tool_call_id,
                    title=tool.tool_name or "ZCode tool",
                    status=status,
                    raw_input=tool.input
                    if tool.input is not None
                    else session.tool_inputs.get(tool.tool_call_id),
                    raw_output=tool.result,
                    content=content,
                ),
            )
        else:
            await self.update(
                event.session_id,
                schema.ToolCallProgress(
                    session_update="tool_call_update",
                    tool_call_id=tool.tool_call_id,
                    status=status,
                    raw_input=tool.input
                    if tool.input is not None
                    else session.tool_inputs.get(tool.tool_call_id),
                    raw_output=tool.result,
                    content=content or None,
                ),
            )

    async def permission(self, request: PermissionRequest) -> JsonValue:
        self.session(request.session_id)
        if self.client is None:
            raise RuntimeError("ACP client is not connected")
        kinds: dict[str, schema.PermissionOptionKind] = {
            "allow_once": "allow_once",
            "allow_always": "allow_always",
            "deny": "reject_once",
        }
        options = [
            schema.PermissionOption(
                option_id=o.option_id, name=o.name, kind=kinds[o.kind]
            )
            for o in request.options
            if o.kind in kinds
        ]
        response = await request_model(
            self.client,
            "session/request_permission",
            schema.RequestPermissionRequest(
                session_id=request.session_id,
                tool_call=schema.ToolCallUpdate(
                    tool_call_id=request.tool_call_id,
                    title=request.tool_name,
                    raw_input=request.input,
                    content=[
                        schema.ContentToolCallContent(
                            type="content", content=acp.text_block(request.reason)
                        )
                    ],
                ),
                options=options,
            ),
            schema.RequestPermissionResponse,
        )
        if isinstance(response.outcome, schema.AllowedOutcome):
            selected = next(
                (
                    o
                    for o in request.options
                    if o.option_id == response.outcome.option_id
                ),
                None,
            )
            if selected is None:
                raise RequestError.invalid_params(
                    {"reason": "Unknown permission option"}
                )
            return selected.response
        return {"decision": "deny", "reason": "Permission request cancelled"}

    async def question(self, request: UserInputRequest) -> JsonValue:
        self.session(request.session_id)
        if not self.elicitation or self.client is None:
            return {
                "action": "cancel",
                "reason": "ACP client does not support form elicitation",
            }
        form = request.form_schema
        if form is None or form.get("toolName") == "AskUserQuestion":
            properties: dict[str, JsonValue] = {}
            for index, question in enumerate(request.questions):
                item: dict[str, JsonValue] = {
                    "type": "string",
                    "title": question.question,
                    "enum": [option.value for option in question.options],
                }
                properties[f"answer_{index}"] = (
                    {"type": "array", "title": question.question, "items": item}
                    if question.multi_select
                    else item
                )
            form = {
                "type": "object",
                "properties": properties,
                "required": list(properties),
            }
        response = await self.client.send_request(
            "elicitation/create",
            {
                "sessionId": request.session_id,
                "mode": "form",
                "message": request.prompt or "ZCode needs your input",
                "requestedSchema": form,
            },
        )
        result = elicitation_response_adapter.validate_python(response)
        return json_adapter.validate_python(
            result.model_dump(
                mode="json",
                by_alias=True,
                exclude_none=True,
                include={"action", "content"},
            )
        )

    def disconnected(
        self, reason: str = "ZCode app-server disconnected during the turn"
    ) -> None:
        for session in self.sessions.values():
            if session.configuration is not None and not session.configuration.done():
                session.configuration.set_exception(ConnectionError(reason))
            if session.completion is not None and not session.completion.done():
                session.completion.set_exception(ConnectionError(reason))
