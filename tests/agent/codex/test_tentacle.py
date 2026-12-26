from __future__ import annotations

import asyncio
import json
import tomllib
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import ClassVar, Literal, cast
from unittest.mock import AsyncMock, Mock

import anyio
import pytest
from openai_codex import (
    AsyncCodex,
    AsyncThread,
    AsyncTurnHandle,
    ImageInput,
    InputItem,
    SkillInput,
    TextInput,
)
from openai_codex import CodexConfig as CodexSdkConfig
from openai_codex._message_router import _TurnSubscription
from openai_codex.api import ApprovalMode, Sandbox
from openai_codex.errors import CodexError, TransportClosedError
from openai_codex.generated.v2_all import (
    ActiveThreadStatus,
    AgentMessageDeltaNotification,
    ApprovalsReviewer,
    AskForApprovalValue,
    ConfigReadResponse,
    ImageUserInput,
    ItemCompletedNotification,
    ItemStartedNotification,
    MessagePhase,
    Personality,
    ReasoningEffort,
    ReasoningSummary,
    ReasoningSummaryValue,
    SkillUserInput,
    TextUserInput,
    ThreadClosedNotification,
    ThreadForkParams,
    ThreadItem,
    ThreadReadResponse,
    ThreadStatus,
    Turn,
    TurnCompletedNotification,
    TurnError,
    TurnItemsView,
    TurnStartedNotification,
    TurnStatus,
)
from openai_codex.models import Notification, NotificationPayload
from pydantic import UUID7, BaseModel, SecretStr, TypeAdapter
from pydantic_ai import AgentRunResultEvent, BinaryContent
from pydantic_ai.messages import PartStartEvent, TextPart
from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider
from pydantic_ai.tools import DeferredToolRequests, DeferredToolResults
from pydantic_graph import GraphRunContext
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import ChannelConfig, OctomateConfig
from octomate.config.agents import CodexConfig
from octomate.database import async_session
from octomate.events import ActionBatchEvent
from octomate.habitat import ManagedHabitat
from octomate.managers.conversation import ConversationManager
from octomate.managers.deferred import DeferredActionManager
from octomate.managers.gateway import OctomateSession
from octomate.managers.invocation import ResolvedPreferences
from octomate.nerve import Nerves
from octomate.reflex.nodes.teleport import Teleport
from octomate.reflex.state import ReflexDeps, ReflexState, ResponseTarget
from octomate.reflex.suspender import ReflexSuspender, TeleportRequest
from octomate.schemas.auth import RuntimeApiKey
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.deferred import (
    ApprovalRequest,
    DeferredApproval,
    DeferredQuestion,
)
from octomate.schemas.thread import ThreadKey
from octomate.schemas.triage import TeleportDecision
from octomate.schemas.user import UserProfile
from octomate.schemas.volumes.storage import HostDirectory
from octomate.signals import DeferredActionBatchResponse
from octomate.telemetry import TraceEnvironment
from octomate.tentacles.deferred import Interjections
from octomate.tentacles.stream import ReactStreamEvent
from octomate.types.json import JsonObject
from tentacles.codex import CodexTentacle
from tentacles.codex import base as codex_base
from tentacles.codex import ink as codex_ink
from tentacles.codex import pool as codex_pool
from tentacles.codex.client import RequestHandler, SharedCodex
from tentacles.codex.schemas import (
    ThreadResumeParams,
    ThreadStartParams,
    TurnStartParams,
)
from tentacles.slack.feelers.questions import SlackAskQuestionFeeler
from tentacles.slack.ink import SlackInk
from tentacles.slack.schema import SlackOutboundMessage
from tests.support.channels import FakeChannelTentacle, RecordingTimeline, carried
from tests.support.invocations import invocation_for
from tests.support.managers import (
    FakeConversation,
    FakeConversationManager,
    FakePresentedBatch,
    RecordingSuspender,
    a_conversation_manager,
    a_project,
    a_registry,
    a_thread,
    host_with_conversations,
)
from tests.support.nerve import kick_and_wait, unwired
from tests.support.scenarios import play
from tests.support.users import a_user, auth_config, runtime_api_keys

KEY = ChannelAddress(
    channel_tentacle_id="im", chat_type="dm", chat_id="alice", user_id="alice"
)

HOOK_SECRET = SecretStr("test-hook-secret")
_THREAD = uuid7()


@dataclass
class ThreadCall:
    kind: Literal["start", "resume"]
    thread_id: str | None
    approval_mode: ApprovalMode | None
    base_instructions: str | None
    config: JsonObject | None
    cwd: str | None
    developer_instructions: str | None
    ephemeral: bool | None
    model: str | None
    model_provider: str | None
    personality: Personality | None
    sandbox: Sandbox | None


def driven_headers(call: ThreadCall | ThreadStartParams) -> dict[str, str]:
    assert call.config is not None
    servers = call.config["mcp_servers"]
    assert isinstance(servers, dict)
    driven = servers["octomate_driven"]
    assert isinstance(driven, dict)
    return TypeAdapter(dict[str, str]).validate_python(driven["http_headers"])


@dataclass
class TurnCall:
    prompt: str | list[InputItem]
    approval_mode: ApprovalMode | None
    cwd: str | None
    effort: ReasoningEffort | None
    model: str | None
    output_schema: JsonObject | None
    personality: Personality | None
    sandbox: Sandbox | None
    summary: ReasoningSummary | None


def notification(method: str, payload: NotificationPayload) -> Notification:
    return Notification(method=method, payload=payload)


def turn_started(turn: FakeTurn) -> Notification:
    return Notification(
        method="turn/started",
        payload=TurnStartedNotification(
            thread_id="thread-new",
            turn=Turn(
                id=turn.id,
                items=[],
                items_view=TurnItemsView.full,
                status=TurnStatus.in_progress,
            ),
        ),
    )


def text_script(text: str, *, thread_id: str = "thread-1") -> list[Notification]:
    return [
        notification(
            "item/agentMessage/delta",
            AgentMessageDeltaNotification(
                delta=text,
                item_id="msg-1",
                thread_id=thread_id,
                turn_id="turn-1",
            ),
        ),
        notification(
            "item/completed",
            ItemCompletedNotification(
                completed_at_ms=1,
                item=ThreadItem.model_validate(
                    {
                        "id": "msg-1",
                        "phase": MessagePhase.final_answer.value,
                        "text": text,
                        "type": "agentMessage",
                    }
                ),
                thread_id=thread_id,
                turn_id="turn-1",
            ),
        ),
        notification(
            "turn/completed",
            TurnCompletedNotification(
                thread_id=thread_id,
                turn=Turn(
                    id="turn-1",
                    items=[],
                    items_view=TurnItemsView.full,
                    status=TurnStatus.completed,
                ),
            ),
        ),
    ]


def failed_script(message: str, *, thread_id: str = "thread-1") -> list[Notification]:
    return [
        notification(
            "turn/completed",
            TurnCompletedNotification(
                thread_id=thread_id,
                turn=Turn(
                    id="turn-1",
                    error=TurnError(message=message),
                    items=[],
                    items_view=TurnItemsView.full,
                    status=TurnStatus.failed,
                ),
            ),
        )
    ]


class FakeTurn:
    def __init__(self) -> None:
        self.id = "turn-1"
        self.interrupted = False
        self.steer = AsyncMock()

    async def interrupt(self) -> None:
        self.interrupted = True

    async def stream(self) -> AsyncIterator[Notification]:
        for event in FakeCodex.script:
            yield event


class FakeThread:
    def __init__(self, id: str) -> None:
        self.id = id
        self.name = FakeCodex.thread_name
        self.model = FakeCodex.model_name

    async def set_name(self, name: str) -> None:
        FakeCodex.thread_name = name

    async def read(self, *, include_turns: bool = False) -> ThreadReadResponse:
        FakeCodex.read_calls.append((self.id, include_turns))
        return ThreadReadResponse.model_validate(
            {
                "thread": {
                    "id": self.id,
                    "sessionId": self.id,
                    "name": FakeCodex.thread_name,
                    "cliVersion": "0.147.0",
                    "createdAt": 0,
                    "updatedAt": 0,
                    "cwd": "/workspace",
                    "ephemeral": False,
                    "modelProvider": FakeCodex.thread_providers.get(self.id, "openai"),
                    "model": FakeCodex.thread_models.get(self.id, FakeCodex.model_name),
                    "preview": "the opening line",
                    "source": "appServer",
                    "status": {
                        "type": "idle"
                        if self.id in FakeCodex.loaded_threads
                        else "notLoaded"
                    },
                    "turns": [],
                }
            }
        )

    async def turn(
        self,
        input: str | list[InputItem],
        *,
        approval_mode: ApprovalMode | None = None,
        cwd: str | None = None,
        effort: ReasoningEffort | None = None,
        model: str | None = None,
        output_schema: JsonObject | None = None,
        personality: Personality | None = None,
        sandbox: Sandbox | None = None,
        summary: ReasoningSummary | None = None,
    ) -> FakeTurn:
        if model is not None:
            FakeCodex.thread_models[self.id] = model
        if FakeCodex.on_turn is not None:
            FakeCodex.on_turn(self.id)
        turn = FakeTurn()
        FakeCodex.turns.append(turn)
        FakeCodex.turn_calls.append(
            TurnCall(
                prompt=input,
                approval_mode=approval_mode,
                cwd=cwd,
                effort=effort,
                model=model,
                output_schema=output_schema,
                personality=personality,
                sandbox=sandbox,
                summary=summary,
            )
        )
        return turn


@pytest.fixture(autouse=True)
def native_thread_handles(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    def handle(client: AsyncCodex, thread_id: str) -> AsyncThread | FakeThread:
        if isinstance(client, FakeCodex):
            return FakeThread(thread_id)
        return AsyncThread(client, thread_id)

    monkeypatch.setattr(codex_ink, "AsyncThread", handle)

    def turn_handle(
        client: AsyncCodex,
        thread_id: str,
        turn_id: str,
        *,
        _subscription: _TurnSubscription | FakeTurn | None = None,
    ) -> AsyncTurnHandle | FakeTurn:
        if isinstance(_subscription, FakeTurn):
            return _subscription
        return AsyncTurnHandle(client, thread_id, turn_id, _subscription=_subscription)

    monkeypatch.setattr(codex_ink, "AsyncTurnHandle", turn_handle)
    naming = AsyncMock(return_value=None)
    monkeypatch.setattr(codex_ink.CodexInk, "generate_thread_title", naming)
    return naming


class FakeCodex:
    supported_efforts: ClassVar[tuple[str, ...]] = ()
    loaded_threads: ClassVar[set[str]] = set()
    thread_models: ClassVar[dict[str, str]] = {}
    thread_providers: ClassVar[dict[str, str]] = {}
    workspace_provider: ClassVar[str | None] = None
    provider_id: str | None = None
    script: ClassVar[list[Notification]] = []
    thread_name: ClassVar[str | None] = None
    model_name: ClassVar[str] = "runtime-model"
    read_calls: ClassVar[list[tuple[str, bool]]] = []
    last_config: ClassVar[CodexSdkConfig | None] = None
    thread_calls: ClassVar[list[ThreadCall]] = []
    turn_calls: ClassVar[list[TurnCall]] = []
    turns: ClassVar[list[FakeTurn]] = []
    approval_handler: ClassVar[RequestHandler | None] = None
    approval_responses: ClassVar[list[JsonObject]] = []
    builds: ClassVar[int] = 0
    closed: ClassVar[int] = 0
    on_turn: ClassVar[Callable[[str], None] | None] = None
    start_gate: ClassVar[tuple[asyncio.Event, asyncio.Event] | None] = None
    local_mcp_servers: ClassVar[JsonObject] = {}

    def __init__(
        self,
        config: CodexSdkConfig,
        handler: RequestHandler,
        *,
        instrument: bool,
        habitat: ManagedHabitat | None = None,
        provider: OpenAICompatibleProvider | None = None,
    ) -> None:
        self.provider = provider
        FakeCodex.last_config = config
        FakeCodex.builds += 1
        FakeCodex.approval_handler = handler
        self.habitat = habitat
        self.transport = SimpleNamespace(
            closing=False,
            config=replace(
                config,
                env={
                    "CODEX_HOME": str(Path.cwd() / "operator-codex"),
                    **(config.env or {}),
                },
            ),
            thread_opened=lambda thread_id: None,
        )
        self.immediate_unload: set[str] = set()
        self.notifications: asyncio.Queue[Notification | CodexError] = asyncio.Queue()
        self._client = SimpleNamespace(
            _sync=None,
            thread_start=self.thread_start,
            thread_resume=self.thread_resume,
            thread_fork=self.thread_fork,
            _start_turn=self.start_turn,
            request=AsyncMock(side_effect=self.request),
            next_notification=self.next_notification,
        )

    async def request[ResponseT: BaseModel](
        self, method: str, params: JsonObject | None, *, response_model: type[ResponseT]
    ) -> ResponseT:
        if method == "model/list":
            payload: JsonObject = {
                "data": [
                    {
                        "id": "test-model",
                        "model": "test-model",
                        "displayName": "Test model",
                        "description": "Test catalog",
                        "isDefault": True,
                        "hidden": False,
                        "defaultReasoningEffort": "medium",
                        "supportedReasoningEfforts": [
                            {"reasoningEffort": level, "description": level}
                            for level in self.supported_efforts
                        ],
                    }
                ]
            }
        elif method == "thread/unsubscribe":
            assert params is not None
            thread_id = params["threadId"]
            assert isinstance(thread_id, str)
            if thread_id in self.immediate_unload:
                FakeCodex.loaded_threads.discard(thread_id)
                self.notifications.put_nowait(
                    notification(
                        "thread/closed", ThreadClosedNotification(thread_id=thread_id)
                    )
                )
            payload = {"status": "unsubscribed"}
        elif method == "thread/settings/update":
            payload = {}
        else:
            payload = {
                "config": {
                    "model_provider": self.workspace_provider
                    if params and "cwd" in params
                    else None,
                    "mcp_servers": self.local_mcp_servers,
                    "permissions": {"octomate-workspace": codex_ink.WORKSPACE_PROFILE},
                },
                "origins": {},
            }
        return response_model.model_validate(payload)

    async def next_notification(self) -> Notification:
        item = await self.notifications.get()
        if isinstance(item, CodexError):
            raise item
        return item

    async def __aenter__(self) -> FakeCodex:
        return self

    async def close(self) -> None:
        self.transport.closing = True
        FakeCodex.closed += 1
        self.notifications.put_nowait(TransportClosedError("closed"))

    async def _ensure_initialized(self) -> None:
        return

    async def thread_start(self, params: ThreadStartParams) -> SimpleNamespace:
        if FakeCodex.start_gate is not None and FakeCodex.thread_calls:
            entered, release = FakeCodex.start_gate
            entered.set()
            await release.wait()
        self.record_thread(params)
        count = sum(call.kind == "start" for call in FakeCodex.thread_calls)
        thread_id = "thread-new" if count == 1 else f"thread-new-{count}"
        if (params.config or {}).get("thread_unload_delay_secs") == 0:
            self.immediate_unload.add(thread_id)
        FakeCodex.loaded_threads.add(thread_id)
        FakeCodex.thread_models[thread_id] = params.model or self.model_name
        self.transport.thread_opened(thread_id)
        return SimpleNamespace(
            thread=FakeThread(thread_id), model=params.model or self.model_name
        )

    async def thread_resume(
        self, thread_id: str, params: ThreadResumeParams
    ) -> SimpleNamespace:
        self.record_thread(params)
        if (params.config or {}).get("thread_unload_delay_secs") == 0:
            self.immediate_unload.add(thread_id)
        FakeCodex.loaded_threads.add(thread_id)
        FakeCodex.thread_models[thread_id] = params.model or self.model_name
        self.transport.thread_opened(thread_id)
        return SimpleNamespace(
            thread=FakeThread(thread_id), model=params.model or self.model_name
        )

    async def thread_fork(
        self, thread_id: str, params: ThreadForkParams
    ) -> SimpleNamespace:
        self.transport.thread_opened("thread-fork")
        return SimpleNamespace(thread=FakeThread("thread-fork"))

    async def start_turn(
        self,
        thread_id: str,
        inputs: list[JsonObject],
        *,
        params: TurnStartParams,
        for_handle: bool,
    ) -> tuple[SimpleNamespace, FakeTurn]:
        items: list[InputItem] = []
        for item in params.input:
            if isinstance(item.root, TextUserInput):
                items.append(TextInput(item.root.text))
            elif isinstance(item.root, ImageUserInput):
                items.append(ImageInput(item.root.url))
            elif isinstance(item.root, SkillUserInput):
                items.append(SkillInput(item.root.name, item.root.path))
            else:
                raise AssertionError(f"Unexpected test input: {item}")
        approval = (
            ApprovalMode.deny_all
            if params.approval_policy is not None
            and params.approval_policy.root is AskForApprovalValue.never
            else ApprovalMode.auto_review
            if params.approvals_reviewer is ApprovalsReviewer.auto_review
            else None
        )
        assert params.permissions is not None
        turn = await FakeThread(thread_id).turn(
            items[0].text
            if len(items) == 1 and isinstance(items[0], TextInput)
            else items,
            approval_mode=approval,
            cwd=params.cwd,
            effort=params.effort,
            model=params.model,
            output_schema=params.output_schema,
            personality=params.personality,
            sandbox={
                ":read-only": Sandbox.read_only,
                "octomate-workspace": Sandbox.workspace_write,
                ":danger-full-access": Sandbox.full_access,
            }[params.permissions],
            summary=params.summary,
        )
        return SimpleNamespace(turn=SimpleNamespace(id=turn.id)), turn

    def record_thread(self, params: ThreadStartParams | ThreadResumeParams) -> None:
        assert params.approval_policy is not None
        assert params.sandbox is None
        approval = {
            ApprovalsReviewer.user: None,
            ApprovalsReviewer.auto_review: ApprovalMode.auto_review,
            None: ApprovalMode.deny_all,
        }[params.approvals_reviewer]
        sandbox = {
            ":read-only": Sandbox.read_only,
            "octomate-workspace": Sandbox.workspace_write,
            ":danger-full-access": Sandbox.full_access,
        }[params.permissions]
        FakeCodex.thread_calls.append(
            ThreadCall(
                kind="start" if isinstance(params, ThreadStartParams) else "resume",
                thread_id=params.thread_id
                if isinstance(params, ThreadResumeParams)
                else None,
                approval_mode=approval,
                base_instructions=params.base_instructions,
                config=params.config,
                cwd=params.cwd,
                developer_instructions=params.developer_instructions,
                ephemeral=params.ephemeral
                if isinstance(params, ThreadStartParams)
                else None,
                model=params.model,
                model_provider=params.model_provider,
                personality=params.personality,
                sandbox=sandbox,
            )
        )


@pytest.fixture(autouse=True)
def fake_thread_handle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        codex_base,
        "AsyncThread",
        lambda client, thread_id: (
            FakeThread(thread_id)
            if isinstance(client, FakeCodex)
            else AsyncThread(client, thread_id)
        ),
    )


class ApprovalFakeTurn(FakeTurn):
    async def stream(self) -> AsyncIterator[Notification]:
        handler = FakeCodex.approval_handler
        assert handler is not None
        response = await handler(
            "item/commandExecution/requestApproval",
            {
                "threadId": "thread-new",
                "itemId": "cmd-1",
                "command": "pytest",
                "cwd": "/repo",
            },
        )
        FakeCodex.approval_responses.append(response)
        for event in FakeCodex.script:
            yield event


@dataclass
class RecordingDeferredActions:
    batch: FakePresentedBatch

    async def get_batch(self, batch_id: UUID7) -> FakePresentedBatch:
        assert self.batch.id == batch_id
        return self.batch

    resolved: list[DeferredActionBatchResponse] = field(default_factory=list)
    marked: list[tuple[UUID7, str]] = field(default_factory=list)

    async def resolve_batch(self, awake: DeferredActionBatchResponse) -> None:
        self.resolved.append(awake)

    async def mark_batch(
        self, batch_id: UUID7, status: str, *, completed: bool = False
    ) -> None:
        self.marked.append((batch_id, status))


class StructuredCodexResult(BaseModel):
    answer: str


def reset_fake_codex(script: list[Notification]) -> None:
    FakeCodex.loaded_threads = set()
    FakeCodex.script = script
    FakeCodex.thread_name = None
    FakeCodex.model_name = "runtime-model"
    FakeCodex.thread_models = {}
    FakeCodex.thread_providers = {}
    FakeCodex.read_calls = []
    FakeCodex.last_config = None
    FakeCodex.thread_calls = []
    FakeCodex.turn_calls = []
    FakeCodex.turns = []
    FakeCodex.approval_handler = None
    FakeCodex.approval_responses = []
    FakeCodex.builds = 0
    FakeCodex.closed = 0
    FakeCodex.on_turn = None
    FakeCodex.start_gate = None
    FakeCodex.local_mcp_servers = {}


@pytest.mark.parametrize("resumed", [False, True])
async def test_driven_names_are_persisted_and_revised_without_reading_turns(
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
    resumed: bool,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    sdk_thread_id = "prior-thread" if resumed else "thread-new"
    reset_fake_codex(text_script("done", thread_id=sdk_thread_id))
    octomate = Octomate()
    address = replace(KEY, chat_type="thread", channel_thread_id="task")
    owner = await a_user("alice")
    thread_id = (await octomate.threads.enter(address, owner_id=owner.id)).id
    conversation = await octomate.conversations.ensure(
        thread_id, agent_tentacle_id="codex"
    )
    if resumed:
        async with async_session() as session:
            stored = await session.get(Conversation, conversation.id)
            assert stored is not None
            stored.external_id = sdk_thread_id
            await session.commit()
    tentacle = CodexTentacle(
        octomate,
        config=CodexConfig(permission_mode="auto_review"),
        commands=octomate.commands,
        projects=octomate.projects,
        threads=octomate.threads,
        files=octomate.files,
        conversations=octomate.conversations,
        deferred_actions=octomate.deferred_actions,
        workspaces=octomate.workspaces,
        users=octomate.users,
        bearers=octomate.bearers,
        auth=octomate.auth,
        gateway_manager=octomate.gateway,
    )
    expected = None
    names = [None, "", "  ", " First name ", "修复会话名称", "修复会话名称", None, " "]
    async with tentacle:
        for name in names:
            FakeCodex.thread_name = name
            async with invocation_for(
                tentacle, conversation_address=address, thread_id=thread_id
            ) as invocation:
                result = await tentacle.run(
                    "work", conversation_address=address, invocation=invocation
                )
            assert result.output == "done"
            if name and name.strip():
                expected = name.strip()
            stored_conversation = await octomate.conversations.get(
                conversation.id, with_runs=False
            )
            thread = await octomate.threads.get(thread_id, with_messages=False)
            assert thread is not None
            assert stored_conversation.name == expected
            assert thread.title == expected
    assert FakeCodex.read_calls == [(sdk_thread_id, False)] * (
        2 * len(names) - (not resumed)
    )
    assert len(FakeCodex.thread_calls) == 1
    assert FakeCodex.thread_calls[0].kind == ("resume" if resumed else "start")


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("generate", "Fix imports"),
        ("existing", "Prior name"),
        ("rename", "Manual name"),
        ("generation_failed", None),
        ("write_failed", None),
    ],
)
async def test_driven_title_for_unnamed_root(
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
    native_thread_handles: AsyncMock,
    scenario: str,
    expected: str | None,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done", thread_id="thread-new"))
    if scenario == "existing":
        FakeCodex.thread_name = "Prior name"

    async def suggest(thread: FakeThread, prompt: str) -> str:
        assert (thread.id, thread.model, prompt) == (
            "thread-new",
            "runtime-model",
            "work",
        )
        if scenario == "generation_failed":
            raise CodexError("generation failed")
        if scenario == "rename":
            FakeCodex.thread_name = "Manual name"
        return "Fix imports"

    native_thread_handles.side_effect = suggest
    if scenario == "write_failed":
        monkeypatch.setattr(
            FakeThread, "set_name", AsyncMock(side_effect=CodexError("write failed"))
        )
    agent = _tentacle(a_conversation_manager())
    address = replace(KEY, chat_type="thread", channel_thread_id="task")
    owner = await a_user("alice")
    thread_id = (await agent.threads.enter(address, owner_id=owner.id)).id
    conversation = await agent.conversations.ensure(
        thread_id, agent_tentacle_id=agent.id
    )
    prompts = ["work", "continue"] if expected else ["work"]
    async with agent:
        for prompt in prompts:
            async with invocation_for(
                agent, conversation_address=address, thread_id=thread_id
            ) as invocation:
                result = await agent.run(
                    prompt, conversation_address=address, invocation=invocation
                )
            assert result.output == "done"
    conversation = await agent.conversations.get(conversation.id)
    thread = await agent.threads.get(thread_id, with_messages=False)
    assert thread is not None
    assert thread.title == conversation.name == FakeCodex.thread_name == expected
    assert len(conversation.runs) == len(FakeCodex.turn_calls) == len(prompts)
    assert native_thread_handles.await_count == (0 if scenario == "existing" else 1)


@pytest.mark.parametrize("name", [None, "Child work"])
async def test_driven_child_name_does_not_rename_parent_thread(
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
    native_thread_handles: AsyncMock,
    name: str | None,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done", thread_id="thread-new"))
    FakeCodex.thread_name = name
    octomate = Octomate()
    address = replace(KEY, chat_type="thread", channel_thread_id="task")
    owner = await a_user("alice")
    thread_id = (await octomate.threads.enter(address, owner_id=owner.id)).id
    thread = await octomate.threads.get(thread_id, with_messages=False)
    assert thread is not None
    await octomate.threads.rename(thread, "Parent work")
    parent = await octomate.conversations.ensure(thread_id, agent_tentacle_id="codex")
    await octomate.conversations.set_name(parent, "Parent work")
    child = await octomate.conversations.ensure(
        thread_id,
        agent_tentacle_id="codex",
        subagent_id="child",
        parent_conversation_id=parent.id,
    )
    tentacle = CodexTentacle(
        octomate,
        config=CodexConfig(permission_mode="auto_review"),
        commands=octomate.commands,
        projects=octomate.projects,
        threads=octomate.threads,
        files=octomate.files,
        conversations=octomate.conversations,
        deferred_actions=octomate.deferred_actions,
        workspaces=octomate.workspaces,
        users=octomate.users,
        bearers=octomate.bearers,
        auth=octomate.auth,
        gateway_manager=octomate.gateway,
    )
    async with (
        tentacle,
        invocation_for(
            tentacle,
            conversation_address=address,
            thread_id=thread_id,
            conversation_id=child.id,
        ) as invocation,
    ):
        await tentacle.run(
            "work",
            conversation_address=address,
            invocation=invocation,
        )
    native_thread_handles.assert_not_awaited()
    assert (await octomate.conversations.get(child.id, with_runs=False)).name == name
    assert (
        await octomate.conversations.get(parent.id, with_runs=False)
    ).name == "Parent work"
    thread = await octomate.threads.get(thread_id, with_messages=False)
    assert thread is not None
    assert thread.title == "Parent work"


@pytest.mark.parametrize("error", [CodexError("lookup failed"), OSError("unavailable")])
async def test_driven_name_lookup_failure_keeps_the_run_result(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: CodexError | OSError,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done", thread_id="thread-new"))
    read = AsyncMock(side_effect=error)
    monkeypatch.setattr(FakeThread, "read", read)
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations)
    async with (
        tentacle,
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
    ):
        result = await tentacle.run(
            "work", conversation_address=KEY, invocation=invocation
        )
    assert result.output == "done"
    assert len(conversations.runs) == 1
    read.assert_awaited_once_with(include_turns=False)
    assert "Codex session name sync failed for thread-new" in caplog.text


def _tentacle(
    conversations: ConversationManager,
    *,
    config: CodexConfig | None = None,
) -> CodexTentacle:
    host = host_with_conversations(conversations=conversations)
    return CodexTentacle(
        host,
        config=config or CodexConfig(permission_mode="auto_review"),
        commands=host.commands,
        projects=host.projects,
        threads=host.threads,
        files=host.files,
        conversations=host.conversations,
        deferred_actions=host.deferred_actions,
        workspaces=host.workspaces,
        users=host.users,
        bearers=host.bearers,
        auth=host.auth,
        gateway_manager=host.gateway,
    )


def codex_bridge_context(
    conversation: FakeConversation, suspender: RecordingSuspender
) -> codex_base.CodexBridgeContext:
    return codex_base.CodexBridgeContext(
        conversation=cast(codex_base.Conversation, conversation),
        session_allowed=set(conversation.allowed_tools),
        suspender=suspender,
        interjections=Interjections[Notification](),
    )


async def wait_for_pending(
    tentacle: CodexTentacle, suspender: RecordingSuspender
) -> UUID7:
    await asyncio.wait_for(suspender.put_up.wait(), timeout=5)
    return next(iter(tentacle.pendings))


@pytest.mark.parametrize("instrument", [False, True])
async def test_run_stream_events_starts_thread_proxies_events_and_persists(
    monkeypatch: pytest.MonkeyPatch,
    instrument: bool,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    trace_environment = TraceEnvironment(
        "https://logfire.example/v1/traces", SecretStr("test-token")
    )
    trace_config = Mock(return_value=trace_environment)
    monkeypatch.setattr(codex_ink, "octomate_trace_environment", trace_config)
    reset_fake_codex(text_script("done"))
    conversations = FakeConversationManager()
    tentacle = _tentacle(
        conversations,
        config=CodexConfig(instrument=instrument, permission_mode="auto_review"),
    )
    # A driven turn and runtime shutdown must use the injected managers.
    for name in (
        "commands",
        "conversations",
        "threads",
        "workspaces",
        "auth",
        "gateway",
    ):
        monkeypatch.delattr(tentacle.octomate, name)

    events = []
    async with (
        tentacle,
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
        tentacle.run_stream_events(
            "fix it",
            conversation_address=KEY,
            invocation=invocation,
            run_name="react",
            model="gpt-5.3-codex",
        ) as stream,
    ):
        async for event in stream:
            events.append(event)

    assert any(isinstance(event, PartStartEvent) for event in events)
    assert isinstance(events[-1], AgentRunResultEvent)
    assert events[-1].result.output == "done"
    timeline = RecordingTimeline()
    async with timeline.open(KEY):
        await timeline.drive(carried(play(events)))
    assert [text for method, text in timeline.calls if method == "answer_delta"] == [
        "done"
    ]
    assert trace_config.call_count == int(instrument)
    runtime = FakeCodex.last_config
    assert runtime is not None
    assert runtime.env is not None
    if instrument:
        assert trace_environment.as_env().items() <= runtime.env.items()
        assert (
            'otel.trace_exporter.otlp-http.endpoint="https://logfire.example/v1/traces"'
            in runtime.config_overrides
        )
    else:
        assert "OTEL_TRACES_EXPORTER" not in runtime.env

    [thread_call] = FakeCodex.thread_calls
    assert thread_call.kind == "start"
    assert thread_call.model == "gpt-5.3-codex"
    [recorded] = conversations.store[(_THREAD, "codex", "")].runs
    assert recorded.model_name == "gpt-5.3-codex"
    assert recorded.permission_mode == "auto_review"
    assert thread_call.approval_mode == ApprovalMode.auto_review
    # The configured preset, in a chat thread as in any other: the run has a
    # workspace of its own for it to be scoped to.
    assert thread_call.sandbox == Sandbox.workspace_write

    [recorded] = conversations.runs
    fake, _label, messages = recorded
    assert fake.external_id == "thread-new"
    assert fake.agent_tentacle_id == "codex"
    assert fake.runs[-1].native_session_id == "thread-new"
    assert fake.runs[-1].native_turn_id == "turn-1"
    assert messages


async def test_instructions_join_the_developer_instructions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Run-level instructions (an accomplice's framing included) ride the
    # thread's developer instructions, joined after the config default.
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done"))
    conversations = FakeConversationManager()
    tentacle = _tentacle(
        conversations,
        config=CodexConfig(
            permission_mode="auto_review",
            developer_instructions="House style.",
        ),
    )

    async with (
        tentacle,
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
    ):
        await tentacle.run(
            "work the brief",
            conversation_address=KEY,
            invocation=invocation,
            model="gpt-5.3-codex",
            instructions="You are an accomplice.",
        )

    [thread_call] = FakeCodex.thread_calls
    assert thread_call.developer_instructions == (
        "House style.\n\nYou are an accomplice."
    )


async def test_run_resumes_prior_thread_and_applies_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    monkeypatch.setattr(FakeCodex, "supported_efforts", ("medium", "xhigh"))
    reset_fake_codex(text_script("done", thread_id="prev-thread"))
    conversations = FakeConversationManager()
    conversations.store[(_THREAD, "codex", "")] = FakeConversation(
        agent_tentacle_id="codex", thread_id=_THREAD, external_id="prev-thread"
    )
    runtime = CodexSdkConfig(
        client_name="octomate-test", env={"EXISTING_RUNTIME_VALUE": "kept"}
    )
    tentacle = _tentacle(
        conversations,
        config=CodexConfig(
            runtime=runtime,
            permission_mode="auto_review",
            base_instructions="base",
            developer_instructions="dev",
            ephemeral=True,
            personality="pragmatic",
            effort=ReasoningEffort.xhigh,
            summary="detailed",
        ),
    )

    async with (
        tentacle,
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
    ):
        result = await tentacle.run(
            "again",
            conversation_address=KEY,
            invocation=invocation,
            model="test-model",
        )

    assert result.output == "done"
    assert FakeCodex.last_config is not None
    assert FakeCodex.last_config.client_name == runtime.client_name
    assert FakeCodex.last_config.env == {
        "EXISTING_RUNTIME_VALUE": "kept",
    }
    [thread_call] = FakeCodex.thread_calls
    assert thread_call.kind == "resume"
    assert thread_call.thread_id == "prev-thread"
    # The configured `cwd` is not where a projectless thread lands any more.
    assert thread_call.cwd == str(
        (await tentacle.octomate.workspaces.resolve(_THREAD, None, None)).path
    )
    assert thread_call.approval_mode == ApprovalMode.auto_review
    assert thread_call.base_instructions == "base"
    assert thread_call.developer_instructions == "dev"
    assert thread_call.ephemeral is None
    assert thread_call.model == "test-model"
    assert thread_call.model_provider == "openai"
    assert thread_call.personality == Personality.pragmatic
    assert thread_call.sandbox == Sandbox.workspace_write

    [turn_call] = FakeCodex.turn_calls
    assert turn_call.cwd == str(
        (await tentacle.octomate.workspaces.resolve(_THREAD, None, None)).path
    )
    assert turn_call.effort == ReasoningEffort.xhigh
    assert turn_call.summary == ReasoningSummary(ReasoningSummaryValue.detailed)


@pytest.mark.parametrize("here", [False, True])
async def test_teleport_forks_codex_and_resumes_the_new_id(
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
    here: bool,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("before", thread_id="thread-new"))
    fork = AsyncMock(return_value=SimpleNamespace(thread=FakeThread("thread-fork")))
    monkeypatch.setattr(FakeCodex, "thread_fork", fork, raising=False)
    octomate = Octomate()
    owner = await a_user("alice")
    thread = await octomate.threads.ensure(KEY, owner_id=owner.id)
    tentacle = CodexTentacle(
        octomate,
        config=CodexConfig(permission_mode="auto_review"),
        commands=octomate.commands,
        projects=octomate.projects,
        threads=octomate.threads,
        files=octomate.files,
        conversations=octomate.conversations,
        deferred_actions=octomate.deferred_actions,
        workspaces=octomate.workspaces,
        users=octomate.users,
        bearers=octomate.bearers,
        auth=octomate.auth,
        gateway_manager=octomate.gateway,
    )
    channel = FakeChannelTentacle(config=ChannelConfig(type="fake", agents=["codex"]))
    origin = ResponseTarget(channel_id="im", address=KEY)
    state = ReflexState(
        user_profile=UserProfile(
            channel_tentacle_id=KEY.channel_tentacle_id,
            channel_user_id=KEY.user_id,
            user_id=owner.id,
        ),
        source_target=origin,
        target=origin,
        thread=thread,
    )
    state.owner_id = owner.id
    deps = ReflexDeps(
        tentacles={"im": channel, "codex": tentacle},
        conversation_manager=octomate.conversations,
        thread_manager=octomate.threads,
        action_manager=octomate.deferred_actions,
        users=octomate.users,
        invocations=octomate.invocations,
        gateway=octomate.gateway,
        impulses=unwired(),
        workspaces=octomate.workspaces,
    )
    async with tentacle:
        async with invocation_for(
            tentacle,
            conversation_address=KEY,
            thread_id=thread.id,
            owner_id=owner.id,
        ) as invocation:
            await tentacle.run(
                "before", conversation_address=KEY, invocation=invocation
            )
        source = await octomate.conversations.ensure(
            thread.id, agent_tentacle_id="codex"
        )
        state.preferences = ResolvedPreferences(
            agent=None, agents=dict(octomate.users.defaults["agents"])
        )
        node = Teleport(
            request=TeleportRequest(
                hint="continue",
                tool_call_id="move",
                destination=KEY,
                new_thread=not here,
                resume=True,
            ),
            origin=origin,
            agent_id="codex",
        )
        async with octomate.nerves.events.publish(KEY) as impulses:
            await node.run(
                GraphRunContext(state=state, deps=replace(deps, impulses=impulses))
            )
        assert state.thread is not None
        destination = await octomate.conversations.ensure(
            state.thread.id, agent_tentacle_id="codex"
        )
        assert destination.external_id == "thread-fork"
        assert source.external_id == "thread-new"
        if not here:
            assert destination.id != source.id
            assert (
                await octomate.conversations.get(source.id)
            ).external_id == "thread-new"
            assert len(await a_conversation_manager().history(destination.id)) == len(
                await a_conversation_manager().history(source.id)
            )
        fork.assert_awaited_once_with(
            "thread-new",
            codex_ink.ThreadForkParams(
                thread_id="thread-new",
                cwd=str(
                    (
                        await octomate.workspaces.resolve(
                            state.thread.id, None, owner.id
                        )
                    ).path
                ),
                config={"mcp_servers": {}},
                ephemeral=False,
            ),
        )
        FakeCodex.script = text_script("after", thread_id="thread-fork")
        async with invocation_for(
            tentacle,
            conversation_address=KEY,
            thread_id=state.thread.id,
            owner_id=owner.id,
        ) as invocation:
            await tentacle.run("after", conversation_address=KEY, invocation=invocation)
        assert FakeCodex.thread_calls[-1].kind == "resume"
        assert FakeCodex.thread_calls[-1].thread_id == "thread-fork"
        if not here:
            FakeCodex.script = text_script("local continuation", thread_id="thread-new")
            async with invocation_for(
                tentacle,
                conversation_address=KEY,
                thread_id=thread.id,
                owner_id=owner.id,
            ) as invocation:
                await tentacle.run(
                    "local continuation",
                    conversation_address=KEY,
                    invocation=invocation,
                )
            original = await octomate.conversations.get(source.id)
            forked = await octomate.conversations.get(destination.id)
            assert original.external_id == "thread-new"
            assert forked.external_id == "thread-fork"
            assert "local continuation" not in str(
                list(await a_conversation_manager().history(forked.id))
            )
            assert "after" not in str(
                list(await a_conversation_manager().history(original.id))
            )

    # A fresh app-server must also select the persisted fork, without forking again.
    FakeCodex.script = text_script("restarted", thread_id="thread-fork")
    async with (
        tentacle,
        invocation_for(
            tentacle,
            conversation_address=KEY,
            thread_id=state.thread.id,
            owner_id=owner.id,
        ) as invocation,
    ):
        await tentacle.run("again", conversation_address=KEY, invocation=invocation)
    assert FakeCodex.thread_calls[-1].thread_id == "thread-fork"
    assert fork.await_count == 1


@pytest.mark.parametrize("last_turn_id", [None, "completed-turn"])
async def test_codex_fork_passes_the_turn_cutoff(
    monkeypatch: pytest.MonkeyPatch, last_turn_id: str | None
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex([])
    fork = AsyncMock(return_value=SimpleNamespace(thread=FakeThread("thread-fork")))
    monkeypatch.setattr(FakeCodex, "thread_fork", fork)
    source = Conversation(
        thread_id=uuid7(), agent_tentacle_id="codex", external_id="source"
    )

    async with _tentacle(FakeConversationManager()) as tentacle:
        result = await tentacle.ink.fork_session(
            source.external_id,
            cwd=Path("/destination"),
            last_turn_id=last_turn_id,
        )

    assert result == "thread-fork"
    fork.assert_awaited_once_with(
        "source",
        codex_ink.ThreadForkParams(
            thread_id="source",
            cwd="/destination",
            config={"mcp_servers": {}},
            ephemeral=False,
            last_turn_id=last_turn_id,
        ),
    )
    assert source.external_id == "source"
    assert FakeCodex.closed == 1


async def test_codex_fork_failure_leaves_the_source_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex([])
    fork = AsyncMock(side_effect=RuntimeError("fork failed"))
    monkeypatch.setattr(FakeCodex, "thread_fork", fork, raising=False)
    tentacle = _tentacle(FakeConversationManager())
    source = Conversation(
        thread_id=uuid7(), agent_tentacle_id="codex", external_id="source"
    )

    async with tentacle:
        with pytest.raises(RuntimeError, match="fork failed"):
            await tentacle.ink.fork_session(
                source.external_id, cwd=Path("/destination")
            )

    assert source.external_id == "source"
    assert FakeCodex.closed == 1


@pytest.mark.parametrize("external_id", [None, ""])
async def test_codex_cannot_fork_without_a_session_id(
    monkeypatch: pytest.MonkeyPatch, external_id: str | None
) -> None:
    client = Mock()
    monkeypatch.setattr(codex_pool, "SharedCodex", client)
    source = Conversation(
        thread_id=_THREAD, agent_tentacle_id="codex", external_id=external_id
    )
    with pytest.raises(ValueError, match="without a session id"):
        await _tentacle(FakeConversationManager()).ink.fork_session(
            source.external_id, cwd=Path("/new")
        )
    client.return_value._client.thread_fork.assert_not_called()


async def test_run_with_output_type_passes_schema_and_validates_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script('{"answer":"ok"}'))
    tentacle = _tentacle(FakeConversationManager())

    async with (
        tentacle,
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
    ):
        result = await tentacle.run(
            "structure this",
            conversation_address=KEY,
            invocation=invocation,
            output_type=StructuredCodexResult,
        )

    assert result.output == StructuredCodexResult(answer="ok")
    [turn_call] = FakeCodex.turn_calls
    assert turn_call.output_schema == TypeAdapter(StructuredCodexResult).json_schema()


async def test_failed_run_persists_before_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(failed_script("boom"))
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations)
    replies: list[str] = []

    async def consume() -> None:
        async with (
            tentacle,
            invocation_for(
                tentacle, conversation_address=KEY, thread_id=_THREAD
            ) as invocation,
            tentacle.run_stream_events(
                "break",
                conversation_address=KEY,
                invocation=invocation,
            ) as stream,
        ):
            async for event in stream:
                if isinstance(event, PartStartEvent) and isinstance(
                    event.part, TextPart
                ):
                    replies.append(event.part.content)

    with pytest.raises(RuntimeError, match="boom"):
        await consume()

    [recorded] = conversations.runs
    fake, _label, messages = recorded
    assert fake.external_id == "thread-new"
    assert messages
    assert replies == ["boom"]


async def test_user_approval_mode_bridges_sdk_requests_to_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_fake_codex(text_script("done"))

    async def start_fake_thread(
        self: codex_ink.CodexInk,
        *,
        client: SharedCodex | None = None,
        approval_mode: ApprovalMode | None,
        base_instructions: str | None,
        config: JsonObject,
        cwd: str | None,
        developer_instructions: str | None,
        ephemeral: bool | None,
        model: str | None,
        model_provider: str | None,
        personality: Personality | None,
        sandbox: Sandbox,
        environment: codex_ink.TurnEnvironmentParams | None = None,
    ) -> tuple[FakeThread, FakeThread]:
        # `user_review` is the one posture with no public SDK knob, so it is the
        # reviewer path the bridge exists for.
        assert approval_mode is None
        assert sandbox is Sandbox.workspace_write
        assert config == {"mcp_servers": {}}
        assert client is self.pool.core_client
        assert isinstance(self.pool.core_client, FakeCodex)
        self.pool.core_client._client._start_turn = AsyncMock(
            return_value=(
                SimpleNamespace(turn=SimpleNamespace(id="turn-1")),
                None,
            )
        )
        thread = FakeThread("thread-new")
        return thread, thread

    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    monkeypatch.setattr(codex_ink.CodexInk, "start_thread", start_fake_thread)
    monkeypatch.setattr(
        codex_ink, "AsyncTurnHandle", Mock(return_value=ApprovalFakeTurn())
    )
    approval = DeferredApproval(
        tool_name="codex_command_execution",
        tool_call_id="cmd-1",
        args=ApprovalRequest(tool_name="codex_command_execution"),
    )
    suspender = RecordingSuspender(
        agent_tentacle_id="codex", batch=FakePresentedBatch(approvals=[approval])
    )
    deferred_actions = RecordingDeferredActions(batch=suspender.batch)
    octomate = host_with_conversations(conversations=FakeConversationManager())
    octomate.deferred_actions = cast(DeferredActionManager, deferred_actions)
    tentacle = CodexTentacle(
        octomate,
        config=CodexConfig(permission_mode="user_review"),
        commands=octomate.commands,
        projects=octomate.projects,
        threads=octomate.threads,
        files=octomate.files,
        conversations=octomate.conversations,
        deferred_actions=octomate.deferred_actions,
        workspaces=octomate.workspaces,
        users=octomate.users,
        bearers=octomate.bearers,
        auth=octomate.auth,
        gateway_manager=octomate.gateway,
    )
    octomate.connect(tentacle)

    async def drain() -> list[ReactStreamEvent[str]]:
        async with (
            invocation_for(
                tentacle, conversation_address=KEY, thread_id=_THREAD
            ) as invocation,
            tentacle.run_stream_events(
                "run tests",
                conversation_address=KEY,
                invocation=invocation,
                deferred_suspender=suspender,
            ) as stream,
        ):
            return [event async for event in stream]

    async with tentacle:
        task = asyncio.ensure_future(drain())
        batch_id = await wait_for_pending(tentacle, suspender)
        await kick_and_wait(
            octomate,
            DeferredActionBatchResponse(
                batch_id=batch_id, approvals={approval.id: True}
            ),
        )
        events = await task

    assert len(suspender.paused) == 1
    # The batch rides the turn's own stream, for whoever draws the run to present.
    assert [
        event.batch_id for event in events if isinstance(event, ActionBatchEvent)
    ] == [str(suspender.batch.id)]
    assert deferred_actions.resolved
    assert FakeCodex.approval_responses == [{"decision": "accept"}]


async def test_question_requests_bridge_to_cards() -> None:
    question = DeferredQuestion(
        tool_name="codex_user_input",
        tool_call_id="ask-1",
        args={"question": "Which branch?"},
    )
    suspender = RecordingSuspender(
        agent_tentacle_id="codex", batch=FakePresentedBatch(questions=[question])
    )
    deferred_actions = RecordingDeferredActions(batch=suspender.batch)
    conversation = FakeConversation(thread_id=_THREAD)
    octomate = Octomate()
    octomate.deferred_actions = cast(DeferredActionManager, deferred_actions)
    tentacle = CodexTentacle(
        octomate,
        config=CodexConfig(permission_mode="user_review"),
        commands=octomate.commands,
        projects=octomate.projects,
        threads=octomate.threads,
        files=octomate.files,
        conversations=octomate.conversations,
        deferred_actions=octomate.deferred_actions,
        workspaces=octomate.workspaces,
        users=octomate.users,
        bearers=octomate.bearers,
        auth=octomate.auth,
        gateway_manager=octomate.gateway,
    )
    octomate.connect(tentacle)
    tentacle.bridge_contexts["thread-1"] = codex_bridge_context(conversation, suspender)

    task = asyncio.create_task(
        tentacle.handle_sdk_request(
            "mcp/elicitation/create",
            {
                "threadId": "thread-1",
                "requestId": "ask-1",
                "message": "Which branch?",
                "requestedSchema": {"properties": {"branch": {"type": "string"}}},
            },
        )
    )
    batch_id = await wait_for_pending(tentacle, suspender)
    await kick_and_wait(
        octomate,
        DeferredActionBatchResponse(
            batch_id=batch_id,
            answers={question.id: "main"},
        ),
    )
    response = await task

    assert len(suspender.paused) == 1
    assert deferred_actions.resolved
    assert response == {
        "action": "accept",
        "content": {"branch": "main"},
        "answer": "main",
    }


@pytest.mark.parametrize("approved", [True, False])
async def test_an_mcp_tool_prompt_bridges_to_an_approval_card(approved: bool) -> None:
    """Codex asks to run an MCP tool as an elicitation; it is approved or declined
    on a card worded as Codex words it, not answered as a free-text question."""
    prompt = 'Allow the octomate_driven MCP server to run tool "gateway_teleport"?'
    approval = DeferredApproval(
        tool_name="codex_mcp_octomate_driven",
        tool_call_id="mcp-1",
        args=ApprovalRequest(tool_name="codex_mcp_octomate_driven"),
    )
    suspender = RecordingSuspender(
        agent_tentacle_id="codex", batch=FakePresentedBatch(approvals=[approval])
    )
    deferred_actions = RecordingDeferredActions(batch=suspender.batch)
    octomate = Octomate()
    octomate.deferred_actions = cast(DeferredActionManager, deferred_actions)
    tentacle = CodexTentacle(
        octomate,
        config=CodexConfig(permission_mode="user_review"),
        commands=octomate.commands,
        projects=octomate.projects,
        threads=octomate.threads,
        files=octomate.files,
        conversations=octomate.conversations,
        deferred_actions=octomate.deferred_actions,
        workspaces=octomate.workspaces,
        users=octomate.users,
        bearers=octomate.bearers,
        auth=octomate.auth,
        gateway_manager=octomate.gateway,
    )
    octomate.connect(tentacle)
    tentacle.bridge_contexts["thread-1"] = codex_bridge_context(
        FakeConversation(thread_id=_THREAD), suspender
    )

    task = asyncio.create_task(
        tentacle.handle_sdk_request(
            "mcpServer/elicitation/request",
            {
                "threadId": "thread-1",
                "requestId": "mcp-1",
                "serverName": "octomate_driven",
                "mode": "form",
                "_meta": {
                    "codex_approval_kind": "mcp_tool_call",
                    "tool_params": {"hint": "Continue here", "new_thread": True},
                },
                "message": prompt,
                "requestedSchema": {"type": "object", "properties": {}},
            },
        )
    )
    batch_id = await wait_for_pending(tentacle, suspender)
    await kick_and_wait(
        octomate,
        DeferredActionBatchResponse(
            batch_id=batch_id, approvals={approval.id: approved}
        ),
    )
    response = await task

    [presented] = suspender.paused
    assert isinstance(presented, DeferredToolRequests)
    assert presented.calls == []
    [call] = presented.approvals
    assert call.tool_name == "codex_mcp_octomate_driven"
    # The card shows what the call would run with.
    assert call.args == {"hint": "Continue here", "new_thread": True}
    assert presented.metadata == {"mcp-1": {"description": prompt}}
    assert response == (
        {"action": "accept", "content": {}} if approved else {"action": "decline"}
    )


async def test_codex_approval_deny_and_timeout_paths() -> None:
    approval = DeferredApproval(
        tool_name="codex_command_execution",
        tool_call_id="cmd-1",
        args=ApprovalRequest(tool_name="codex_command_execution"),
    )
    suspender = RecordingSuspender(
        agent_tentacle_id="codex", batch=FakePresentedBatch(approvals=[approval])
    )
    deferred_actions = RecordingDeferredActions(batch=suspender.batch)
    conversation = FakeConversation(thread_id=_THREAD)
    octomate = host_with_conversations(conversations=FakeConversationManager())
    octomate.deferred_actions = cast(DeferredActionManager, deferred_actions)
    tentacle = CodexTentacle(
        octomate,
        config=CodexConfig(permission_mode="user_review"),
        commands=octomate.commands,
        projects=octomate.projects,
        threads=octomate.threads,
        files=octomate.files,
        conversations=octomate.conversations,
        deferred_actions=octomate.deferred_actions,
        workspaces=octomate.workspaces,
        users=octomate.users,
        bearers=octomate.bearers,
        auth=octomate.auth,
        gateway_manager=octomate.gateway,
    )
    octomate.connect(tentacle)
    tentacle.bridge_contexts["thread-1"] = codex_bridge_context(conversation, suspender)

    task = asyncio.create_task(
        tentacle.handle_sdk_request(
            "item/commandExecution/requestApproval",
            {"threadId": "thread-1", "itemId": "cmd-1", "command": "pytest"},
        )
    )
    batch_id = await wait_for_pending(tentacle, suspender)
    await kick_and_wait(
        octomate,
        DeferredActionBatchResponse(
            batch_id=batch_id,
            approvals={approval.id: False},
        ),
    )
    response = await task

    assert response["decision"] == "deny"
    assert "declined" in str(response["message"])

    tentacle.config.approval_timeout = 0.01
    timeout_task = asyncio.create_task(
        tentacle.handle_sdk_request(
            "item/commandExecution/requestApproval",
            {"threadId": "thread-1", "itemId": "cmd-1", "command": "pytest"},
        )
    )
    timeout_response = await timeout_task

    assert timeout_response["decision"] == "deny"
    assert "expired" in str(timeout_response["message"])
    assert deferred_actions.marked


async def test_codex_allow_session_auto_approves_the_next_request() -> None:
    approval = DeferredApproval(
        tool_name="codex_command_execution",
        tool_call_id="cmd-1",
        args=ApprovalRequest(tool_name="codex_command_execution"),
    )
    suspender = RecordingSuspender(
        agent_tentacle_id="codex", batch=FakePresentedBatch(approvals=[approval])
    )
    deferred_actions = RecordingDeferredActions(batch=suspender.batch)
    conversation = FakeConversation(thread_id=_THREAD)
    conversations = FakeConversationManager()
    octomate = host_with_conversations(conversations=conversations)
    octomate.deferred_actions = cast(DeferredActionManager, deferred_actions)
    tentacle = CodexTentacle(
        octomate,
        config=CodexConfig(permission_mode="user_review"),
        commands=octomate.commands,
        projects=octomate.projects,
        threads=octomate.threads,
        files=octomate.files,
        conversations=octomate.conversations,
        deferred_actions=octomate.deferred_actions,
        workspaces=octomate.workspaces,
        users=octomate.users,
        bearers=octomate.bearers,
        auth=octomate.auth,
        gateway_manager=octomate.gateway,
    )
    octomate.connect(tentacle)
    tentacle.bridge_contexts["thread-1"] = codex_bridge_context(conversation, suspender)

    task = asyncio.create_task(
        tentacle.handle_sdk_request(
            "item/commandExecution/requestApproval",
            {"threadId": "thread-1", "itemId": "cmd-1", "command": "pytest"},
        )
    )
    batch_id = await wait_for_pending(tentacle, suspender)
    await kick_and_wait(
        octomate,
        DeferredActionBatchResponse(
            batch_id=batch_id,
            approvals={approval.id: True},
            allow_session=True,
        ),
    )
    response = await task
    second_response = await tentacle.handle_sdk_request(
        "item/commandExecution/requestApproval",
        {"threadId": "thread-1", "itemId": "cmd-2", "command": "pytest"},
    )

    # The grant is the only thing the bridge short-circuits on now: a posture that
    # forgoes review says so to the SDK, which then sends no request at all.
    assert response == {"decision": "accept"}
    assert second_response == {"decision": "accept"}
    assert conversation.allowed_tools == ["codex_command_execution"]
    assert len(suspender.paused) == 1


@pytest.mark.parametrize(
    "detach", ["cancel_run", "cancel_stream", "close_stream", "consumer_error", "scope"]
)
@pytest.mark.parametrize("fails", [False, True])
async def test_detached_run_drains_before_releasing_resources(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    detach: str,
    fails: bool,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex([])
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations)
    started = asyncio.Event()
    observed = asyncio.Event()
    detach_stream = asyncio.Event()
    finish = asyncio.Event()
    stopped = asyncio.Event()
    scopes: list[anyio.CancelScope] = []
    workspace_exits: list[bool] = []
    workspace_exit = HostDirectory.discard
    tentacle.octomate.connect(tentacle)

    async def gated_stream(turn: FakeTurn) -> AsyncIterator[Notification]:
        script = text_script("finished", thread_id="thread-new")
        yield turn_started(turn)
        yield script[0]
        started.set()
        await finish.wait()
        # More than the observer buffer: detached collection must keep draining.
        for _ in range(150):
            yield script[0]
        yield script[1]
        yield (
            failed_script("runtime failed", thread_id="thread-new")[0]
            if fails
            else script[2]
        )
        stopped.set()

    async def close_workspace(
        workspace: HostDirectory,
        *,
        ephemeral: bool,
    ) -> None:
        assert stopped.is_set()
        workspace_exits.append(True)
        await workspace_exit(workspace, ephemeral=ephemeral)

    async def consume() -> None:
        with anyio.CancelScope() as scope:
            scopes.append(scope)
            if detach == "cancel_run":
                async with invocation_for(
                    tentacle, conversation_address=KEY, thread_id=_THREAD
                ) as invocation:
                    await tentacle.run(
                        "work", conversation_address=KEY, invocation=invocation
                    )
                return
            async with (
                invocation_for(
                    tentacle, conversation_address=KEY, thread_id=_THREAD
                ) as invocation,
                tentacle.run_stream_events(
                    "work", conversation_address=KEY, invocation=invocation
                ) as stream,
            ):
                async for _ in stream:
                    observed.set()
                    if detach in {"close_stream", "consumer_error"}:
                        await detach_stream.wait()
                        if detach == "consumer_error":
                            raise ValueError("observer failed")
                        break

    monkeypatch.setattr(FakeTurn, "stream", gated_stream)
    monkeypatch.setattr(HostDirectory, "discard", close_workspace)
    async with tentacle:
        task = asyncio.create_task(consume())
        try:
            async with asyncio.timeout(2):
                await started.wait()
                if detach != "cancel_run":
                    await observed.wait()
            if detach in {"cancel_run", "cancel_stream"}:
                task.cancel()
            elif detach == "scope":
                scopes[0].cancel()
            else:
                detach_stream.set()
            await asyncio.sleep(0)
            if detach in {"cancel_run", "cancel_stream"}:
                task.cancel()
            await asyncio.sleep(0)

            assert not task.done()
            assert tentacle.driven_sessions == {"thread-new": 1}
            assert len(tentacle.live_turns) == 1
            assert len(tentacle.bridge_contexts) == 1
            assert len(tentacle.run_tasks) == 1
            assert tentacle.ink.pool.core_client is not None
            cwd = FakeCodex.turn_calls[0].cwd
            assert cwd is not None
            assert await anyio.Path(cwd).is_dir()
            assert FakeCodex.closed == 0
            assert not FakeCodex.turns[0].interrupted
            assert workspace_exits == []
            assert conversations.runs == []
        finally:
            finish.set()
            async with asyncio.timeout(2):
                if detach in {"cancel_run", "cancel_stream"}:
                    with pytest.raises(asyncio.CancelledError):
                        await task
                elif detach == "consumer_error":
                    with pytest.raises(ValueError, match="observer failed"):
                        await task
                else:
                    await task

        assert stopped.is_set()
        assert workspace_exits == [True]
        assert tentacle.driven_sessions == {}
        assert tentacle.live_turns == {}
        assert tentacle.bridge_contexts == {}
        assert tentacle.run_tasks == set()
        assert len(conversations.runs) == 1
        assert any(
            isinstance(part, TextPart) and part.content == "finished"
            for message in conversations.runs[0][2]
            for part in message.parts
        )
        assert not FakeCodex.turns[0].interrupted
        if fails:
            assert "Agent codex run failed after observer detached" in caplog.text
            assert "runtime failed" in caplog.text
            record = next(
                record
                for record in caplog.records
                if "run failed after observer detached" in record.getMessage()
            )
            assert tentacle.octomate.log_tag(record.name) == (
                tentacle.id,
                CodexTentacle.brand_color,
            )


@pytest.mark.parametrize("cancel_shutdown", [False, True])
async def test_shutdown_drains_live_turns_without_interrupting(
    monkeypatch: pytest.MonkeyPatch,
    cancel_shutdown: bool,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done"))
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations)
    started = asyncio.Event()
    finish = asyncio.Event()

    async def gated_stream(turn: FakeTurn) -> AsyncIterator[Notification]:
        started.set()
        await finish.wait()
        for event in FakeCodex.script:
            yield event

    monkeypatch.setattr(FakeTurn, "stream", gated_stream)
    await tentacle.__aenter__()

    async def run_run() -> None:
        async with invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation:
            await tentacle.run("work", conversation_address=KEY, invocation=invocation)

    run = asyncio.create_task(run_run())
    async with asyncio.timeout(2):
        await started.wait()
    shutdown = asyncio.create_task(tentacle.__aexit__())
    try:
        await asyncio.sleep(0)
        if cancel_shutdown:
            shutdown.cancel()
            await asyncio.sleep(0)
            shutdown.cancel()
            await asyncio.sleep(0)
        assert not shutdown.done()
        assert tentacle.driven_sessions == {"thread-new": 1}
        assert FakeCodex.closed == 0
        assert not FakeCodex.turns[0].interrupted
    finally:
        finish.set()
        async with asyncio.timeout(2):
            await run
            if cancel_shutdown:
                with pytest.raises(asyncio.CancelledError):
                    await shutdown
            else:
                await shutdown

    assert len(conversations.runs) == 1
    assert FakeCodex.closed == 1
    assert (
        tentacle.ink.pool.notification_readers.get(tentacle.ink.pool.core_client)
        is None
    )
    assert not tentacle.live_turns
    assert not tentacle.driven_sessions


async def test_same_conversation_waits_with_both_workspaces_claimed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done"))
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations)
    started = asyncio.Event()
    finish = asyncio.Event()
    second_waiting = asyncio.Event()
    opened: list[HostDirectory] = []
    workspace_enter = HostDirectory.claim

    async def gated_stream(turn: FakeTurn) -> AsyncIterator[Notification]:
        if len(FakeCodex.turns) == 1:
            started.set()
            await finish.wait()
        for event in FakeCodex.script:
            yield event

    async def open_workspace(workspace: HostDirectory, *, ephemeral: bool) -> None:
        opened.append(workspace)
        await workspace_enter(workspace, ephemeral=ephemeral)

    # Signal the actual lock wait, rather than relying on task scheduling speed.
    lock = asyncio.Lock()
    acquire = lock.acquire

    async def acquire_lock() -> bool:
        if lock.locked():
            second_waiting.set()
        return await acquire()

    monkeypatch.setattr(FakeTurn, "stream", gated_stream)
    monkeypatch.setattr(HostDirectory, "claim", open_workspace)
    monkeypatch.setattr(lock, "acquire", acquire_lock)
    conversation = await conversations.ensure(_THREAD, agent_tentacle_id="codex")
    tentacle.conversation_locks.by_session[str(conversation.id)] = lock
    async with tentacle:

        async def run_first() -> None:
            async with invocation_for(
                tentacle, conversation_address=KEY, thread_id=_THREAD
            ) as invocation:
                await tentacle.run(
                    "first", conversation_address=KEY, invocation=invocation
                )

        first = asyncio.create_task(run_first())
        async with asyncio.timeout(2):
            await started.wait()

        async def run_second() -> None:
            async with invocation_for(
                tentacle, conversation_address=KEY, thread_id=_THREAD
            ) as invocation:
                await tentacle.run(
                    "second", conversation_address=KEY, invocation=invocation
                )

        second = asyncio.create_task(run_second())
        try:
            async with asyncio.timeout(2):
                await second_waiting.wait()
            assert len(FakeCodex.turns) == 1
            assert len(opened) == 2
            assert not FakeCodex.turns[0].interrupted
            assert tentacle.driven_sessions == {"thread-new": 1}
        finally:
            finish.set()
            async with asyncio.timeout(2):
                await first
                await second

        assert len(opened) == 2
        assert len(conversations.runs) == 2
        assert len(FakeCodex.turns) == 2
        assert all(not turn.interrupted for turn in FakeCodex.turns)


@pytest.mark.parametrize("ephemeral", [False, True])
async def test_cli_home_releases_only_persistent_threads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ephemeral: bool
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    reset_fake_codex(text_script("done", thread_id="thread-new"))
    tentacle = _tentacle(
        FakeConversationManager(),
        config=CodexConfig(
            permission_mode="auto_review",
            ephemeral=ephemeral,
            runtime=CodexSdkConfig(env={"CODEX_HOME": str(tmp_path)}),
        ),
    )
    async with (
        tentacle,
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
    ):
        client = tentacle.ink.pool.core_client
        assert isinstance(client, FakeCodex)
        for prompt in ("one", "two"):
            await tentacle.run(prompt, conversation_address=KEY, invocation=invocation)
            assert ("thread-new" in FakeCodex.loaded_threads) is ephemeral
            assert ("thread-new" in tentacle.ink.thread_bindings) is ephemeral
        assert [call.kind for call in FakeCodex.thread_calls] == (
            ["start"] if ephemeral else ["start", "resume"]
        )
        assert all(
            call.sandbox == Sandbox.workspace_write for call in FakeCodex.turn_calls
        )
        if not ephemeral:
            update, release = client._client.request.await_args_list[-2:]
            assert update.args == (
                "thread/settings/update",
                {
                    "threadId": "thread-new",
                    "permissions": ":read-only",
                    "approvalPolicy": "on-request",
                    "approvalsReviewer": "user",
                },
            )
            assert release.args == ("thread/unsubscribe", {"threadId": "thread-new"})
            assert tentacle.ink.running


async def test_one_client_serves_multiple_conversations_and_closes_on_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done", thread_id="thread-new"))
    other_thread = uuid7()
    tentacle = _tentacle(FakeConversationManager())

    async with tentacle:
        async with invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation:
            await tentacle.run("one", conversation_address=KEY, invocation=invocation)
        async with invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation:
            await tentacle.run("two", conversation_address=KEY, invocation=invocation)
        # The same conversation keeps its native thread handle.
        assert FakeCodex.builds == 1
        assert len(FakeCodex.thread_calls) == 1
        assert len(FakeCodex.turn_calls) == 2

        async with invocation_for(
            tentacle, conversation_address=KEY, thread_id=other_thread
        ) as invocation:
            await tentacle.run(
                "elsewhere", conversation_address=KEY, invocation=invocation
            )
        assert FakeCodex.builds == 1

    assert FakeCodex.closed == 1
    assert (
        tentacle.ink.pool.notification_readers.get(tentacle.ink.pool.core_client)
        is None
    )


@pytest.mark.parametrize("external_id", [None, "thread-prior"])
@pytest.mark.parametrize("fails", [False, True])
async def test_session_is_driven_before_turn_dispatch_and_released_afterward(
    monkeypatch: pytest.MonkeyPatch, external_id: str | None, fails: bool
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    session_id = external_id or "thread-new"
    reset_fake_codex(
        failed_script("boom", thread_id=session_id)
        if fails
        else text_script("done", thread_id=session_id)
    )
    conversations = FakeConversationManager()
    conversations.store[(_THREAD, "codex", "")] = FakeConversation(
        agent_tentacle_id="codex", thread_id=_THREAD, external_id=external_id
    )
    tentacle = _tentacle(conversations)
    dispatched: list[str] = []
    lifecycle: list[str] = []
    workspace_enter = HostDirectory.claim
    workspace_exit = HostDirectory.discard

    async def open_workspace(workspace: HostDirectory, *, ephemeral: bool) -> None:
        assert tentacle.driven_sessions == {}
        lifecycle.append("workspace-enter")
        await workspace_enter(workspace, ephemeral=ephemeral)
        assert tentacle.driven_sessions == {}

    async def close_workspace(
        workspace: HostDirectory,
        *,
        ephemeral: bool,
    ) -> None:
        assert tentacle.driven_sessions == {}
        assert tentacle.live_turns == {}
        assert tentacle.bridge_contexts == {}
        lifecycle.append("workspace-exit")
        await workspace_exit(workspace, ephemeral=ephemeral)

    def check_driving(thread_id: str) -> None:
        assert thread_id == session_id
        assert tentacle.driven_sessions == {session_id: 1}
        assert tentacle.native_sessions == {}
        dispatched.append(thread_id)
        lifecycle.append("turn")

    monkeypatch.setattr(FakeCodex, "on_turn", check_driving)
    monkeypatch.setattr(HostDirectory, "claim", open_workspace)
    monkeypatch.setattr(HostDirectory, "discard", close_workspace)
    assert tentacle.driven_sessions == {}
    async with tentacle:
        for _ in range(2):
            if fails:
                with pytest.raises(RuntimeError, match="boom"):
                    async with invocation_for(
                        tentacle, conversation_address=KEY, thread_id=_THREAD
                    ) as invocation:
                        await tentacle.run(
                            "work", conversation_address=KEY, invocation=invocation
                        )
            else:
                async with invocation_for(
                    tentacle, conversation_address=KEY, thread_id=_THREAD
                ) as invocation:
                    await tentacle.run(
                        "work", conversation_address=KEY, invocation=invocation
                    )
            assert tentacle.driven_sessions == {}
        assert FakeCodex.builds == 1
        [thread_call] = FakeCodex.thread_calls
        assert thread_call.kind == ("resume" if external_id else "start")
    assert dispatched == [session_id, session_id]
    assert lifecycle == ["workspace-enter", "turn", "workspace-exit"] * 2
    assert tentacle.driven_sessions == {}


async def test_a_new_thread_does_not_block_an_existing_conversations_first_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    starting = asyncio.Event()
    finish_starting = asyncio.Event()

    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done", thread_id="thread-new"))
    FakeCodex.start_gate = (starting, finish_starting)
    tentacle = _tentacle(FakeConversationManager())

    async with tentacle:
        async with invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation:
            await tentacle.run(
                "warm up", conversation_address=KEY, invocation=invocation
            )

        async def run_cold() -> None:
            async with invocation_for(
                tentacle, conversation_address=KEY, thread_id=uuid7()
            ) as invocation:
                await tentacle.run(
                    "cold", conversation_address=KEY, invocation=invocation
                )

        cold = asyncio.create_task(run_cold())
        try:
            async with asyncio.timeout(1):
                await starting.wait()
            first_token = False
            async with (
                asyncio.timeout(1),
                invocation_for(
                    tentacle, conversation_address=KEY, thread_id=_THREAD
                ) as invocation,
                tentacle.run_stream_events(
                    "warm", conversation_address=KEY, invocation=invocation
                ) as stream,
            ):
                async for event in stream:
                    if isinstance(event, PartStartEvent):
                        first_token = True
                        assert not finish_starting.is_set()
            assert first_token
        finally:
            finish_starting.set()
            await cold

    assert FakeCodex.builds == 1
    assert FakeCodex.closed == 1


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_failed_shared_client_startup_closes_the_process(
    monkeypatch: pytest.MonkeyPatch, error: type[BaseException]
) -> None:
    class FailedStartingCodex(FakeCodex):
        async def __aenter__(self) -> FakeCodex:
            raise error("startup stopped")

    monkeypatch.setattr(codex_pool, "SharedCodex", FailedStartingCodex)
    reset_fake_codex(text_script("done"))
    tentacle = _tentacle(FakeConversationManager())

    with pytest.raises(
        error, match="startup stopped" if error is RuntimeError else None
    ):
        async with tentacle:
            pytest.fail("A failed shared process must not enter")
    assert (
        tentacle.ink.pool.notification_readers.get(tentacle.ink.pool.core_client)
        is None
    )

    assert FakeCodex.closed == 1


@pytest.mark.parametrize(
    ("mode", "approval", "sandbox"),
    [
        ("auto_review", ApprovalMode.auto_review, Sandbox.workspace_write),
        ("full_access", ApprovalMode.deny_all, Sandbox.full_access),
    ],
)
@pytest.mark.parametrize("external_id", [None, "previous-thread"])
async def test_the_conversations_preset_overrides_the_configured_one(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    approval: ApprovalMode,
    sandbox: Sandbox,
    external_id: str | None,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done"))
    conversations = FakeConversationManager()
    conversations.store[(_THREAD, "codex", "")] = FakeConversation(
        agent_tentacle_id="codex",
        thread_id=_THREAD,
        permission_mode=mode,
        external_id=external_id,
    )
    tentacle = _tentacle(
        conversations, config=CodexConfig(permission_mode="user_review")
    )

    async with (
        tentacle,
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
    ):
        await tentacle.run("fix it", conversation_address=KEY, invocation=invocation)

    [thread_call] = FakeCodex.thread_calls
    assert thread_call.approval_mode is approval
    assert thread_call.sandbox is sandbox
    assert thread_call.kind == ("resume" if external_id else "start")
    assert thread_call.model is None
    assert thread_call.model_provider is None
    [turn_call] = FakeCodex.turn_calls
    assert turn_call.approval_mode is approval
    assert turn_call.sandbox is sandbox
    assert turn_call.model is None
    [recorded] = conversations.store[(_THREAD, "codex", "")].runs
    assert recorded.model_name == "runtime-model"
    assert recorded.permission_mode == mode


async def test_a_warm_thread_retains_the_reported_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done", thread_id="thread-new"))
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations)

    async with tentacle:
        for model in (None, "requested-model", None):
            FakeCodex.script = text_script("done", thread_id="thread-new")
            async with invocation_for(
                tentacle, conversation_address=KEY, thread_id=_THREAD
            ) as invocation:
                await tentacle.run(
                    "go", conversation_address=KEY, invocation=invocation, model=model
                )

    assert len(FakeCodex.thread_calls) == 1
    runs = conversations.store[(_THREAD, "codex", "")].runs
    assert [run.model_name for run in runs] == [
        "runtime-model",
        "requested-model",
        "requested-model",
    ]


async def test_mount_change_reconfigures_a_warm_threads_dependency_access(
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done", thread_id="thread-new"))
    owner = await a_user()
    tentacle = _tentacle(FakeConversationManager())
    async with tentacle:
        for mount in ("first", "first", "updated"):
            FakeCodex.script = text_script("done", thread_id="thread-new")
            async with invocation_for(
                tentacle, conversation_address=KEY, thread_id=_THREAD, owner_id=owner.id
            ) as invocation:
                assert invocation.workspace.environments is not None
                directory = (
                    PurePosixPath(invocation.workspace.environments.path) / mount
                )
                await anyio.Path(directory).mkdir(exist_ok=True)
                invocation.habitat.mounts["environments"] = directory
                await tentacle.run(
                    "go", conversation_address=KEY, invocation=invocation
                )
    assert [call.kind for call in FakeCodex.thread_calls] == ["start", "resume"]
    call = FakeCodex.thread_calls[-1]
    assert call.developer_instructions is not None
    assert str(invocation.habitat.mounts["environments"]) in call.developer_instructions
    assert call.config is not None
    assert call.config["shell_environment_policy"] == {
        "set": {
            key: value
            for key, value in invocation.habitat.environment.items()
            if key != "HOME"
        }
    }
    permissions = call.config["permissions"]
    assert isinstance(permissions, dict)
    profile = permissions["octomate-workspace"]
    assert isinstance(profile, dict)
    filesystem = profile["filesystem"]
    assert isinstance(filesystem, dict)
    assert invocation.workspace.environments is not None
    assert (
        filesystem[str(invocation.habitat.path(invocation.workspace.environments))]
        == "write"
    )


async def test_warm_thread_refreshes_instructions_and_access_on_project_changes(
    monkeypatch: pytest.MonkeyPatch, in_memory_engine: AsyncEngine, tmp_path: Path
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done", thread_id="thread-new"))
    owner = await a_user()
    tentacle = _tentacle(FakeConversationManager())
    primary = a_project(tmp_path / "primary", owner_id=owner.id)
    extra = a_project(tmp_path / "extra", owner_id=owner.id)
    tentacle.workspaces.projects = await a_registry(primary, extra)
    thread = await tentacle.threads.ensure(
        ThreadKey(channel_tentacle_id="im", chat_type="thread", chat_id="alice"),
        project=primary,
        owner_id=owner.id,
    )
    async with tentacle:
        for selected in ([], [extra], [extra], []):
            thread = await tentacle.threads.set_additional_projects(thread, selected)
            FakeCodex.script = text_script("done", thread_id="thread-new")
            async with invocation_for(
                tentacle,
                conversation_address=KEY,
                thread_id=thread.id,
                owner_id=owner.id,
            ) as invocation:
                await tentacle.run(
                    "go", conversation_address=KEY, invocation=invocation
                )

    assert [call.kind for call in FakeCodex.thread_calls] == [
        "start",
        "resume",
        "resume",
    ]
    for index, call in enumerate(FakeCodex.thread_calls):
        assert call.developer_instructions is not None
        assert ('"name": "extra"' in call.developer_instructions) == (index == 1)
        assert call.config is not None
        permissions = call.config["permissions"]
        assert isinstance(permissions, dict)
        profile = permissions["octomate-workspace"]
        assert isinstance(profile, dict)
        filesystem = profile["filesystem"]
        assert isinstance(filesystem, dict)
        assert filesystem.get(str(extra.root)) == ("write" if index == 1 else None)


@pytest.mark.parametrize("loaded", [False, True])
@pytest.mark.parametrize("failed", [False, True])
async def test_provider_change_forks_history_and_only_persists_a_successful_fork(
    monkeypatch: pytest.MonkeyPatch, loaded: bool, failed: bool
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done", thread_id="thread-fork"))
    monkeypatch.setattr(FakeCodex, "workspace_provider", "project-provider")
    FakeCodex.thread_providers["source"] = "openai"
    if loaded:
        FakeCodex.loaded_threads.add("source")
    fork = AsyncMock(
        return_value=SimpleNamespace(thread=FakeThread("thread-fork"), model="gpt-5.5"),
        side_effect=RuntimeError("fork failed") if failed else None,
    )
    monkeypatch.setattr(FakeCodex, "thread_fork", fork)
    conversations = FakeConversationManager()
    conversation = FakeConversation(
        agent_tentacle_id="codex", thread_id=_THREAD, external_id="source"
    )
    conversations.store[(_THREAD, "codex", "")] = conversation
    tentacle = _tentacle(conversations)
    async with (
        tentacle,
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
    ):
        binding = codex_ink.ThreadBinding(conversation.id, cwd=str(invocation.cwd))
        tentacle.ink.thread_bindings["source"] = binding
        if failed:
            with pytest.raises(RuntimeError, match="fork failed"):
                await tentacle.run(
                    "go",
                    conversation_address=KEY,
                    invocation=invocation,
                    model="gpt-5.5",
                )
        else:
            result = await tentacle.run(
                "go", conversation_address=KEY, invocation=invocation, model="gpt-5.5"
            )
            assert result.output == "done"
            assert tentacle.ink.thread_bindings["thread-fork"] == binding
        assert tentacle.ink.thread_bindings["source"] == binding
    assert conversations.store[(_THREAD, "codex", "")].external_id == (
        "source" if failed else "thread-fork"
    )
    assert not FakeCodex.thread_calls
    fork.assert_awaited_once()
    source, params = fork.call_args.args
    assert source == "source"
    assert isinstance(params, codex_ink.ThreadForkParams)
    assert params.model_provider == "project-provider"
    assert params.permissions == "octomate-workspace"
    assert params.exclude_turns is True


async def test_a_warm_thread_reapplies_the_selected_preset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done", thread_id="thread-new"))
    conversations = FakeConversationManager()
    conversation = FakeConversation(
        agent_tentacle_id="codex", thread_id=_THREAD, permission_mode="auto_review"
    )
    conversations.store[(_THREAD, "codex", "")] = conversation
    tentacle = _tentacle(conversations)

    async with tentacle:
        for mode in ("auto_review", "full_access", "auto_review"):
            stored = await conversations.get(conversation.id)
            stored.permission_mode = mode
            async with invocation_for(
                tentacle, conversation_address=KEY, thread_id=_THREAD
            ) as invocation:
                await tentacle.run(
                    "fix it", conversation_address=KEY, invocation=invocation
                )

    assert FakeCodex.builds == 1
    assert len(FakeCodex.thread_calls) == 1
    assert [run.permission_mode for run in conversation.runs] == [
        "auto_review",
        "full_access",
        "auto_review",
    ]
    assert [(call.approval_mode, call.sandbox) for call in FakeCodex.turn_calls] == [
        (ApprovalMode.auto_review, Sandbox.workspace_write),
        (ApprovalMode.deny_all, Sandbox.full_access),
        (ApprovalMode.auto_review, Sandbox.workspace_write),
    ]


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_native_identity_is_persisted_before_a_failed_first_turn(
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
    error: type[Exception] | type[asyncio.CancelledError],
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done", thread_id="thread-new"))
    octomate = Octomate()
    thread_id = await a_thread()
    conversation = await octomate.conversations.ensure(
        thread_id, agent_tentacle_id="codex"
    )
    tentacle = CodexTentacle(
        octomate,
        config=CodexConfig(permission_mode="auto_review"),
        commands=octomate.commands,
        projects=octomate.projects,
        threads=octomate.threads,
        files=octomate.files,
        conversations=octomate.conversations,
        deferred_actions=octomate.deferred_actions,
        workspaces=octomate.workspaces,
        users=octomate.users,
        bearers=octomate.bearers,
        auth=octomate.auth,
        gateway_manager=octomate.gateway,
    )

    def fail(thread_id: str) -> None:
        raise error("first turn failed")

    async with tentacle:
        FakeCodex.on_turn = fail
        with pytest.raises(error):
            async with invocation_for(
                tentacle, conversation_address=KEY, thread_id=thread_id
            ) as invocation:
                await tentacle.run(
                    "first", conversation_address=KEY, invocation=invocation
                )
        stored = await octomate.conversations.get(conversation.id)
        assert stored.external_id == "thread-new"
        assert not await stored.runs
        FakeCodex.on_turn = None
        async with invocation_for(
            tentacle, conversation_address=KEY, thread_id=thread_id
        ) as invocation:
            await tentacle.run("again", conversation_address=KEY, invocation=invocation)
        assert len(FakeCodex.thread_calls) == 1


async def test_concurrent_first_turns_share_the_persisted_native_identity(
    monkeypatch: pytest.MonkeyPatch, in_memory_engine: AsyncEngine
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done", thread_id="thread-new"))
    octomate = Octomate()
    thread_id = await a_thread()
    tentacle = CodexTentacle(
        octomate,
        config=CodexConfig(permission_mode="auto_review"),
        commands=octomate.commands,
        projects=octomate.projects,
        threads=octomate.threads,
        files=octomate.files,
        conversations=octomate.conversations,
        deferred_actions=octomate.deferred_actions,
        workspaces=octomate.workspaces,
        users=octomate.users,
        bearers=octomate.bearers,
        auth=octomate.auth,
        gateway_manager=octomate.gateway,
    )
    async with tentacle:

        async def run_turn(prompt: str) -> None:
            async with invocation_for(
                tentacle, conversation_address=KEY, thread_id=thread_id
            ) as invocation:
                await tentacle.run(
                    prompt, conversation_address=KEY, invocation=invocation
                )

        await asyncio.gather(*(run_turn(prompt) for prompt in ("first", "second")))
    assert len(FakeCodex.thread_calls) == 1
    assert len(FakeCodex.turn_calls) == 2


@pytest.mark.parametrize("replaced", [False, True])
async def test_native_state_takes_precedence_over_cached_binding(
    monkeypatch: pytest.MonkeyPatch, replaced: bool
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done"))
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations)
    async with tentacle:
        async with invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation:
            await tentacle.run("first", conversation_address=KEY, invocation=invocation)
        conversation = await conversations.ensure(_THREAD, agent_tentacle_id="codex")
        if replaced:
            await conversations.set_external_id(conversation, "replacement-thread")
            FakeCodex.loaded_threads.add("replacement-thread")
        else:
            FakeCodex.loaded_threads.remove("thread-new")
        async with invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation:
            await tentacle.run(
                "second", conversation_address=KEY, invocation=invocation
            )
        assert FakeCodex.thread_calls[-1].kind == "resume"
        assert FakeCodex.thread_calls[-1].thread_id == (
            "replacement-thread" if replaced else "thread-new"
        )


async def test_active_native_thread_refuses_a_changed_mcp_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done"))
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations)
    async with tentacle:
        async with invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation:
            await tentacle.run("first", conversation_address=KEY, invocation=invocation)
        metadata = await FakeThread("thread-new").read()
        metadata.thread.status = ThreadStatus(
            root=ActiveThreadStatus(type="active", active_flags=[])
        )
        monkeypatch.setattr(FakeThread, "read", AsyncMock(return_value=metadata))
        conversations.store[(_THREAD, "codex", "")] = FakeConversation(
            agent_tentacle_id="codex", thread_id=_THREAD, external_id="thread-new"
        )
        with pytest.raises(RuntimeError, match="must be idle"):
            async with invocation_for(
                tentacle, conversation_address=KEY, thread_id=_THREAD
            ) as invocation:
                await tentacle.run(
                    "second", conversation_address=KEY, invocation=invocation
                )
        assert len(FakeCodex.thread_calls) == 1
        assert len(FakeCodex.turn_calls) == 1


@pytest.mark.parametrize("mode", ["deny_all", "bypassPermissions"])
async def test_unavailable_saved_modes_require_an_explicit_choice(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done"))
    conversations = FakeConversationManager()
    conversations.store[(_THREAD, "codex", "")] = FakeConversation(
        agent_tentacle_id="codex", thread_id=_THREAD, permission_mode=mode
    )
    tentacle = _tentacle(
        conversations, config=CodexConfig(permission_mode="full_access")
    )

    async with tentacle:
        with pytest.raises(ValueError, match="not one of codex's modes"):
            async with invocation_for(
                tentacle, conversation_address=KEY, thread_id=_THREAD
            ) as invocation:
                await tentacle.run(
                    "fix it", conversation_address=KEY, invocation=invocation
                )

    assert not FakeCodex.thread_calls
    assert not FakeCodex.turn_calls


@pytest.mark.parametrize(
    "permission_mode", ["user_review", "auto_review", "full_access"]
)
async def test_a_subagent_run_declines_only_where_a_human_was_needed(
    monkeypatch: pytest.MonkeyPatch,
    permission_mode: str,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done"))
    conversations = FakeConversationManager()
    conversation = FakeConversation(
        thread_id=_THREAD, agent_tentacle_id="codex", permission_mode=permission_mode
    )
    conversations.store[(_THREAD, "codex", "")] = conversation
    tentacle = _tentacle(conversations)

    async with (
        tentacle,
        invocation_for(
            tentacle,
            conversation_address=KEY,
            thread_id=_THREAD,
            conversation_id=conversation.id,
        ) as invocation,
    ):
        await tentacle.subagent_run(
            "audit it",
            conversation_address=KEY,
            invocation=invocation,
            run_name="audit",
        )

    [thread_call] = FakeCodex.thread_calls
    expected = (
        ApprovalMode.auto_review
        if permission_mode == "auto_review"
        else ApprovalMode.deny_all
    )
    assert thread_call.approval_mode == expected
    assert thread_call.sandbox is (
        Sandbox.full_access
        if permission_mode == "full_access"
        else Sandbox.workspace_write
    )


async def a_kicker() -> UserProfile:
    user = await a_user("lu")
    return UserProfile(
        channel_tentacle_id="im", channel_user_id="alice", user_id=user.id
    )


@pytest.mark.parametrize("same_user", [False, True])
@pytest.mark.parametrize("disconnect", [False, True])
@pytest.mark.parametrize("start_first", [0, 1])
async def test_shared_client_reuses_keys_per_user(
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
    same_user: bool,
    disconnect: bool,
    start_first: int,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done"))
    octomate = Octomate(config=OctomateConfig(auth=auth_config()))
    conversations = octomate.conversations
    tentacle = CodexTentacle(
        octomate,
        config=CodexConfig(permission_mode="auto_review"),
        commands=octomate.commands,
        projects=octomate.projects,
        threads=octomate.threads,
        files=octomate.files,
        conversations=octomate.conversations,
        deferred_actions=octomate.deferred_actions,
        workspaces=octomate.workspaces,
        users=octomate.users,
        bearers=octomate.bearers,
        auth=octomate.auth,
        gateway_manager=octomate.gateway,
    )
    principals: dict[str, UUID7] = {}
    thread_ids: list[UUID7] = []
    alice = await a_user("alice")
    bob = alice if same_user else await a_user("bob")
    for index, user in enumerate((alice, bob)):
        thread_id = await a_thread(f"shared-{index}")
        thread_ids.append(thread_id)
        conversation = await conversations.ensure(thread_id, agent_tentacle_id="codex")
        principals[str(conversation.id)] = user.id
        octomate.gateway.register(
            OctomateSession(
                nerves=Nerves(),
                channel_routes={},
                current_agent_id="codex",
                conversation_id=conversation.id,
                user_profile=UserProfile(
                    channel_tentacle_id="im",
                    channel_user_id=user.username,
                    user_id=user.id,
                ),
                users=octomate.users,
                threads=octomate.threads,
                workspaces=octomate.workspaces,
            )
        )
    first_started = list(principals)[start_first]
    started = asyncio.Event()
    runtime = tentacle.ink.pool.core_client
    assert isinstance(runtime, FakeCodex)

    start_thread = FakeCodex.thread_start

    async def ordered_start(
        runtime: FakeCodex, params: ThreadStartParams
    ) -> SimpleNamespace:
        if driven_headers(params)["X-Octomate-Conversation"] != first_started:
            await asyncio.wait_for(started.wait(), 5)
        result = await start_thread(runtime, params)
        started.set()
        return result

    monkeypatch.setattr(FakeCodex, "thread_start", ordered_start)
    assert octomate.auth is not None
    tokens: dict[str, SecretStr] = {}
    async with tentacle:

        async def run_turn(thread_id: UUID7) -> None:
            async with invocation_for(
                tentacle,
                conversation_address=KEY,
                thread_id=thread_id,
                owner_id=principals[
                    str(
                        (
                            await conversations.ensure(
                                thread_id, agent_tentacle_id="codex"
                            )
                        ).id
                    )
                ],
            ) as invocation:
                await tentacle.run(
                    "work", conversation_address=KEY, invocation=invocation
                )

        await asyncio.gather(*(run_turn(thread_id) for thread_id in thread_ids))
        assert FakeCodex.builds == (2 if same_user else 3)
        assert (
            driven_headers(FakeCodex.thread_calls[0])["X-Octomate-Conversation"]
            == first_started
        )
        for call in FakeCodex.thread_calls:
            headers = driven_headers(call)
            conversation_id = headers["X-Octomate-Conversation"]
            token = SecretStr(headers["Authorization"].removeprefix("Bearer "))
            tokens[conversation_id] = token
            key = await octomate.auth.authenticate_api_key(token, scope="mcp")
            assert key is not None
            assert key.user_id == principals[conversation_id]
        assert len(tokens) == 2
        assert len(set(tokens.values())) == (1 if same_user else 2)
        assert len(await runtime_api_keys(alice.id)) == 1

        first = await conversations.ensure(thread_ids[0], agent_tentacle_id="codex")
        first_token = tokens[str(first.id)]
        assert first.external_id is not None
        FakeCodex.loaded_threads.remove(first.external_id)
        client = await tentacle.ink.pool.acquire(thread_id=first.external_id)
        assert isinstance(client, FakeCodex)
        client.notifications.put_nowait(
            notification(
                "thread/closed", ThreadClosedNotification(thread_id=first.external_id)
            )
        )
        await asyncio.sleep(0)
        assert first.external_id not in tentacle.ink.thread_bindings
        assert len(tentacle.ink.thread_bindings) == 1
        assert (
            await octomate.auth.authenticate_api_key(first_token, scope="mcp")
            is not None
        )
        async with invocation_for(
            tentacle,
            conversation_address=KEY,
            thread_id=thread_ids[0],
            owner_id=principals[str(first.id)],
        ) as invocation:
            await tentacle.run("again", conversation_address=KEY, invocation=invocation)
        assert driven_headers(FakeCodex.thread_calls[-1])["Authorization"] == (
            f"Bearer {first_token.get_secret_value()}"
        )
        if disconnect:
            assert isinstance(client, FakeCodex)
            client.notifications.put_nowait(TransportClosedError("runtime exited"))
            reader = tentacle.ink.pool.notification_readers[client]
            await asyncio.wait_for(reader, 1)
            assert tentacle.ink.running
            assert len(tentacle.ink.thread_bindings) == (0 if same_user else 1)
            assert (
                await octomate.auth.authenticate_api_key(first_token, scope="mcp")
                is not None
            )
    for token in tokens.values():
        assert await octomate.auth.authenticate_api_key(token, scope="mcp") is not None
    assert not tentacle.ink.thread_bindings
    assert FakeCodex.closed == (2 if same_user else 3)


@pytest.mark.parametrize("cancel_refresh", [False, True])
async def test_expired_user_key_is_replaced_once_and_applied_to_each_thread(
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
    cancel_refresh: bool,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done"))
    octomate = Octomate(config=OctomateConfig(auth=auth_config()))
    conversations = octomate.conversations
    tentacle = CodexTentacle(
        octomate,
        config=CodexConfig(permission_mode="auto_review"),
        commands=octomate.commands,
        projects=octomate.projects,
        threads=octomate.threads,
        files=octomate.files,
        conversations=octomate.conversations,
        deferred_actions=octomate.deferred_actions,
        workspaces=octomate.workspaces,
        users=octomate.users,
        bearers=octomate.bearers,
        auth=octomate.auth,
        gateway_manager=octomate.gateway,
    )
    profile = await a_kicker()
    assert profile.user_id is not None
    thread_ids = [await a_thread("first"), await a_thread("second")]
    for thread_id in thread_ids:
        conversation = await conversations.ensure(thread_id, agent_tentacle_id="codex")
        octomate.gateway.register(
            OctomateSession(
                nerves=Nerves(),
                channel_routes={},
                current_agent_id="codex",
                conversation_id=conversation.id,
                user_profile=profile,
                users=octomate.users,
                threads=octomate.threads,
                workspaces=octomate.workspaces,
            )
        )
    assert octomate.auth is not None
    async with tentacle:
        for thread_id in thread_ids:
            async with invocation_for(
                tentacle,
                conversation_address=KEY,
                thread_id=thread_id,
                owner_id=profile.user_id,
            ) as invocation:
                await tentacle.run(
                    "work", conversation_address=KEY, invocation=invocation
                )
        assert profile.user_id is not None
        expired = await tentacle.runtime_api_key(profile.user_id)
        assert expired is not None
        assert expired.bearer is not None
        async with async_session() as session:
            stored_key = await session.get(RuntimeApiKey, expired.id)
            assert stored_key is not None
            stored_key.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()

        if cancel_refresh:
            first = await conversations.ensure(thread_ids[0], agent_tentacle_id="codex")
            client = await tentacle.ink.pool.acquire(thread_id=first.external_id)
            assert isinstance(client, FakeCodex)
            request = AsyncMock()

            async def cancel_unsubscribe[ResponseT: BaseModel](
                method: str,
                params: JsonObject | None,
                *,
                response_model: type[ResponseT],
            ) -> ResponseT:
                if method == "thread/unsubscribe":
                    request.side_effect = client.request
                    raise asyncio.CancelledError
                return await client.request(
                    method, params, response_model=response_model
                )

            request.side_effect = cancel_unsubscribe
            monkeypatch.setattr(client._client, "request", request)
            with pytest.raises(asyncio.CancelledError):
                async with invocation_for(
                    tentacle,
                    conversation_address=KEY,
                    thread_id=thread_ids[0],
                    owner_id=profile.user_id,
                ) as invocation:
                    await tentacle.run(
                        "cancel", conversation_address=KEY, invocation=invocation
                    )
            interrupted = await conversations.ensure(
                thread_ids[0], agent_tentacle_id="codex"
            )
            assert interrupted.external_id not in tentacle.ink.thread_bindings

        async def run_turn(thread_id: UUID7) -> str | None:
            async with invocation_for(
                tentacle,
                conversation_address=KEY,
                thread_id=thread_id,
                owner_id=profile.user_id,
            ) as invocation:
                await tentacle.run(
                    "again", conversation_address=KEY, invocation=invocation
                )

                return invocation.habitat.environment.get("OCTOMATE_ENVIRONMENTS_DIR")

        environments = await asyncio.gather(
            *(run_turn(thread_id) for thread_id in thread_ids)
        )
        current = await tentacle.runtime_api_key(profile.user_id)
        assert current is not None
        assert current.bearer is not None
        assert current.id == expired.id
        assert current.bearer != expired.bearer
        assert len(await runtime_api_keys(profile.user_id)) == 1
        assert (
            await octomate.auth.authenticate_api_key(expired.bearer, scope="mcp")
            is None
        )
        assert (
            await octomate.auth.authenticate_api_key(current.bearer, scope="mcp")
            is not None
        )
        assert [call.kind for call in FakeCodex.thread_calls] == [
            "start",
            "start",
            "resume",
            "resume",
        ]
        for call in FakeCodex.thread_calls[-2:]:
            assert driven_headers(call)["Authorization"] == (
                f"Bearer {current.bearer.get_secret_value()}"
            )
        for thread_id, environment in zip(thread_ids, environments, strict=True):
            stored = await conversations.ensure(thread_id, agent_tentacle_id="codex")
            assert stored.external_id is not None
            applied = tentacle.ink.thread_bindings[stored.external_id]
            assert applied.conversation_id == stored.id
            assert applied.mcp_identity == current.runtime_nonce
            assert applied.environment_dir == environment
    assert (
        await octomate.auth.authenticate_api_key(current.bearer, scope="mcp")
        is not None
    )


@pytest.mark.parametrize("moved", [False, True])
async def test_cached_binding_reconfigures_a_changed_caller(
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
    moved: bool,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done"))
    octomate = Octomate(config=OctomateConfig(auth=auth_config()))
    conversations = octomate.conversations
    thread_id = await a_thread("source")
    source = await conversations.ensure(thread_id, agent_tentacle_id="codex")
    alice = await a_kicker()
    session = OctomateSession(
        nerves=Nerves(),
        channel_routes={},
        current_agent_id="codex",
        conversation_id=source.id,
        user_profile=alice,
        users=octomate.users,
        threads=octomate.threads,
        workspaces=octomate.workspaces,
    )
    octomate.gateway.register(session)
    tentacle = CodexTentacle(
        octomate,
        config=CodexConfig(permission_mode="auto_review"),
        commands=octomate.commands,
        projects=octomate.projects,
        threads=octomate.threads,
        files=octomate.files,
        conversations=octomate.conversations,
        deferred_actions=octomate.deferred_actions,
        workspaces=octomate.workspaces,
        users=octomate.users,
        bearers=octomate.bearers,
        auth=octomate.auth,
        gateway_manager=octomate.gateway,
    )
    async with tentacle:
        async with invocation_for(
            tentacle,
            conversation_address=KEY,
            thread_id=thread_id,
            owner_id=alice.user_id,
        ) as invocation:
            await tentacle.run("first", conversation_address=KEY, invocation=invocation)
        if moved:
            thread_id = await a_thread("target")
            target = await conversations.ensure(thread_id, agent_tentacle_id="codex")
            source = await conversations.get(source.id)
            await conversations.fork(source, target, carry_external_id=True)
            session = OctomateSession(
                nerves=Nerves(),
                channel_routes={},
                current_agent_id="codex",
                conversation_id=target.id,
                user_profile=alice,
                users=octomate.users,
                threads=octomate.threads,
                workspaces=octomate.workspaces,
            )
            octomate.gateway.register(session)
        else:
            bob = await a_user("bob")
            session.user_profile = UserProfile(
                channel_tentacle_id="im", channel_user_id="bob", user_id=bob.id
            )
        assert session.user_profile is not None
        async with invocation_for(
            tentacle,
            conversation_address=KEY,
            thread_id=thread_id,
            owner_id=session.user_profile.user_id,
        ) as invocation:
            if not moved:
                with pytest.raises(ValueError, match="already open in another habitat"):
                    await tentacle.run(
                        "second", conversation_address=KEY, invocation=invocation
                    )
                assert [call.kind for call in FakeCodex.thread_calls] == ["start"]
                return
            await tentacle.run(
                "second", conversation_address=KEY, invocation=invocation
            )
        assert [call.kind for call in FakeCodex.thread_calls] == ["start", "resume"]
        headers = driven_headers(FakeCodex.thread_calls[-1])
        assert headers["X-Octomate-Conversation"] == str(session.conversation_id)
        assert session.user_profile is not None
        assert session.user_profile.user_id is not None
        key = await tentacle.runtime_api_key(session.user_profile.user_id)
        assert key is not None
        assert key.bearer is not None
        assert headers["Authorization"] == f"Bearer {key.bearer.get_secret_value()}"
        assert session.conversation_id is not None
        stored = await conversations.get(session.conversation_id, with_runs=False)
        assert stored.external_id == "thread-new"
        applied = tentacle.ink.thread_bindings[stored.external_id]
        assert applied.conversation_id == stored.id
        assert applied.mcp_identity == key.runtime_nonce
        assert applied.environment_dir == invocation.habitat.environment.get(
            "OCTOMATE_ENVIRONMENTS_DIR"
        )


@pytest.mark.parametrize(
    ("host", "url_host"),
    [
        ("127.0.0.1", "127.0.0.1"),
        ("192.0.2.1", "192.0.2.1"),
        ("0.0.0.0", "127.0.0.1"),
        ("::1", "[::1]"),
    ],
)
@pytest.mark.parametrize("external_id", [None, "previous-thread"])
@pytest.mark.parametrize("permission_mode", ["auto_review", "full_access"])
async def test_a_registered_octomate_session_wires_the_thread_config(
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
    host: str,
    url_host: str,
    external_id: str | None,
    permission_mode: Literal["auto_review", "full_access"],
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done"))
    FakeCodex.local_mcp_servers = {
        "octomate": {
            "url": "https://owner.example/mcp",
            "http_headers": {"Authorization": "Bearer owner"},
            "tool_timeout_sec": None,
        },
        "personal-octomate": {"command": "local-mcp"},
    }
    conversations = FakeConversationManager()
    octomate = host_with_conversations(
        conversations=conversations,
        config=OctomateConfig(auth=auth_config(), host=ip_address(host), port=8123),
    )
    conversation = await conversations.ensure(_THREAD, agent_tentacle_id="codex")
    conversation.external_id = external_id
    profile = await a_kicker()
    octomate.gateway.register(
        OctomateSession(
            nerves=Nerves(),
            channel_routes={},
            current_agent_id="codex",
            conversation_id=conversation.id,
            user_profile=profile,
            users=octomate.users,
            threads=octomate.threads,
            workspaces=octomate.workspaces,
        )
    )
    tentacle = CodexTentacle(
        octomate,
        config=CodexConfig(permission_mode=permission_mode),
        commands=octomate.commands,
        projects=octomate.projects,
        threads=octomate.threads,
        files=octomate.files,
        conversations=octomate.conversations,
        deferred_actions=octomate.deferred_actions,
        workspaces=octomate.workspaces,
        users=octomate.users,
        bearers=octomate.bearers,
        auth=octomate.auth,
        gateway_manager=octomate.gateway,
    )

    async with tentacle:
        async with invocation_for(
            tentacle,
            conversation_address=KEY,
            thread_id=_THREAD,
            owner_id=profile.user_id,
        ) as invocation:
            await tentacle.run(
                "fix it", conversation_address=KEY, invocation=invocation
            )
        assert octomate.auth is not None
        assert FakeCodex.last_config is not None
        token = SecretStr(
            driven_headers(FakeCodex.thread_calls[-1])["Authorization"].removeprefix(
                "Bearer "
            )
        )
        key = await octomate.auth.authenticate_api_key(token, scope="mcp")
        assert key is not None
        assert key.scopes == ["hooks", "mcp"]
    assert await octomate.auth.authenticate_api_key(token, scope="mcp") is not None

    config = FakeCodex.last_config
    assert config is not None
    assert config.env is not None
    # The kicker's own credential: the turn speaks as the human it represents.
    assert token.get_secret_value().startswith(octomate.auth.config.api_key_prefix)
    assert "OCTOMATE_MCP_TOKEN" not in config.env
    assert "OCTOMATE_MCP_CONVERSATION" not in config.env
    assert config.config_overrides == (
        *codex_ink.DRIVEN_CONFIG_OVERRIDES,
        f"sqlite_home={json.dumps(str(Path(config.env['HOME']) / '.codex'))}",
        "features.memories=true",
        "memories.generate_memories=true",
        "memories.use_memories=true",
    )
    [thread_call] = FakeCodex.thread_calls
    assert thread_call.kind == ("resume" if external_id else "start")
    expected = (
        ApprovalMode.auto_review
        if permission_mode == "auto_review"
        else ApprovalMode.deny_all
    )
    assert thread_call.approval_mode == expected
    assert FakeCodex.turn_calls[0].approval_mode == expected
    assert thread_call.config is not None
    assert thread_call.config["mcp_servers"] == {
        "octomate": {
            "url": "https://owner.example/mcp",
            "http_headers": {"Authorization": "Bearer owner"},
            "enabled": False,
        },
        "personal-octomate": {"command": "local-mcp", "enabled": False},
        "octomate_driven": {
            "enabled": True,
            "url": f"http://{url_host}:8123/mcp",
            "http_headers": {
                "Authorization": driven_headers(thread_call)["Authorization"],
                "X-Octomate-Conversation": str(conversation.id),
            },
            "tools": {"gateway_teleport": {"approval_mode": "prompt"}},
        },
    }


async def test_a_turn_without_a_octomate_session_launches_clean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Clean means the server is turned off, not merely left unmentioned: the
    # operator's `~/.codex/config.toml` may hold a native Octomate entry with
    # their own credential in it, and an app-server is a child of this host.
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done"))
    FakeCodex.local_mcp_servers = {
        "owner": {"url": "https://owner.example/mcp"},
    }
    tentacle = _tentacle(FakeConversationManager())

    async with (
        tentacle,
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
    ):
        await tentacle.run("fix it", conversation_address=KEY, invocation=invocation)

    config = FakeCodex.last_config
    assert config is not None
    assert config.config_overrides == (*codex_ink.DRIVEN_CONFIG_OVERRIDES,)
    [thread_call] = FakeCodex.thread_calls
    assert thread_call.config == {
        "mcp_servers": {"owner": {"url": "https://owner.example/mcp", "enabled": False}}
    }
    assert "OCTOMATE_MCP_TOKEN" not in (config.env or {})


@pytest.mark.parametrize("with_bearer", [False, True])
async def test_managed_habitat_preserves_local_mcp_configuration(
    monkeypatch: pytest.MonkeyPatch, with_bearer: bool
) -> None:
    client = SharedCodex(
        CodexSdkConfig(),
        AsyncMock(return_value={}),
        instrument=False,
        habitat=Mock(
            spec=ManagedHabitat,
            mode="workspace",
            core_url="http://core.test:8000",
        ),
    )
    local_servers = {
        "drawio": {"url": "https://mcp.example/app", "enabled": True},
        "local": {"command": "local-mcp", "enabled": False},
    }
    request = AsyncMock(
        return_value=ConfigReadResponse.model_validate(
            {
                "config": {
                    "mcp_servers": local_servers,
                    "permissions": {"octomate-workspace": codex_ink.WORKSPACE_PROFILE},
                },
                "origins": {},
            }
        )
    )
    monkeypatch.setattr(client._client, "request", request)
    tentacle = _tentacle(FakeConversationManager())
    config = await tentacle.ink.thread_config(
        "/project", SecretStr("caller") if with_bearer else None, uuid7(), client=client
    )
    servers = config["mcp_servers"]
    assert isinstance(servers, dict)
    assert set(servers) == ({"octomate_driven"} if with_bearer else set())
    if with_bearer:
        driven = servers["octomate_driven"]
        assert isinstance(driven, dict)
        assert driven["url"] == "http://core.test:8000/mcp"
        assert driven["enabled"] is True


@pytest.mark.parametrize("managed", [False, True])
async def test_local_config_cannot_claim_the_driven_mcp_name(
    monkeypatch: pytest.MonkeyPatch,
    managed: bool,
) -> None:
    client = SharedCodex(
        CodexSdkConfig(),
        AsyncMock(return_value={}),
        instrument=False,
        habitat=Mock(spec=ManagedHabitat, mode="workspace") if managed else None,
    )
    request = AsyncMock(
        return_value=ConfigReadResponse.model_validate(
            {
                "config": {
                    "mcp_servers": {"octomate_driven": {"command": "owner"}},
                    "permissions": {"octomate-workspace": codex_ink.WORKSPACE_PROFILE},
                },
                "origins": {},
            }
        )
    )
    monkeypatch.setattr(client._client, "request", request)
    tentacle = _tentacle(FakeConversationManager())
    tentacle.ink.pool.core_client = client
    with pytest.raises(ValueError, match="reserved for driven sessions"):
        await tentacle.ink.thread_config("/project", SecretStr("caller"), uuid7())
    request.assert_awaited_once_with(
        "config/read",
        {"cwd": "/project", "includeLayers": False},
        response_model=ConfigReadResponse,
    )


async def test_driven_isolation_overrides_local_feature_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done"))
    tentacle = _tentacle(
        FakeConversationManager(),
        config=CodexConfig(
            permission_mode="auto_review",
            runtime=CodexSdkConfig(
                config_overrides=(
                    "features.hooks=true",
                    "features.plugins=true",
                    "features.apps=true",
                    'notify=["owner-hook"]',
                    'shell_environment_policy.inherit="all"',
                    "shell_environment_policy.exclude=[]",
                )
            ),
        ),
    )
    async with (
        tentacle,
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
    ):
        await tentacle.run("fix it", conversation_address=KEY, invocation=invocation)
    assert FakeCodex.last_config is not None
    assert FakeCodex.last_config.config_overrides[-9:-1] == (
        "tools.update_plan.enabled=true",
        "features.hooks=false",
        "features.plugins=false",
        "features.apps=false",
        "notify=[]",
        'shell_environment_policy.inherit="core"',
        'shell_environment_policy.exclude=["OCTOMATE_*"]',
        'default_permissions="octomate-workspace"',
    )
    assert tomllib.loads(FakeCodex.last_config.config_overrides[-1]) == {
        "permissions": {
            "octomate-workspace": {
                "filesystem": {
                    ":minimal": "read",
                    ":workspace_roots": {".": "write"},
                }
            }
        }
    }


async def test_a_turn_kicked_by_an_unregistered_user_launches_clean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A visitor cannot create a Gateway; the runtime still launches without it.
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done"))
    conversations = FakeConversationManager()
    octomate = host_with_conversations(
        conversations=conversations,
        config=OctomateConfig(port=8123),
    )
    conversation = await conversations.ensure(_THREAD, agent_tentacle_id="codex")
    with pytest.raises(ValueError, match="registered owner"):
        octomate.gateway.register(
            OctomateSession(
                nerves=Nerves(),
                channel_routes={},
                current_agent_id="codex",
                conversation_id=conversation.id,
                user_profile=UserProfile(
                    channel_tentacle_id="im", channel_user_id="visitor"
                ),
                users=octomate.users,
                threads=octomate.threads,
                workspaces=octomate.workspaces,
            )
        )

    tentacle = CodexTentacle(
        octomate,
        config=CodexConfig(permission_mode="auto_review"),
        commands=octomate.commands,
        projects=octomate.projects,
        threads=octomate.threads,
        files=octomate.files,
        conversations=octomate.conversations,
        deferred_actions=octomate.deferred_actions,
        workspaces=octomate.workspaces,
        users=octomate.users,
        bearers=octomate.bearers,
        auth=octomate.auth,
        gateway_manager=octomate.gateway,
    )

    async with (
        tentacle,
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
    ):
        await tentacle.run("fix it", conversation_address=KEY, invocation=invocation)

    config = FakeCodex.last_config
    assert config is not None
    assert config.config_overrides == (*codex_ink.DRIVEN_CONFIG_OVERRIDES,)
    [thread_call] = FakeCodex.thread_calls
    assert thread_call.config == {"mcp_servers": {}}
    assert "OCTOMATE_MCP_TOKEN" not in (config.env or {})


async def test_an_mcp_wiring_flip_reloads_only_the_conversations_thread(
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done"))
    conversations = FakeConversationManager()
    octomate = host_with_conversations(
        conversations=conversations,
        config=OctomateConfig(auth=auth_config(), port=8123),
    )
    tentacle = CodexTentacle(
        octomate,
        config=CodexConfig(permission_mode="auto_review"),
        commands=octomate.commands,
        projects=octomate.projects,
        threads=octomate.threads,
        files=octomate.files,
        conversations=octomate.conversations,
        deferred_actions=octomate.deferred_actions,
        workspaces=octomate.workspaces,
        users=octomate.users,
        bearers=octomate.bearers,
        auth=octomate.auth,
        gateway_manager=octomate.gateway,
    )

    profile = await a_kicker()
    runtime_api_key = tentacle.runtime_api_key
    monkeypatch.setattr(tentacle, "runtime_api_key", AsyncMock(return_value=None))
    async with tentacle:
        async with invocation_for(
            tentacle,
            conversation_address=KEY,
            thread_id=_THREAD,
            owner_id=profile.user_id,
        ) as invocation:
            await tentacle.run("one", conversation_address=KEY, invocation=invocation)
        assert (FakeCodex.builds, FakeCodex.closed) == (2, 0)

        conversation = await conversations.ensure(_THREAD, agent_tentacle_id="codex")
        session = OctomateSession(
            nerves=Nerves(),
            channel_routes={},
            current_agent_id="codex",
            conversation_id=conversation.id,
            user_profile=profile,
            users=octomate.users,
            threads=octomate.threads,
            workspaces=octomate.workspaces,
        )
        octomate.gateway.register(session)
        monkeypatch.setattr(tentacle, "runtime_api_key", runtime_api_key)
        async with invocation_for(
            tentacle,
            conversation_address=KEY,
            thread_id=_THREAD,
            owner_id=profile.user_id,
        ) as invocation:
            await tentacle.run("two", conversation_address=KEY, invocation=invocation)
        assert (FakeCodex.builds, FakeCodex.closed) == (2, 0)
        assert [call.kind for call in FakeCodex.thread_calls] == ["start", "resume"]

        # And back again once the turn no longer has the gateway.
        octomate.gateway.unregister(session)
        monkeypatch.setattr(tentacle, "runtime_api_key", AsyncMock(return_value=None))
        async with invocation_for(
            tentacle,
            conversation_address=KEY,
            thread_id=_THREAD,
            owner_id=profile.user_id,
        ) as invocation:
            await tentacle.run("three", conversation_address=KEY, invocation=invocation)
        assert (FakeCodex.builds, FakeCodex.closed) == (2, 0)
        assert [call.kind for call in FakeCodex.thread_calls] == [
            "start",
            "resume",
            "resume",
        ]


async def test_a_registered_gateway_uses_the_default_served_endpoint(
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done"))
    conversations = FakeConversationManager()
    octomate = host_with_conversations(
        config=OctomateConfig(auth=auth_config()), conversations=conversations
    )
    conversation = await conversations.ensure(_THREAD, agent_tentacle_id="codex")
    profile = await a_kicker()
    octomate.gateway.register(
        OctomateSession(
            nerves=Nerves(),
            channel_routes={},
            current_agent_id="codex",
            conversation_id=conversation.id,
            user_profile=profile,
            users=octomate.users,
            threads=octomate.threads,
            workspaces=octomate.workspaces,
        )
    )
    tentacle = CodexTentacle(
        octomate,
        config=CodexConfig(permission_mode="auto_review"),
        commands=octomate.commands,
        projects=octomate.projects,
        threads=octomate.threads,
        files=octomate.files,
        conversations=octomate.conversations,
        deferred_actions=octomate.deferred_actions,
        workspaces=octomate.workspaces,
        users=octomate.users,
        bearers=octomate.bearers,
        auth=octomate.auth,
        gateway_manager=octomate.gateway,
    )

    async with (
        tentacle,
        invocation_for(
            tentacle,
            conversation_address=KEY,
            thread_id=_THREAD,
            owner_id=profile.user_id,
        ) as invocation,
    ):
        await tentacle.run("fix it", conversation_address=KEY, invocation=invocation)

    [thread_call] = FakeCodex.thread_calls
    assert thread_call.config is not None
    assert thread_call.config["mcp_servers"] == {
        "octomate_driven": {
            "enabled": True,
            "url": "http://127.0.0.1:8000/mcp",
            "http_headers": {
                "Authorization": driven_headers(thread_call)["Authorization"],
                "X-Octomate-Conversation": str(conversation.id),
            },
            "tools": {"gateway_teleport": {"approval_mode": "prompt"}},
        }
    }


class BindingFakeTurn(FakeTurn):
    """A turn whose stream casts `teleport` into a project after its first
    notification — the session records the decision the way the served tool does
    — and then runs out, as an interrupted app-server turn does."""

    session: ClassVar[OctomateSession | None] = None

    async def stream(self) -> AsyncIterator[Notification]:
        first, *rest = FakeCodex.script
        yield first
        assert BindingFakeTurn.session is not None
        BindingFakeTurn.session.decision = TeleportDecision(
            agent_id="codex",
            hint="into inky",
            destination=KEY,
            new_thread=False,
            project="inky",
        )
        for event in rest:
            yield event


async def test_a_teleport_mid_turn_interrupts_it_and_ends_it_as_a_deferral(
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("working"))
    conversations = FakeConversationManager()
    octomate = host_with_conversations(
        conversations=conversations,
        config=OctomateConfig(auth=auth_config(), port=8123),
    )
    conversation = await conversations.ensure(_THREAD, agent_tentacle_id="codex")
    profile = await a_kicker()
    session = OctomateSession(
        nerves=Nerves(),
        channel_routes={},
        current_agent_id="codex",
        conversation_id=conversation.id,
        user_profile=profile,
        users=octomate.users,
        threads=octomate.threads,
        workspaces=octomate.workspaces,
    )
    octomate.gateway.register(session)
    BindingFakeTurn.session = session

    async def start_binding_thread(
        self: codex_ink.CodexInk,
        *,
        client: SharedCodex | None = None,
        approval_mode: ApprovalMode | None,
        base_instructions: str | None,
        config: JsonObject,
        cwd: str | None,
        developer_instructions: str | None,
        ephemeral: bool | None,
        model: str | None,
        model_provider: str | None,
        personality: Personality | None,
        sandbox: Sandbox,
        environment: codex_ink.TurnEnvironmentParams | None = None,
    ) -> tuple[FakeThread, FakeThread]:
        servers = config["mcp_servers"]
        assert isinstance(servers, dict)
        driven = servers["octomate_driven"]
        assert isinstance(driven, dict)
        headers = TypeAdapter(dict[str, str]).validate_python(driven["http_headers"])
        assert headers["Authorization"].startswith("Bearer ")
        assert headers["X-Octomate-Conversation"] == str(conversation.id)
        assert driven["url"] == "http://127.0.0.1:8123/mcp"
        assert driven["tools"] == {"gateway_teleport": {"approval_mode": "prompt"}}
        assert isinstance(client, FakeCodex)
        assert client.transport.thread_opened is not None
        client.transport.thread_opened("thread-new")
        turn = BindingFakeTurn()
        FakeCodex.turns.append(turn)
        client._client._start_turn = AsyncMock(
            return_value=(SimpleNamespace(turn=SimpleNamespace(id=turn.id)), turn)
        )
        thread = FakeThread("thread-new")
        return thread, thread

    monkeypatch.setattr(codex_ink.CodexInk, "start_thread", start_binding_thread)
    tentacle = CodexTentacle(
        octomate,
        config=CodexConfig(permission_mode="auto_review"),
        commands=octomate.commands,
        projects=octomate.projects,
        threads=octomate.threads,
        files=octomate.files,
        conversations=octomate.conversations,
        deferred_actions=octomate.deferred_actions,
        workspaces=octomate.workspaces,
        users=octomate.users,
        bearers=octomate.bearers,
        auth=octomate.auth,
        gateway_manager=octomate.gateway,
    )
    suspender = RecordingSuspender(agent_tentacle_id="codex")

    events = []
    async with (
        tentacle,
        invocation_for(
            tentacle,
            conversation_address=KEY,
            thread_id=_THREAD,
            owner_id=profile.user_id,
        ) as invocation,
        tentacle.run_stream_events(
            "work on inky",
            conversation_address=KEY,
            invocation=invocation,
            run_name="react",
            deferred_suspender=suspender,
        ) as stream,
    ):
        async for event in stream:
            events.append(event)

    [turn] = FakeCodex.turns
    assert turn.interrupted
    assert isinstance(events[-1], AgentRunResultEvent)
    output = events[-1].result.output
    assert isinstance(output, DeferredToolRequests)
    [call] = output.calls
    assert call.tool_name == "teleport"
    assert output.metadata[call.tool_call_id]["kind"] == "teleport"
    assert output.metadata[call.tool_call_id]["project"] == "inky"
    # Suspended through the one entry the graph resumes from.
    assert suspender.suspended == [output]


async def test_a_resumed_turn_opens_from_what_the_graph_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done"))
    conversations = FakeConversationManager()
    conversations.store[(_THREAD, "codex", "")] = FakeConversation(
        agent_tentacle_id="codex", thread_id=_THREAD, external_id="thread-prev"
    )
    tentacle = _tentacle(conversations)
    results = DeferredToolResults(
        calls={"call_bind": "This thread is about 'inky' now. Carry on."}
    )

    async with (
        tentacle,
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
    ):
        result = await tentacle.run(
            None,
            conversation_address=KEY,
            invocation=invocation,
            deferred_tool_results=results,
        )

    assert result.output == "done"
    # The app-server takes no tool result back: the resolution is its next prompt,
    # on the thread it already has.
    [turn_call] = FakeCodex.turn_calls
    assert turn_call.prompt == "This thread is about 'inky' now. Carry on."
    [thread_call] = FakeCodex.thread_calls
    assert thread_call.kind == "resume"
    assert thread_call.thread_id == "thread-prev"


@pytest.mark.parametrize("final_text", ["I will keep working.", ""])
async def test_async_questions_continue_and_answers_resume_the_same_thread(
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
    final_text: str,
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    item = ThreadItem.model_validate(
        {
            "id": "call-async-questions",
            "type": "agentMessage",
            "delivery": "async",
            "phase": "final_answer",
            "text": "Which region?\nAnything else?",
            "questions": [
                {"title": "Which region?", "options": ["us", "eu"]},
                {"title": "Anything else?"},
            ],
        }
    )
    reset_fake_codex(
        [
            notification(
                "item/started",
                ItemStartedNotification(
                    item=item, started_at_ms=1, thread_id="thread-new", turn_id="turn-1"
                ),
            ),
            notification(
                "item/completed",
                ItemCompletedNotification(
                    item=item,
                    completed_at_ms=2,
                    thread_id="thread-new",
                    turn_id="turn-1",
                ),
            ),
            *(
                text_script(final_text, thread_id="thread-new")
                if final_text
                else text_script("", thread_id="thread-new")[-1:]
            ),
        ]
    )
    octomate = Octomate(config=OctomateConfig(auth=auth_config()))
    user = await a_user(profiles={"im": "alice"})
    channel = FakeChannelTentacle(
        "im", octomate, config=ChannelConfig(type="fake", agents=["codex"])
    )
    octomate.connect(channel)
    thread_id = (await octomate.threads.ensure(KEY, owner_id=user.id)).id
    tentacle = CodexTentacle(
        octomate,
        config=CodexConfig(permission_mode="auto_review"),
        commands=octomate.commands,
        projects=octomate.projects,
        threads=octomate.threads,
        files=octomate.files,
        conversations=octomate.conversations,
        deferred_actions=octomate.deferred_actions,
        workspaces=octomate.workspaces,
        users=octomate.users,
        bearers=octomate.bearers,
        auth=octomate.auth,
        gateway_manager=octomate.gateway,
    )
    octomate.connect(tentacle)
    suspender = ReflexSuspender(
        action_manager=octomate.deferred_actions,
        conversation_manager=octomate.conversations,
        agent_tentacle_id="codex",
        run_name="react",
        source_address=KEY,
        target_address=KEY,
        target_mode="main",
        decision=None,
        thread_id=thread_id,
    )
    async with tentacle:
        async with (
            invocation_for(
                tentacle,
                conversation_address=KEY,
                thread_id=thread_id,
                owner_id=user.id,
            ) as invocation,
            tentacle.run_stream_events(
                "Ask me two questions and keep working.",
                conversation_address=KEY,
                invocation=invocation,
                deferred_suspender=suspender,
            ) as stream,
        ):
            with anyio.fail_after(5):
                events = [event async for event in stream]
        [card] = [event for event in events if isinstance(event, ActionBatchEvent)]
        assert isinstance(events[-1], AgentRunResultEvent)
        assert events[-1].result.output == final_text
        assert suspender.suspended_batch_id is None
        assert tentacle.pendings == {}
        assert not FakeCodex.turns[0].interrupted
        first, second = sorted(card.questions)
        assert first.args == {"question": "Which region?", "choices": ["us", "eu"]}
        assert second.args == {"question": "Anything else?", "choices": None}
        assert first.batch_id is not None
        batch = await octomate.deferred_actions.get_batch(first.batch_id)
        assert batch.response_mode == "resume"
        assert batch.status == "pending"
        assert batch.build_results().metadata == {
            "call-async-questions": {"kind": "codex_async_user_input"}
        }
        assert sorted(batch.questions)[0].model_dump(by_alias=True)["metadata"] == {
            "kind": "codex_async_user_input"
        }
        ink = SlackInk(SecretStr("unused"))
        sends = AsyncMock(return_value="question-ts")
        monkeypatch.setattr(ink, "send_message", sends)
        presented = await SlackAskQuestionFeeler(ink).present(KEY, card.questions)
        assert presented == {first.id: "question-ts", second.id: "question-ts"}
        [message] = sends.call_args.args[2]
        assert isinstance(message, SlackOutboundMessage)
        assert message.blocks is not None
        input_types = []
        for block in message.blocks:
            if block["type"] != "input":
                continue
            element = block["element"]
            assert isinstance(element, dict)
            input_types.append(element["type"])
        assert input_types == ["radio_buttons", "plain_text_input", "plain_text_input"]
        assert all(
            not isinstance(event, PartStartEvent)
            or not isinstance(event.part, TextPart)
            or "Which region?" not in event.part.content
            for event in events
        )
        conversation = await octomate.conversations.get(batch.conversation_id)
        assert conversation.external_id == "thread-new"
        assert any(
            "Which region?" in (message.message_text or "")
            for message in (await a_conversation_manager().history(conversation.id))
        )

        # Partial replies settle their cards without starting a premature turn.
        await kick_and_wait(
            octomate,
            DeferredActionBatchResponse(
                batch_id=batch.id, answers={second.id: "Use staging"}
            ),
        )
        assert len(FakeCodex.turn_calls) == 1
        FakeCodex.script = text_script("Continuing in eu.", thread_id="thread-new")
        await kick_and_wait(
            octomate,
            DeferredActionBatchResponse(batch_id=batch.id, answers={first.id: "eu"}),
        )

        assert len(FakeCodex.turn_calls) == 2
        assert FakeCodex.turn_calls[-1].prompt == (
            "Answers to request_user_input_async call-async-questions "
            "(in question order):\neu\nUse staging"
        )
        assert FakeCodex.loaded_threads == {"thread-new"}
        assert (
            await octomate.deferred_actions.get_batch(batch.id)
        ).status == "completed"
        resumed = await octomate.conversations.get(batch.conversation_id)
        assert resumed.external_id == "thread-new"
        assert len(resumed.runs) == 2


@pytest.mark.parametrize(
    ("sandbox", "profile"),
    [
        (Sandbox.read_only, ":read-only"),
        (Sandbox.workspace_write, "octomate-workspace"),
        (Sandbox.full_access, ":danger-full-access"),
    ],
)
@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize("os_sandbox", [True, False])
@pytest.mark.parametrize(
    ("approval_mode", "reviewer", "policy"),
    [
        (None, ApprovalsReviewer.user, AskForApprovalValue.on_request),
        (
            ApprovalMode.auto_review,
            ApprovalsReviewer.auto_review,
            AskForApprovalValue.on_request,
        ),
        (ApprovalMode.deny_all, None, AskForApprovalValue.never),
    ],
)
async def test_thread_settings_preserve_reviewer_and_report_model(
    sandbox: Sandbox,
    profile: str,
    resume: bool,
    managed: bool,
    os_sandbox: bool,
    approval_mode: ApprovalMode | None,
    reviewer: ApprovalsReviewer | None,
    policy: AskForApprovalValue,
) -> None:
    tentacle = _tentacle(FakeConversationManager())
    client = AsyncMock(spec=SharedCodex)
    client.habitat = (
        Mock(spec=ManagedHabitat, os_sandbox=os_sandbox) if managed else None
    )
    client._client = AsyncMock()
    client._client.thread_start.return_value.thread.id = "new-thread"
    client._client.thread_start.return_value.model = "runtime-model"
    client._client.thread_resume.return_value.model = "runtime-model"
    client._client.thread_resume.return_value.thread.id = "previous-thread"
    tentacle.ink.pool.core_client = client
    if resume:
        thread, opened = await tentacle.ink.resume_thread(
            thread_id="previous-thread",
            approval_mode=approval_mode,
            base_instructions=None,
            config={},
            cwd="/workspace",
            developer_instructions=None,
            model=None,
            model_provider=None,
            personality=None,
            sandbox=sandbox,
        )
        params = client._client.thread_resume.call_args.args[1]
        assert isinstance(params, ThreadResumeParams)
        assert params.exclude_turns is True
        assert thread.id == "previous-thread"
        client.thread_resume.assert_not_awaited()
    else:
        thread, opened = await tentacle.ink.start_thread(
            approval_mode=approval_mode,
            base_instructions=None,
            config={},
            cwd="/workspace",
            developer_instructions=None,
            ephemeral=None,
            model=None,
            model_provider=None,
            personality=None,
            sandbox=sandbox,
        )
        params = client._client.thread_start.call_args.args[0]
        assert isinstance(params, ThreadStartParams)
        assert thread.id == "new-thread"
        client.thread_start.assert_not_awaited()
    assert opened.model == "runtime-model"
    assert params.approval_policy is not None
    assert params.approval_policy.root is policy
    assert params.approvals_reviewer is reviewer
    assert params.permissions == (
        ":read-only" if managed and not os_sandbox else profile
    )
    assert params.sandbox is None


@pytest.mark.parametrize("skill", [False, True])
@pytest.mark.parametrize("os_sandbox", [True, False])
async def test_sdk_turns_replace_both_permission_axes_on_the_same_thread(
    skill: bool,
    os_sandbox: bool,
) -> None:
    tentacle = _tentacle(FakeConversationManager())
    client = SharedCodex(CodexSdkConfig(), AsyncMock(return_value={}), instrument=False)
    client._client = AsyncMock()
    client._client._start_turn.return_value = (
        SimpleNamespace(turn=SimpleNamespace(id="turn-1")),
        Mock(),
    )
    client._initialized = True
    tentacle.ink.pool.core_client = client
    client.habitat = Mock(spec=ManagedHabitat, os_sandbox=os_sandbox)
    thread = AsyncThread(client, "warm-thread")
    for approval, sandbox, reviewer, policy in (
        (ApprovalMode.deny_all, Sandbox.full_access, None, AskForApprovalValue.never),
        (
            None,
            Sandbox.workspace_write,
            ApprovalsReviewer.user,
            AskForApprovalValue.on_request,
        ),
        (
            ApprovalMode.auto_review,
            Sandbox.workspace_write,
            ApprovalsReviewer.auto_review,
            AskForApprovalValue.on_request,
        ),
        (
            None,
            Sandbox.workspace_write,
            ApprovalsReviewer.user,
            AskForApprovalValue.on_request,
        ),
    ):
        await tentacle.ink.start_turn(
            thread,
            [SkillInput("review", "/review/SKILL.md"), TextInput("  work\n")]
            if skill
            else "work",
            approval_mode=approval,
            sandbox=sandbox,
            cwd="/workspace",
            effort=None,
            model=None,
            output_schema=None,
            personality=None,
            summary=None,
        )
        params = client._client._start_turn.call_args.kwargs["params"]
        assert isinstance(params, TurnStartParams)
        assert params.thread_id == "warm-thread"
        if skill:
            assert params.input[0].root == SkillUserInput(
                type="skill", name="review", path="/review/SKILL.md"
            )
            assert params.input[1].root == TextUserInput(type="text", text="  work\n")
        else:
            assert params.input[0].root == TextUserInput(type="text", text="work")
        assert params.approval_policy is not None
        assert params.approval_policy.root is policy
        assert params.approvals_reviewer is reviewer
        if os_sandbox:
            assert params.permissions == (
                ":danger-full-access"
                if sandbox is Sandbox.full_access
                else "octomate-workspace"
            )
            assert params.sandbox_policy is None
        else:
            assert params.permissions is None
            assert params.sandbox_policy is not None
            assert params.sandbox_policy.model_dump(mode="json", by_alias=True) == {
                "type": "externalSandbox",
                "networkAccess": "enabled",
            }
        assert params.cwd == "/workspace"


@pytest.mark.parametrize("text", ["describe the attachment", ""])
async def test_inline_image_reaches_codex_sdk(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    reset_fake_codex(text_script("done"))
    tentacle = _tentacle(FakeConversationManager())
    image = BinaryContent(data=b"image", media_type="image/png")
    async with (
        tentacle,
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
    ):
        result = await tentacle.run(
            [text, image] if text else [image],
            conversation_address=KEY,
            invocation=invocation,
        )
    assert result.output == "done"
    expected: list[InputItem] = [TextInput(text)] if text else []
    expected.append(ImageInput(image.data_uri))
    assert FakeCodex.turn_calls[0].prompt == expected
