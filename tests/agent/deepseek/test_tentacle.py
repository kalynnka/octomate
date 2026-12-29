"""`DeepseekTentacle` drives one fake `/api` gateway: the process and client are
monkeypatched fakes, the mux stream is an in-memory queue the fake feeds when
`session/prompt` (or `respond`) is called — mirroring the real gateway, where
prompting is what makes a turn's events flow."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import ClassVar, Literal, cast
from unittest.mock import AsyncMock

import anyio
import pytest
from logfire.testing import TestExporter
from octomate_protocol.deepseek import (
    ErrResult,
    OkResult,
    RpcError,
    RpcResult,
)
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags, use_span
from pydantic import UUID7, HttpUrl, SecretStr, ValidationError
from pydantic_ai import AgentRunResultEvent, BinaryContent
from pydantic_ai.exceptions import AgentRunError
from pydantic_ai.messages import ModelMessage, PartStartEvent, TextPart, ToolCallPart
from pydantic_ai.providers.deepseek import DeepSeekProvider
from pydantic_ai.tools import DeferredToolRequests
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import ChannelConfig, OctomateConfig
from octomate.config.agents import DeepseekConfig
from octomate.database import async_session
from octomate.events import ActionBatchEvent, RunReadyEvent
from octomate.habitat.sbx import SbxHabitat
from octomate.managers.deferred import DeferredActionManager
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.deferred import (
    ApprovalRequest,
    DeferredApproval,
    DeferredQuestion,
)
from octomate.schemas.events import MessageEvent
from octomate.schemas.runs import AgentRun
from octomate.schemas.segments import TextSegment
from octomate.schemas.volumes.storage import HostDirectory
from octomate.signals import DeferredActionBatchResponse, DrivenAwakeSignal
from octomate.tentacles.stream import ReactStreamEvent
from octomate.types.json import JsonObject, JsonValue
from tentacles.deepseek import DeepseekTentacle
from tentacles.deepseek import base as deepseek_base
from tentacles.deepseek import ink as deepseek_ink
from tentacles.deepseek.client import DeepseekApiClient
from tentacles.deepseek.ink import DeepseekConnection
from tentacles.deepseek.schema import DeepseekMcpConnection
from tentacles.deepseek.wire import (
    ApprovalRequestedFrame,
    MuxFrame,
    QuestionRequestedFrame,
    RpcReceipt,
    SessionEventFrame,
    StreamErrorFrame,
)
from tests.support.channels import MainOnlyChannelTentacle
from tests.support.invocations import invocation_for
from tests.support.managers import (
    FakeConversation,
    FakeConversationManager,
    FakePresentedBatch,
    RecordingSuspender,
    host_with_conversations,
)
from tests.support.nerve import interrupt_and_wait, kick_and_wait
from tests.support.users import a_user, an_owned_profile, auth_config

KEY = ChannelAddress(
    channel_tentacle_id="im", chat_type="dm", chat_id="alice", user_id="alice"
)

_THREAD = uuid7()

TurnEntry = (
    JsonObject | ApprovalRequestedFrame | QuestionRequestedFrame | StreamErrorFrame
)


def session_event(session_id: str, event: JsonObject) -> SessionEventFrame:
    return SessionEventFrame.model_validate(
        {"type": "session/event", "sessionId": session_id, "event": event}
    )


def turn_events(text: str = "done") -> list[TurnEntry]:
    return [
        {"type": "turn/start", "seq": 1, "time": 1.0, "data": {"turn": 1}},
        {
            "type": "assistant/chunk",
            "seq": 2,
            "time": 1.0,
            "data": {"chunk": {"type": "text-delta", "text": text}},
        },
        {
            "type": "assistant/message",
            "seq": 3,
            "time": 1.0,
            "data": {"message": {"content": [{"type": "text", "text": text}]}},
        },
        {
            "type": "turn/end",
            "seq": 4,
            "time": 1.0,
            "data": {"turn": 1, "reason": {"kind": "completed"}},
        },
    ]


class FakeSocket:
    async def close(self) -> None:
        return None


class FakeDeepseekProcess:
    started: ClassVar[list[FakeDeepseekProcess]] = []
    stopped: ClassVar[int] = 0
    launch_token: ClassVar[SecretStr | None] = None
    # Model an occupied port: startup fails while another runtime keeps serving.
    fail_start: ClassVar[bool] = False

    def __init__(
        self,
        *,
        executable: str,
        port: int,
        extra_args: list[str],
        dsh_home: Path,
        ready_timeout: float,
        browser_url: HttpUrl | None,
        settings_home: Path | None = None,
        habitat: SbxHabitat | None = None,
        cwd: str | None = None,
        additional_dirs: tuple[str, ...] = (),
        tmp_dir: PurePosixPath | None = None,
        env: dict[str, str] | None = None,
        provider: DeepSeekProvider | None = None,
        mcp: DeepseekMcpConnection | None = None,
    ) -> None:
        self.executable = executable
        self.port = port
        self.extra_args = extra_args
        self.dsh_home = dsh_home
        self.ready_timeout = ready_timeout
        self.browser_url = browser_url
        self.cwd = cwd
        self.additional_dirs = additional_dirs
        self.tmp_dir = tmp_dir
        self.provider = provider
        self.mcp = mcp

    async def start(self) -> HttpUrl:
        FakeDeepseekProcess.started.append(self)
        FakeDeepseekApi.serving.add(f"http://127.0.0.1:{self.port}")
        if FakeDeepseekProcess.fail_start:
            raise RuntimeError("dsh web exited before reporting a URL (code 1)")
        return HttpUrl(f"http://127.0.0.1:{self.port}")

    async def stop(self) -> None:
        FakeDeepseekProcess.stopped += 1


class FakeDeepseekApi:
    """Scripted `/api` carrier. `serving` holds the base URLs where a dsh
    answers `settings/describe` — empty until a fake process starts one.
    `turn_script` frames flow when `session/prompt` is called; `after_respond`
    frames flow when `respond` is — how the real
    gateway behaves around a blocking approval."""

    serving: ClassVar[set[str]] = set()
    results: ClassVar[dict[str, RpcResult]] = {}
    calls: ClassVar[list[tuple[str, JsonValue]]] = []
    responds: ClassVar[list[tuple[str, RpcResult | None]]] = []
    turn_script: ClassVar[list[TurnEntry]] = []
    after_respond: ClassVar[list[TurnEntry]] = []
    routes: ClassVar[dict[str, FakeDeepseekApi]] = {}
    outbox: asyncio.Queue[tuple[str, MuxFrame]]
    last_session: ClassVar[str | None] = None
    frame_serial: ClassVar[int] = 0
    tokens: ClassVar[list[SecretStr]] = []
    provider_urls: ClassVar[dict[str, HttpUrl]] = {}

    def __init__(self, base_url: HttpUrl, http_client: object) -> None:
        self.base_url = base_url
        self.http_client = http_client
        self.outbox = asyncio.Queue()

    async def __aenter__(self) -> FakeDeepseekApi:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def answering(self, *, discover_providers: bool = False) -> bool:
        return not isinstance(await self.call("settings/describe", {}), ErrResult)

    async def authenticate(self, token: SecretStr) -> None:
        self.tokens.append(token)

    @classmethod
    def reset(cls, turn_script: list[TurnEntry] | None = None) -> None:
        cls.serving = set()
        cls.results = {
            "settings/describe": OkResult(
                value={"provider": "deepseek-official", "model": "deepseek-v4-pro"}
            ),
            "models/catalog": OkResult(
                value={
                    "default": {
                        "provider": "deepseek-official",
                        "model": "deepseek-v4-pro",
                    },
                    "groups": [
                        {
                            "id": "deepseek-official",
                            "name": "DeepSeek",
                            "models": [
                                {
                                    "id": model,
                                    "name": model,
                                    "reasoning": {
                                        "efforts": [
                                            {"id": "off"},
                                            {"id": "high"},
                                            {"id": "max"},
                                        ]
                                    },
                                }
                                for model in ("deepseek-v4-flash", "deepseek-v4-pro")
                            ],
                        }
                    ],
                    "failures": [],
                }
            ),
            "permissionPresets/catalog": OkResult(
                value={
                    "defaultPreset": "workspace-write",
                    "options": [
                        {"value": "workspace-write", "name": "Workspace"},
                        {"value": "danger-full-access", "name": "Full access"},
                    ],
                }
            ),
            "session/create": OkResult(value={"sessionId": "sess-1"}),
            "session/projections": OkResult(value={"values": {}}),
            "session/selectModel": OkResult(value={"selected": {}}),
            "session/prompt": OkResult(value={"accepted": True}),
            "session/cancel": OkResult(value={"accepted": True}),
            "commands/execute": OkResult(
                value={"commandId": "cmd-1", "result": {"kind": "success"}}
            ),
        }
        cls.calls = []
        cls.responds = []
        cls.turn_script = turn_script or []
        cls.after_respond = []
        cls.routes = {}
        cls.last_session = None
        cls.frame_serial = 0
        cls.tokens = []

    @classmethod
    def push(cls, session_id: str, entries: list[TurnEntry]) -> None:
        outbox = cls.routes[session_id].outbox
        for entry in entries:
            cls.frame_serial += 1
            rpc_id = f"rpc-{cls.frame_serial}"
            if isinstance(entry, dict):
                outbox.put_nowait((rpc_id, session_event(session_id, entry)))
            else:
                outbox.put_nowait((rpc_id, entry))

    async def call(self, method: str, payload: JsonValue) -> RpcResult:
        FakeDeepseekApi.calls.append((method, payload))
        if (
            method == "settings/describe"
            and str(self.base_url).rstrip("/") not in FakeDeepseekApi.serving
        ):
            return ErrResult(
                error=RpcError(code="internal", message=f"nothing at {self.base_url}")
            )
        if method == "session/prompt" and isinstance(payload, dict):
            session_id = cast(str, payload["sessionId"])
            FakeDeepseekApi.routes[session_id] = self
            FakeDeepseekApi.last_session = session_id
            FakeDeepseekApi.push(session_id, FakeDeepseekApi.turn_script)
        return FakeDeepseekApi.results[method]

    async def remote(self, endpoint: str, args: JsonObject) -> RpcResult:
        return await self.call(
            endpoint, args["request"] if "request" in args else {"args": args}
        )

    async def respond(self, rpc_id: str, result: RpcResult | None) -> RpcReceipt:
        FakeDeepseekApi.responds.append((rpc_id, result))
        if FakeDeepseekApi.after_respond and FakeDeepseekApi.last_session is not None:
            FakeDeepseekApi.push(
                FakeDeepseekApi.last_session, FakeDeepseekApi.after_respond
            )
            FakeDeepseekApi.after_respond = []
        return RpcReceipt(accepted=True)

    async def follow(self, socket: FakeSocket, session_id: str) -> None:
        FakeDeepseekApi.routes[session_id] = self

    async def unfollow(self, socket: FakeSocket, session_id: str) -> None:
        return None

    async def open_mux(self) -> FakeSocket:
        return FakeSocket()

    async def mux_frames(self, socket: object) -> AsyncIterator[tuple[str, MuxFrame]]:
        while True:
            yield await self.outbox.get()


def calls_of(method: str) -> list[JsonValue]:
    return [payload for name, payload in FakeDeepseekApi.calls if name == method]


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


def patch_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deepseek_ink, "DeepseekProcess", FakeDeepseekProcess)
    monkeypatch.setattr(deepseek_ink, "DeepseekApiClient", FakeDeepseekApi)
    FakeDeepseekProcess.started = []
    FakeDeepseekProcess.stopped = 0
    FakeDeepseekProcess.fail_start = False
    FakeDeepseekProcess.launch_token = None


def _tentacle(
    conversations: FakeConversationManager,
    *,
    config: DeepseekConfig | None = None,
    octomate: Octomate | None = None,
) -> DeepseekTentacle:
    host = octomate or host_with_conversations(conversations=conversations)
    return DeepseekTentacle(host, config=config or DeepseekConfig(), deps=host.managers)


def bridge_context(
    conversation: FakeConversation,
    suspender: RecordingSuspender,
    *,
    interactive: bool = True,
) -> deepseek_base.DeepseekBridgeContext:
    return deepseek_base.DeepseekBridgeContext(
        conversation=cast(deepseek_base.Conversation, conversation),
        session_allowed=set(conversation.allowed_tools),
        interactive=interactive,
        suspender=suspender,
        frames=asyncio.Queue(),
    )


async def wait_for_pending(
    tentacle: DeepseekTentacle, suspender: RecordingSuspender
) -> UUID7:
    await asyncio.wait_for(suspender.put_up.wait(), timeout=5)
    return next(iter(tentacle.pendings))


@pytest.mark.parametrize("gateway", [False, True])
async def test_driven_mcp_binds_the_current_owner_and_conversation(
    monkeypatch: pytest.MonkeyPatch, in_memory_engine: AsyncEngine, gateway: bool
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(turn_events("done"))
    host = Octomate(config=OctomateConfig(auth=auth_config()))
    owner = await a_user("alice")
    thread = await host.threads.enter(KEY, owner_id=owner.id)
    agent = DeepseekTentacle(
        host, config=DeepseekConfig(gateway=gateway), deps=host.managers
    )
    async with agent:
        async with invocation_for(
            agent, conversation_address=KEY, thread_id=thread.id, owner_id=owner.id
        ) as invocation:
            result = await agent.run(
                "work", conversation_address=KEY, invocation=invocation
            )
            assert result.output == "done"
            core, driven = FakeDeepseekProcess.started
            assert core.mcp is None
            if not gateway:
                assert driven.mcp is None
                return
            assert driven.mcp is not None
            assert driven.mcp.bearer is not None
            assert driven.mcp.conversation_id == invocation.conversation.id
            assert driven.mcp.url == f"{invocation.habitat.core_url}/mcp"
            assert (
                await host.bearers.owner(
                    driven.mcp.bearer.get_secret_value(), scope="mcp"
                )
                == owner.username
            )


def interaction_octomate(
    deferred_actions: RecordingDeferredActions,
    conversations: FakeConversationManager | None = None,
) -> Octomate:
    octomate = host_with_conversations(
        conversations=conversations or FakeConversationManager()
    )
    octomate.deferred_actions = cast(DeferredActionManager, deferred_actions)
    return octomate


async def test_cancelled_deepseek_approval_expires_its_cards() -> None:
    approval = DeferredApproval(
        tool_name="shell", tool_call_id="edit", args=ApprovalRequest(tool_name="shell")
    )
    suspender = RecordingSuspender(
        agent_tentacle_id="deepseek", batch=FakePresentedBatch(approvals=[approval])
    )
    manager = RecordingDeferredActions(batch=suspender.batch)
    octomate = interaction_octomate(manager)
    tentacle = _tentacle(FakeConversationManager(), octomate=octomate)
    context = bridge_context(FakeConversation(thread_id=_THREAD), suspender)
    task = asyncio.create_task(
        tentacle.await_human(
            DeferredToolRequests(approvals=[ToolCallPart("shell", {}, "edit")]),
            suspender=context.suspender,
            sink=context.frames,
            approval_timeout=tentacle.config.approval_timeout,
        )
    )
    batch_id = await wait_for_pending(tentacle, suspender)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert manager.marked == [(batch_id, "expired")]
    assert not tentacle.pendings


@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("chat_type", ["dm", "thread"])
async def test_driven_names_are_persisted_and_revised(
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
    resumed: bool,
    chat_type: Literal["dm", "thread"],
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(turn_events())
    octomate = Octomate()
    owner = await a_user("alice")
    address = replace(
        KEY,
        chat_type=chat_type,
        channel_thread_id="task" if chat_type == "thread" else None,
    )
    thread_id = (await octomate.threads.enter(address, owner_id=owner.id)).id
    conversation = await octomate.conversations.ensure(
        thread_id, agent_tentacle_id="deepseek"
    )
    session_id = "prior-session" if resumed else "sess-1"
    if resumed:
        async with async_session() as session:
            stored = await session.get(Conversation, conversation.id)
            assert stored is not None
            stored.external_id = session_id
            await session.commit()
    tentacle = DeepseekTentacle(
        octomate, config=DeepseekConfig(), deps=octomate.managers
    )
    names = [None, "", "  ", " First name ", "修复会话名称", "修复会话名称", None, " "]
    expected = None
    async with tentacle:
        for name in names:
            FakeDeepseekApi.results["session/projections"] = OkResult(
                value={"kind": "sequenced", "asOfSeq": 5, "values": {"title": name}}
            )
            async with invocation_for(
                tentacle,
                conversation_address=address,
                thread_id=thread_id,
                owner_id=owner.id,
            ) as invocation:
                if resumed:
                    monkeypatch.setattr(
                        octomate.conversations,
                        "latest_cwd",
                        AsyncMock(return_value=invocation.workspace.storage.path),
                    )
                result = await tentacle.run(
                    "work", conversation_address=address, invocation=invocation
                )
            assert result.output == "done"
            if name and name.strip():
                expected = name.strip()
            stored = await octomate.conversations.get(conversation.id, with_runs=False)
            thread = await octomate.threads.get(thread_id, with_messages=False)
            assert thread is not None
            assert stored.name == expected
            assert thread.title == (expected if chat_type == "thread" else None)
    assert calls_of("session/projections") == [{"sessionId": session_id}] * len(names)
    assert len(calls_of("session/create")) == (0 if resumed else 1)


async def test_driven_child_name_does_not_rename_parent_thread(
    monkeypatch: pytest.MonkeyPatch, in_memory_engine: AsyncEngine
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(turn_events())
    FakeDeepseekApi.results["session/projections"] = OkResult(
        value={"values": {"title": "Child work"}}
    )
    octomate = Octomate()
    owner = await a_user("alice")
    address = replace(KEY, chat_type="thread", channel_thread_id="task")
    thread_id = (await octomate.threads.enter(address, owner_id=owner.id)).id
    thread = await octomate.threads.get(thread_id, with_messages=False)
    assert thread is not None
    await octomate.threads.rename(thread, "Parent work")
    parent = await octomate.conversations.ensure(
        thread_id, agent_tentacle_id="deepseek"
    )
    await octomate.conversations.set_name(parent, "Parent work")
    child = await octomate.conversations.ensure(
        thread_id,
        agent_tentacle_id="deepseek",
        subagent_id="child",
        parent_conversation_id=parent.id,
    )
    tentacle = DeepseekTentacle(
        octomate, config=DeepseekConfig(), deps=octomate.managers
    )
    async with (
        tentacle,
        invocation_for(
            tentacle,
            conversation_address=address,
            thread_id=thread_id,
            conversation_id=child.id,
            owner_id=owner.id,
        ) as invocation,
    ):
        await tentacle.run(
            "work",
            conversation_address=address,
            invocation=invocation,
        )
    assert (
        await octomate.conversations.get(child.id, with_runs=False)
    ).name == "Child work"
    assert (
        await octomate.conversations.get(parent.id, with_runs=False)
    ).name == "Parent work"
    thread = await octomate.threads.get(thread_id, with_messages=False)
    assert thread is not None
    assert thread.title == "Parent work"


@pytest.mark.parametrize(
    "lookup",
    [
        ErrResult(error=RpcError(code="internal", message="lookup failed")),
        OkResult(value={"values": {"title": 42}}),
        OkResult(value=None),
    ],
)
async def test_driven_name_lookup_failure_or_missing_session_keeps_result(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    lookup: RpcResult,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(turn_events())
    FakeDeepseekApi.results["session/projections"] = lookup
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
    if isinstance(lookup, ErrResult) or lookup.value is not None:
        assert "dsh session name lookup failed for sess-1" in caplog.text


@pytest.mark.parametrize("instrument", [False, True])
@pytest.mark.parametrize("saved_effort", [False, True])
async def test_run_stream_events_creates_session_proxies_events_and_persists(
    monkeypatch: pytest.MonkeyPatch,
    instrument: bool,
    saved_effort: bool,
    span_exporter: TestExporter,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(turn_events("done"))
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations, config=DeepseekConfig(instrument=instrument))
    conversation = await conversations.ensure(_THREAD, agent_tentacle_id=tentacle.id)
    conversation.effort = "max" if saved_effort else None

    events = []
    with use_span(NonRecordingSpan(SpanContext(91, 92, False, TraceFlags(1)))):
        async with (
            tentacle,
            invocation_for(
                tentacle,
                conversation_address=KEY,
                thread_id=_THREAD,
                model="deepseek-v4-pro",
                effort=None if saved_effort else "max",
            ) as invocation,
            tentacle.run_stream_events(
                "fix it",
                conversation_address=KEY,
                invocation=invocation,
                run_name="react",
            ) as stream,
        ):
            async for event in stream:
                events.append(event)

    assert isinstance(events[0], RunReadyEvent)
    assert sum(isinstance(event, RunReadyEvent) for event in events) == 1
    assert any(isinstance(event, PartStartEvent) for event in events)
    assert isinstance(events[-1], AgentRunResultEvent)
    assert events[-1].result.output == "done"
    records = [
        span
        for span in span_exporter.exported_spans
        if span.attributes and "event_type" in span.attributes
    ]
    assert [span.attributes["event_type"] for span in records if span.attributes] == (
        ["turn/start", "assistant/message", "turn/end"] if instrument else []
    )
    [driving_span] = [
        span
        for span in span_exporter.exported_spans
        if span.name.startswith("DeepseekTentacle ")
        and span.attributes
        and span.attributes.get("logfire.span_type") == "span"
    ]
    assert driving_span.context is not None
    assert driving_span.context.trace_id == 91
    [invocation_span] = [
        span
        for span in span_exporter.exported_spans
        if span.name == "habitat.invoke"
        and span.attributes
        and span.attributes.get("logfire.span_type") == "span"
    ]
    assert invocation_span.context is not None
    assert invocation_span.context.trace_id == 91
    assert invocation_span.parent is not None
    assert invocation_span.parent.span_id == 92
    assert driving_span.parent == invocation_span.context
    for record in records:
        assert record.context is not None
        assert record.context.trace_id == 91
        assert record.parent == driving_span.context

    [create_payload] = calls_of("session/create")
    # A thread in no project runs in a workspace forked for the run, not at the
    # configured `cwd` — which defaults to `"."`, Octomate's own directory.
    assert create_payload == {
        "cwd": str(
            (await tentacle.octomate.workspaces.resolve(_THREAD, None, None)).path
        )
    }
    [select_payload] = calls_of("session/selectModel")
    assert select_payload == {
        "sessionId": "sess-1",
        "provider": "deepseek-official",
        "model": "deepseek-v4-pro",
        "reasoningEffort": "max",
    }
    [permission_payload] = calls_of("commands/execute")
    assert permission_payload == {
        "args": {
            "agentId": "sess-1",
            "line": "/permission workspace-write",
            "submittedAttachments": [],
        }
    }
    [prompt_payload] = calls_of("session/prompt")
    assert isinstance(prompt_payload, dict)
    assert uuid.UUID(str(prompt_payload.pop("requestId")))
    assert prompt_payload == {
        "sessionId": "sess-1",
        "mode": "queue",
        "content": [{"type": "text", "text": "fix it"}],
    }

    [recorded] = conversations.runs
    fake, _label, messages = recorded
    assert fake.external_id == "sess-1"
    assert fake.agent_tentacle_id == "deepseek"
    assert fake.runs[-1].native_session_id == "sess-1"
    assert fake.runs[-1].native_turn_id == "sess-1:1"
    assert messages


async def test_run_reuses_the_stored_session_and_skips_create(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(turn_events("again"))
    conversations = FakeConversationManager()
    conversations.store[(_THREAD, "deepseek", "")] = FakeConversation(
        agent_tentacle_id="deepseek", thread_id=_THREAD, external_id="sess-old"
    )
    tentacle = _tentacle(conversations)

    async with (
        tentacle,
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
    ):
        monkeypatch.setattr(
            conversations,
            "latest_cwd",
            AsyncMock(return_value=invocation.workspace.storage.path),
        )
        result = await tentacle.run(
            "more", conversation_address=KEY, invocation=invocation
        )

    assert result.output == "again"
    assert not calls_of("session/create")
    [prompt_payload] = calls_of("session/prompt")
    assert isinstance(prompt_payload, dict)
    assert prompt_payload["sessionId"] == "sess-old"


async def test_agent_preset_and_the_chat_cwd_reach_session_create(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(turn_events())
    tentacle = _tentacle(
        FakeConversationManager(),
        config=DeepseekConfig(agent_preset="octopus"),
    )

    async with (
        tentacle,
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
    ):
        await tentacle.run("go", conversation_address=KEY, invocation=invocation)

    [create_payload] = calls_of("session/create")
    assert create_payload == {
        "cwd": str(
            (await tentacle.octomate.workspaces.resolve(_THREAD, None, None)).path
        ),
        "agentPreset": "octopus",
    }
    # And the run is what ends it: a thread in no project keeps nothing.
    assert not (
        await tentacle.octomate.workspaces.resolve(_THREAD, None, None)
    ).path.exists()


async def test_without_a_model_or_permission_default_the_session_is_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    script = turn_events()
    message_data: JsonObject = {
        "message": {
            "content": [{"type": "text", "text": "done"}],
            "source": {
                "kind": "model",
                "provider": "deepseek-official",
                "model": "deepseek-v4-flash",
            },
        }
    }
    message = script[2]
    assert isinstance(message, dict)
    message["data"] = message_data
    FakeDeepseekApi.reset(script)
    FakeDeepseekApi.results["permissionPresets/catalog"] = OkResult(
        value={"options": [{"value": "workspace-write", "name": "Workspace"}]}
    )
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations)

    async with (
        tentacle,
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
    ):
        await tentacle.run("go", conversation_address=KEY, invocation=invocation)

    assert not calls_of("session/selectModel")
    assert not calls_of("commands/execute")
    [run] = conversations.store[(_THREAD, "deepseek", "")].runs
    assert run.model_name == "deepseek-v4-flash"
    assert run.permission_mode is None


@pytest.mark.parametrize("mode", ["danger-full-access", "audit-only"])
async def test_the_conversations_posture_overrides_the_configured_one(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    patch_gateway(monkeypatch)
    script = turn_events()
    message_data: JsonObject = {
        "message": {
            "content": [{"type": "text", "text": "done"}],
            "source": {
                "kind": "model",
                "provider": "deepseek-official",
                "model": "deepseek-v4-flash",
            },
        }
    }
    message = script[2]
    assert isinstance(message, dict)
    message["data"] = message_data
    FakeDeepseekApi.reset(script)
    FakeDeepseekApi.results["permissionPresets/catalog"] = OkResult(
        value={
            "options": [
                {"value": "workspace-write", "name": "Workspace"},
                {"value": mode, "name": "Custom mode"},
            ]
        }
    )
    conversations = FakeConversationManager()
    conversations.store[(_THREAD, "deepseek", "")] = FakeConversation(
        agent_tentacle_id="deepseek", thread_id=_THREAD, permission_mode=mode
    )
    tentacle = _tentacle(conversations)

    async with (
        tentacle,
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
    ):
        await tentacle.run("go", conversation_address=KEY, invocation=invocation)

    [permission_payload] = calls_of("commands/execute")
    assert isinstance(permission_payload, dict)
    assert permission_payload["args"] == {
        "agentId": "sess-1",
        "line": f"/permission {mode}",
        "submittedAttachments": [],
    }
    [run] = conversations.store[(_THREAD, "deepseek", "")].runs
    assert run.model_name == "deepseek-v4-flash"
    assert run.permission_mode == mode


async def test_an_unavailable_posture_fails_before_prompting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(turn_events())
    conversations = FakeConversationManager()
    conversations.store[(_THREAD, "deepseek", "")] = FakeConversation(
        agent_tentacle_id="deepseek",
        thread_id=_THREAD,
        permission_mode="bypassPermissions",
    )
    tentacle = _tentacle(conversations)
    async with tentacle:
        with pytest.raises(ValueError, match="not one of deepseek's modes"):
            async with invocation_for(
                tentacle, conversation_address=KEY, thread_id=_THREAD
            ) as invocation:
                await tentacle.run(
                    "go", conversation_address=KEY, invocation=invocation
                )
    assert not calls_of("commands/execute")
    assert not calls_of("session/prompt")


async def test_instructions_frame_the_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(turn_events())
    tentacle = _tentacle(FakeConversationManager())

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
            instructions="You are an accomplice.",
        )

    [prompt_payload] = calls_of("session/prompt")
    assert isinstance(prompt_payload, dict)
    # Marked, because dsh has no instructions channel and everything else in the
    # prompt is what somebody said — the brief stays the body.
    assert prompt_payload["content"] == [
        {
            "type": "text",
            "text": (
                "<instructions>\nYou are an accomplice.\n</instructions>"
                "\n\nwork the brief"
            ),
        }
    ]


async def test_output_type_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(turn_events())
    tentacle = _tentacle(FakeConversationManager())

    async with tentacle:
        with pytest.raises(ValueError, match="structured output"):
            async with invocation_for(
                tentacle, conversation_address=KEY, thread_id=_THREAD
            ) as invocation:
                await tentacle.run(
                    "shape this",
                    conversation_address=KEY,
                    invocation=invocation,
                    output_type=dict[str, str],
                )


async def test_slash_text_is_a_normal_prompt_on_the_remote_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(turn_events("normal model response"))
    tentacle = _tentacle(FakeConversationManager())
    async with (
        tentacle,
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
    ):
        result = await tentacle.run(
            "/permission workspace-write",
            conversation_address=KEY,
            invocation=invocation,
        )
    assert result.output == "normal model response"
    assert not calls_of("session/cancel")


async def test_a_refused_rpc_becomes_the_runs_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(turn_events())
    FakeDeepseekApi.results["session/create"] = ErrResult(
        error=RpcError(code="internal", message="no adapters")
    )
    tentacle = _tentacle(FakeConversationManager())

    async with tentacle:
        with pytest.raises(AgentRunError, match="no adapters"):
            async with invocation_for(
                tentacle, conversation_address=KEY, thread_id=_THREAD
            ) as invocation:
                await tentacle.run(
                    "go", conversation_address=KEY, invocation=invocation
                )


async def test_an_unknown_preset_is_refused_not_run_under(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(turn_events())
    FakeDeepseekApi.results["commands/execute"] = OkResult(
        value={
            "commandId": "cmd-1",
            "result": {"kind": "error", "text": "unknown preset"},
        }
    )
    tentacle = _tentacle(FakeConversationManager())

    async with tentacle:
        with pytest.raises(AgentRunError, match="unknown preset"):
            async with invocation_for(
                tentacle, conversation_address=KEY, thread_id=_THREAD
            ) as invocation:
                await tentacle.run(
                    "go", conversation_address=KEY, invocation=invocation
                )
    assert not calls_of("session/prompt")


@pytest.mark.parametrize("unmatched", [True, False])
async def test_permission_command_must_match_and_return_a_complete_outcome(
    monkeypatch: pytest.MonkeyPatch, unmatched: bool
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(turn_events())
    FakeDeepseekApi.results["commands/execute"] = OkResult(
        value=None if unmatched else {"commandId": "cmd-1"}
    )
    tentacle = _tentacle(FakeConversationManager())
    async with tentacle:
        with pytest.raises(AgentRunError if unmatched else ValidationError):
            async with invocation_for(
                tentacle, conversation_address=KEY, thread_id=_THREAD
            ) as invocation:
                await tentacle.run(
                    "go", conversation_address=KEY, invocation=invocation
                )
    assert not calls_of("session/prompt")


async def test_a_mid_turn_stream_error_persists_cancels_and_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(
        [
            {"type": "turn/start", "seq": 1, "time": 1.0, "data": {"turn": 1}},
            {
                "type": "assistant/chunk",
                "seq": 2,
                "time": 1.0,
                "data": {"chunk": {"type": "text-delta", "text": "part"}},
            },
            StreamErrorFrame(
                type="stream/error",
                error=RpcError(code="internal", message="socket died"),
            ),
        ]
    )
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations)

    async with tentacle:
        with pytest.raises(AgentRunError, match="socket died"):
            async with invocation_for(
                tentacle, conversation_address=KEY, thread_id=_THREAD
            ) as invocation:
                await tentacle.run(
                    "go", conversation_address=KEY, invocation=invocation
                )

    # The partial turn persisted before the raise, and dsh's live turn was told
    # to stop burning.
    [recorded] = conversations.runs
    _fake, _label, messages = recorded
    assert messages
    [cancel_payload] = calls_of("session/cancel")
    assert cancel_payload == {"sessionId": "sess-1"}


@pytest.mark.parametrize("cancel_fails", [False, True])
async def test_driving_covers_runtime_cleanup_before_persistence_and_workspace_exit(
    monkeypatch: pytest.MonkeyPatch, cancel_fails: bool
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(
        [
            {"type": "turn/start", "seq": 1, "time": 1.0, "data": {"turn": 1}},
            StreamErrorFrame(
                type="stream/error",
                error=RpcError(code="internal", message="socket died"),
            ),
        ]
    )
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations)
    tentacle.octomate.connect(tentacle)
    original_call = FakeDeepseekApi.call
    original_claim = HostDirectory.claim
    original_discard = HostDirectory.discard
    original_record = conversations.record_agent_run
    observed: list[str] = []

    async def claim(
        workspace: HostDirectory, *, ephemeral: bool, existing_only: bool = False
    ) -> None:
        assert tentacle.driven_sessions == {}
        observed.append("workspace.enter")
        await original_claim(
            workspace, ephemeral=ephemeral, existing_only=existing_only
        )

    async def discard(workspace: HostDirectory, *, ephemeral: bool) -> None:
        assert tentacle.driven_sessions == {}
        observed.append("workspace.exit")
        await original_discard(workspace, ephemeral=ephemeral)

    async def record(
        conversation: Conversation,
        *,
        run_id: str,
        messages: Sequence[ModelMessage],
        name: str | None,
        model_name: str | None,
        context_window: int | None,
        context_used: int | None,
        permission_mode: str | None,
        cwd: Path,
        external_id: str,
        native_turn_id: str | None,
        parent_run_id: str | None,
        parent_tool_call_id: str | None,
    ) -> None:
        assert tentacle.driven_sessions == {}
        observed.append("record")
        await original_record(
            conversation,
            run_id,
            messages,
            name=name,
            model_name=model_name,
            context_window=context_window,
            context_used=context_used,
            permission_mode=permission_mode,
            cwd=cwd,
            external_id=external_id,
            native_turn_id=native_turn_id,
            parent_run_id=parent_run_id,
            parent_tool_call_id=parent_tool_call_id,
        )

    async def call(
        client: FakeDeepseekApi, method: str, payload: JsonValue
    ) -> RpcResult:
        if method == "session/create":
            assert tentacle.driven_sessions == {}
            observed.append(method)
        if method in {"session/prompt", "session/cancel"}:
            assert isinstance(payload, dict)
            session_id = payload["sessionId"]
            assert isinstance(session_id, str)
            assert tentacle.driven_sessions == {session_id: 1}
            observed.append(method)
            if method == "session/cancel" and cancel_fails:
                raise RuntimeError("cancel failed")
        return await original_call(client, method, payload)

    monkeypatch.setattr(FakeDeepseekApi, "call", call)
    monkeypatch.setattr(HostDirectory, "claim", claim)
    monkeypatch.setattr(HostDirectory, "discard", discard)
    monkeypatch.setattr(conversations, "record_agent_run", record)
    async with tentacle:
        with pytest.raises(AgentRunError, match="socket died"):
            async with invocation_for(
                tentacle, conversation_address=KEY, thread_id=_THREAD
            ) as invocation:
                await tentacle.run(
                    "go", conversation_address=KEY, invocation=invocation
                )
        assert (await tentacle.ink.acquire()).subscribers == {}
        assert tentacle.bridge_contexts == {}
        assert tentacle.driven_sessions == {}

    assert observed == [
        "workspace.enter",
        "session/create",
        "session/prompt",
        "session/cancel",
        "record",
        "workspace.exit",
    ]


async def test_an_error_turn_raises_dshs_own_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(
        [
            {"type": "turn/start", "seq": 1, "time": 1.0, "data": {"turn": 1}},
            {
                "type": "turn/end",
                "seq": 2,
                "time": 1.0,
                "data": {
                    "turn": 1,
                    "reason": {"kind": "error", "error": {"message": "rate limited"}},
                },
            },
        ]
    )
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
                "go", conversation_address=KEY, invocation=invocation
            ) as stream,
        ):
            async for event in stream:
                if isinstance(event, PartStartEvent) and isinstance(
                    event.part, TextPart
                ):
                    replies.append(event.part.content)

    with pytest.raises(AgentRunError, match="rate limited"):
        await consume()

    assert conversations.runs
    assert replies == ["rate limited"]
    assert not calls_of("session/cancel")


async def test_an_approval_mid_run_bridges_to_a_card_and_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(
        [
            {"type": "turn/start", "seq": 1, "time": 1.0, "data": {"turn": 1}},
            ApprovalRequestedFrame(
                type="approval/requested",
                session_id="sess-1",
                approval_id="ap-1",
                tool_name="bash",
                reason="rm -rf outside the workspace",
            ),
        ]
    )
    FakeDeepseekApi.after_respond = turn_events("released")[1:]
    approval = DeferredApproval(
        tool_name="bash",
        tool_call_id="ap-1",
        args=ApprovalRequest(tool_name="bash"),
    )
    suspender = RecordingSuspender(
        agent_tentacle_id="deepseek", batch=FakePresentedBatch(approvals=[approval])
    )
    deferred_actions = RecordingDeferredActions(batch=suspender.batch)
    conversations = FakeConversationManager()
    octomate = interaction_octomate(deferred_actions, conversations)
    tentacle = _tentacle(conversations, octomate=octomate)
    octomate.connect(tentacle)

    async def drain() -> list[ReactStreamEvent[str]]:
        async with (
            invocation_for(
                tentacle, conversation_address=KEY, thread_id=_THREAD
            ) as invocation,
            tentacle.run_stream_events(
                "dangerous",
                conversation_address=KEY,
                invocation=invocation,
                deferred_suspender=suspender,
            ) as stream,
        ):
            return [event async for event in stream]

    async with tentacle:
        run = asyncio.ensure_future(drain())
        batch_id = await wait_for_pending(tentacle, suspender)
        await kick_and_wait(
            octomate,
            DeferredActionBatchResponse(
                batch_id=batch_id, approvals={approval.id: True}
            ),
        )
        events = await run

    [result] = [
        event.result for event in events if isinstance(event, AgentRunResultEvent)
    ]
    assert result.output == "released"
    assert len(suspender.paused) == 1
    # The batch rides the turn's own stream, for whoever draws the run to present.
    assert [
        event.batch_id for event in events if isinstance(event, ActionBatchEvent)
    ] == [str(suspender.batch.id)]
    [(rpc_id, response)] = FakeDeepseekApi.responds
    assert rpc_id == "rpc-2"
    assert isinstance(response, OkResult)
    assert response.value == "allowed-once"


async def test_a_declined_approval_answers_rejected() -> None:
    FakeDeepseekApi.reset()
    connection = DeepseekConnection(
        cast(DeepseekApiClient, FakeDeepseekApi(HttpUrl("http://t"), None))
    )
    approval = DeferredApproval(
        tool_name="bash", tool_call_id="ap-1", args=ApprovalRequest(tool_name="bash")
    )
    suspender = RecordingSuspender(
        agent_tentacle_id="deepseek", batch=FakePresentedBatch(approvals=[approval])
    )
    deferred_actions = RecordingDeferredActions(batch=suspender.batch)
    octomate = interaction_octomate(deferred_actions)
    tentacle = _tentacle(FakeConversationManager(), octomate=octomate)
    octomate.connect(tentacle)
    conversation = FakeConversation(thread_id=_THREAD)
    tentacle.bridge_contexts["sess-1"] = bridge_context(conversation, suspender)
    frame = ApprovalRequestedFrame(
        type="approval/requested",
        session_id="sess-1",
        approval_id="ap-1",
        tool_name="bash",
    )

    task = asyncio.create_task(
        connection.respond(
            "rpc-9", frame, answer_interaction=tentacle.answer_interaction
        )
    )
    batch_id = await wait_for_pending(tentacle, suspender)
    await kick_and_wait(
        octomate,
        DeferredActionBatchResponse(batch_id=batch_id, approvals={approval.id: False}),
    )
    await task

    [(rpc_id, response)] = FakeDeepseekApi.responds
    assert rpc_id == "rpc-9"
    assert isinstance(response, OkResult)
    assert response.value == "rejected"


async def test_an_expired_approval_answers_cancelled() -> None:
    FakeDeepseekApi.reset()
    connection = DeepseekConnection(
        cast(DeepseekApiClient, FakeDeepseekApi(HttpUrl("http://t"), None))
    )
    approval = DeferredApproval(
        tool_name="bash", tool_call_id="ap-1", args=ApprovalRequest(tool_name="bash")
    )
    suspender = RecordingSuspender(
        agent_tentacle_id="deepseek", batch=FakePresentedBatch(approvals=[approval])
    )
    deferred_actions = RecordingDeferredActions(batch=suspender.batch)
    octomate = interaction_octomate(deferred_actions)
    tentacle = _tentacle(
        FakeConversationManager(),
        config=DeepseekConfig(approval_timeout=0.01),
        octomate=octomate,
    )
    octomate.connect(tentacle)
    tentacle.bridge_contexts["sess-1"] = bridge_context(
        FakeConversation(thread_id=_THREAD), suspender
    )
    frame = ApprovalRequestedFrame(
        type="approval/requested",
        session_id="sess-1",
        approval_id="ap-1",
        tool_name="bash",
    )

    await connection.respond(
        "rpc-9", frame, answer_interaction=tentacle.answer_interaction
    )

    [(rpc_id, response)] = FakeDeepseekApi.responds
    assert rpc_id == "rpc-9"
    assert isinstance(response, ErrResult)
    assert response.error.code == "cancelled"
    assert deferred_actions.marked


async def test_allow_session_short_circuits_the_next_approval() -> None:
    FakeDeepseekApi.reset()
    connection = DeepseekConnection(
        cast(DeepseekApiClient, FakeDeepseekApi(HttpUrl("http://t"), None))
    )
    approval = DeferredApproval(
        tool_name="bash", tool_call_id="ap-1", args=ApprovalRequest(tool_name="bash")
    )
    suspender = RecordingSuspender(
        agent_tentacle_id="deepseek", batch=FakePresentedBatch(approvals=[approval])
    )
    deferred_actions = RecordingDeferredActions(batch=suspender.batch)
    conversations = FakeConversationManager()
    octomate = interaction_octomate(deferred_actions, conversations)
    tentacle = _tentacle(conversations, octomate=octomate)
    octomate.connect(tentacle)
    conversation = FakeConversation(thread_id=_THREAD)
    tentacle.bridge_contexts["sess-1"] = bridge_context(conversation, suspender)
    frame = ApprovalRequestedFrame(
        type="approval/requested",
        session_id="sess-1",
        approval_id="ap-1",
        tool_name="bash",
    )

    task = asyncio.create_task(
        connection.respond(
            "rpc-1", frame, answer_interaction=tentacle.answer_interaction
        )
    )
    batch_id = await wait_for_pending(tentacle, suspender)
    await kick_and_wait(
        octomate,
        DeferredActionBatchResponse(
            batch_id=batch_id, approvals={approval.id: True}, allow_session=True
        ),
    )
    await task
    second = ApprovalRequestedFrame(
        type="approval/requested",
        session_id="sess-1",
        approval_id="ap-2",
        tool_name="bash",
    )
    await connection.respond(
        "rpc-2", second, answer_interaction=tentacle.answer_interaction
    )

    assert conversation.allowed_tools == ["bash"]
    assert len(suspender.paused) == 1
    outcomes = [
        response.value
        for _rpc, response in FakeDeepseekApi.responds
        if isinstance(response, OkResult)
    ]
    assert outcomes == ["allowed-once", "allowed-once"]


async def test_a_non_interactive_run_declines_without_a_card() -> None:
    FakeDeepseekApi.reset()
    connection = DeepseekConnection(
        cast(DeepseekApiClient, FakeDeepseekApi(HttpUrl("http://t"), None))
    )
    suspender = RecordingSuspender(agent_tentacle_id="deepseek")
    deferred_actions = RecordingDeferredActions(batch=suspender.batch)
    octomate = interaction_octomate(deferred_actions)
    tentacle = _tentacle(FakeConversationManager(), octomate=octomate)
    octomate.connect(tentacle)
    tentacle.bridge_contexts["sess-1"] = bridge_context(
        FakeConversation(thread_id=_THREAD), suspender, interactive=False
    )

    await connection.respond(
        "rpc-9",
        ApprovalRequestedFrame(
            type="approval/requested",
            session_id="sess-1",
            approval_id="ap-1",
            tool_name="bash",
        ),
        answer_interaction=tentacle.answer_interaction,
    )

    assert not suspender.paused
    [(_rpc, response)] = FakeDeepseekApi.responds
    assert isinstance(response, OkResult)
    assert response.value == "rejected"


async def test_a_request_nobody_drives_is_delegated_to_other_clients() -> None:
    FakeDeepseekApi.reset()
    connection = DeepseekConnection(
        cast(DeepseekApiClient, FakeDeepseekApi(HttpUrl("http://t"), None))
    )
    tentacle = _tentacle(FakeConversationManager())

    await connection.respond(
        "rpc-9",
        ApprovalRequestedFrame(
            type="approval/requested",
            session_id="sess-ghost",
            approval_id="ap-1",
            tool_name="bash",
        ),
        answer_interaction=tentacle.answer_interaction,
    )

    [(_rpc, response)] = FakeDeepseekApi.responds
    assert response is None


async def test_questions_map_labels_to_selected_and_text_to_custom() -> None:
    FakeDeepseekApi.reset()
    connection = DeepseekConnection(
        cast(DeepseekApiClient, FakeDeepseekApi(HttpUrl("http://t"), None))
    )
    first = DeferredQuestion(
        tool_name="deepseek_user_input",
        tool_call_id="ask-1",
        position=0,
        args={"question": "Which branch?"},
    )
    second = DeferredQuestion(
        tool_name="deepseek_user_input",
        tool_call_id="ask-1",
        position=1,
        args={"question": "Anything else?"},
    )
    suspender = RecordingSuspender(
        agent_tentacle_id="deepseek",
        batch=FakePresentedBatch(questions=[first, second]),
    )
    deferred_actions = RecordingDeferredActions(batch=suspender.batch)
    octomate = interaction_octomate(deferred_actions)
    tentacle = _tentacle(FakeConversationManager(), octomate=octomate)
    octomate.connect(tentacle)
    tentacle.bridge_contexts["sess-1"] = bridge_context(
        FakeConversation(thread_id=_THREAD), suspender
    )
    frame = QuestionRequestedFrame.model_validate(
        {
            "type": "question/requested",
            "sessionId": "sess-1",
            "questions": [
                {
                    "id": "q1",
                    "question": "Which branch?",
                    "options": [{"label": "main"}, {"label": "dev"}],
                },
                {"id": "q2", "question": "Anything else?"},
            ],
        }
    )

    task = asyncio.create_task(
        connection.respond(
            "rpc-9", frame, answer_interaction=tentacle.answer_interaction
        )
    )
    batch_id = await wait_for_pending(tentacle, suspender)
    await kick_and_wait(
        octomate,
        DeferredActionBatchResponse(
            batch_id=batch_id,
            answers={first.id: "main", second.id: "ship it"},
        ),
    )
    await task

    [(_rpc, response)] = FakeDeepseekApi.responds
    assert isinstance(response, OkResult)
    assert response.value == {
        "answers": [
            {"id": "q1", "selected": ["main"]},
            {"id": "q2", "selected": [], "custom": "ship it"},
        ],
    }
    [requests] = suspender.paused
    assert isinstance(requests, DeferredToolRequests)
    assert uuid.UUID(requests.calls[0].tool_call_id).version == 7


async def test_a_multi_select_answer_comes_back_as_its_picks() -> None:
    FakeDeepseekApi.reset()
    connection = DeepseekConnection(
        cast(DeepseekApiClient, FakeDeepseekApi(HttpUrl("http://t"), None))
    )
    question = DeferredQuestion(
        tool_name="deepseek_user_input",
        tool_call_id="ask-1",
        position=0,
        args={"question": "Which checks?", "multi_select": True},
    )
    suspender = RecordingSuspender(
        agent_tentacle_id="deepseek", batch=FakePresentedBatch(questions=[question])
    )
    octomate = interaction_octomate(RecordingDeferredActions(batch=suspender.batch))
    tentacle = _tentacle(FakeConversationManager(), octomate=octomate)
    octomate.connect(tentacle)
    tentacle.bridge_contexts["sess-1"] = bridge_context(
        FakeConversation(thread_id=_THREAD), suspender
    )
    frame = QuestionRequestedFrame.model_validate(
        {
            "type": "question/requested",
            "sessionId": "sess-1",
            "questions": [
                {
                    "id": "q1",
                    "question": "Which checks?",
                    "options": [
                        {"label": "lint"},
                        {"label": "types"},
                        {"label": "tests"},
                    ],
                    "multiSelect": True,
                },
            ],
        }
    )

    task = asyncio.create_task(
        connection.respond(
            "rpc-9", frame, answer_interaction=tentacle.answer_interaction
        )
    )
    batch_id = await wait_for_pending(tentacle, suspender)
    await kick_and_wait(
        octomate,
        DeferredActionBatchResponse(
            batch_id=batch_id, answers={question.id: ["lint", "tests"]}
        ),
    )
    await task

    [paused] = suspender.paused
    [asked] = paused.calls[0].args_as_dict()["questions"]
    assert asked["multi_select"] is True
    [(_rpc, response)] = FakeDeepseekApi.responds
    assert isinstance(response, OkResult)
    assert response.value == {"answers": [{"id": "q1", "selected": ["lint", "tests"]}]}


async def test_starts_its_own_runtime_beside_native_dsh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(turn_events("shared"))
    FakeDeepseekApi.serving.add("http://127.0.0.1:3080")
    tentacle = _tentacle(FakeConversationManager())

    async with tentacle:
        assert FakeDeepseekProcess.started
        connection = await tentacle.ink.acquire()
        assert connection.client.base_url == HttpUrl("http://127.0.0.1:3081")
        async with invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation:
            result = await tentacle.run(
                "go", conversation_address=KEY, invocation=invocation
            )

    assert result.output == "shared"
    assert len(FakeDeepseekProcess.started) == 1
    assert FakeDeepseekProcess.stopped == 1


async def test_nothing_serving_starts_a_dsh_on_the_configured_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset()
    tentacle = _tentacle(
        FakeConversationManager(),
        config=DeepseekConfig.model_validate(
            {
                "native": {"port": 4090},
                "browser_url": "https://dsh.example:8443",
            }
        ),
    )

    async with tentacle:
        pass

    [process] = FakeDeepseekProcess.started
    assert process.port == 4090
    assert process.browser_url == HttpUrl("https://dsh.example:8443")
    assert FakeDeepseekProcess.stopped == 1


async def test_authenticates_with_the_spawned_launch_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset()
    token = SecretStr("private-launch-token")
    FakeDeepseekProcess.launch_token = token
    tentacle = _tentacle(FakeConversationManager())

    async with tentacle:
        assert FakeDeepseekApi.tokens == [token]

    assert FakeDeepseekProcess.stopped == 1


async def test_authentication_failure_stops_the_started_harness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset()
    FakeDeepseekProcess.launch_token = SecretStr("rejected-token")

    async def reject(self: FakeDeepseekApi, token: SecretStr) -> None:
        raise RuntimeError("launch token rejected")

    monkeypatch.setattr(FakeDeepseekApi, "authenticate", reject)
    tentacle = _tentacle(FakeConversationManager())

    with pytest.raises(RuntimeError, match="launch token rejected"):
        await tentacle.__aenter__()

    assert FakeDeepseekProcess.stopped == 1


async def test_start_failure_never_attaches_to_another_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset()
    FakeDeepseekProcess.fail_start = True
    tentacle = _tentacle(FakeConversationManager())

    with pytest.raises(RuntimeError, match="exited before reporting a URL"):
        await tentacle.__aenter__()

    assert not tentacle.ink.connections
    assert not calls_of("settings/describe")
    assert FakeDeepseekProcess.stopped == 0


@pytest.mark.parametrize("detach", ["cancel", "prompt", "close", "scope"])
async def test_detached_run_collects_through_turn_end(
    monkeypatch: pytest.MonkeyPatch, detach: str
) -> None:
    patch_gateway(monkeypatch)
    script = turn_events("finished")
    FakeDeepseekApi.reset(script[:2])
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations)
    prompted = asyncio.Event()
    accept = asyncio.Event()
    observed = asyncio.Event()
    close = asyncio.Event()
    scopes: list[anyio.CancelScope] = []
    discarded: list[HostDirectory] = []
    original_call = FakeDeepseekApi.call
    original_discard = HostDirectory.discard

    async def call(
        client: FakeDeepseekApi, method: str, payload: JsonValue
    ) -> RpcResult:
        result = await original_call(client, method, payload)
        if method == "session/prompt":
            prompted.set()
            if detach == "prompt":
                await accept.wait()
        return result

    async def discard(workspace: HostDirectory, *, ephemeral: bool) -> None:
        discarded.append(workspace)
        await original_discard(workspace, ephemeral=ephemeral)

    async def consume() -> None:
        with anyio.CancelScope() as scope:
            scopes.append(scope)
            if detach in {"cancel", "prompt"}:
                async with invocation_for(
                    tentacle, conversation_address=KEY, thread_id=_THREAD
                ) as invocation:
                    await tentacle.run(
                        "go", conversation_address=KEY, invocation=invocation
                    )
                return
            async with (
                invocation_for(
                    tentacle, conversation_address=KEY, thread_id=_THREAD
                ) as invocation,
                tentacle.run_stream_events(
                    "go", conversation_address=KEY, invocation=invocation
                ) as stream,
            ):
                async for _ in stream:
                    observed.set()
                    if detach == "close":
                        await close.wait()
                        break

    monkeypatch.setattr(FakeDeepseekApi, "call", call)
    monkeypatch.setattr(HostDirectory, "discard", discard)
    async with tentacle:
        task = asyncio.create_task(consume())
        try:
            async with asyncio.timeout(2):
                await prompted.wait()
                if detach in {"close", "scope"}:
                    await observed.wait()
            if detach in {"cancel", "prompt"}:
                task.cancel()
            elif detach == "scope":
                scopes[0].cancel()
            else:
                close.set()
            await asyncio.sleep(0)
            if detach in {"cancel", "prompt"}:
                task.cancel()
            await asyncio.sleep(0)

            assert not task.done()
            assert tentacle.driven_sessions == {"sess-1": 1}
            assert "sess-1" in (await tentacle.ink.acquire()).subscribers
            assert "sess-1" in tentacle.bridge_contexts
            assert len(tentacle.run_tasks) == 1
            mux_task = (await tentacle.ink.acquire()).mux_task
            assert mux_task is not None
            assert not mux_task.done()
            assert not calls_of("session/cancel")
            assert discarded == []
            assert conversations.runs == []
        finally:
            accept.set()
            # Outlive the observer's buffer, then commit the assistant message.
            FakeDeepseekApi.push("sess-1", [script[1]] * 150 + script[2:])
            async with asyncio.timeout(2):
                if detach in {"cancel", "prompt"}:
                    with pytest.raises(asyncio.CancelledError):
                        await task
                else:
                    await task

        assert tentacle.driven_sessions == {}
        assert (await tentacle.ink.acquire()).subscribers == {}
        assert tentacle.bridge_contexts == {}
        assert tentacle.run_tasks == set()
        assert len(discarded) == 1
        assert not calls_of("session/cancel")
        [recorded] = conversations.runs
        assert any(
            isinstance(part, TextPart) and part.content == "finished"
            for message in recorded[2]
            for part in message.parts
        )


async def test_concurrent_run_waits_with_both_workspaces_claimed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    script = turn_events()
    FakeDeepseekApi.reset(script[:2])
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations)
    conversation = await conversations.ensure(_THREAD, agent_tentacle_id="deepseek")
    claimed: list[HostDirectory] = []
    first_prompted = asyncio.Event()
    second_waiting = asyncio.Event()
    claim_workspace = HostDirectory.claim
    lock = asyncio.Lock()
    acquire = lock.acquire

    async def claim(
        workspace: HostDirectory, *, ephemeral: bool, existing_only: bool = False
    ) -> None:
        claimed.append(workspace)
        await claim_workspace(
            workspace, ephemeral=ephemeral, existing_only=existing_only
        )

    async def acquire_lock() -> bool:
        if lock.locked():
            second_waiting.set()
        return await acquire()

    async def consume() -> None:
        async with (
            invocation_for(
                tentacle, conversation_address=KEY, thread_id=_THREAD
            ) as invocation,
            tentacle.run_stream_events(
                "first", conversation_address=KEY, invocation=invocation
            ) as stream,
        ):
            async for _ in stream:
                first_prompted.set()

    monkeypatch.setattr(HostDirectory, "claim", claim)
    monkeypatch.setattr(lock, "acquire", acquire_lock)
    tentacle.conversation_locks.by_session[str(conversation.id)] = lock
    async with tentacle:
        first = asyncio.create_task(consume())
        async with asyncio.timeout(2):
            await first_prompted.wait()
        FakeDeepseekApi.turn_script = script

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
            assert len(claimed) == 2
            assert len(calls_of("session/prompt")) == 1
            assert not calls_of("session/cancel")
        finally:
            FakeDeepseekApi.push("sess-1", script[2:])
            async with asyncio.timeout(2):
                await first
                await second

        assert len(claimed) == 2
        assert len(conversations.runs) == 2


@pytest.mark.parametrize("cancel_shutdown", [False, True])
async def test_aexit_drains_live_sessions_before_closing_the_mux(
    monkeypatch: pytest.MonkeyPatch,
    cancel_shutdown: bool,
) -> None:
    patch_gateway(monkeypatch)
    script = turn_events()
    FakeDeepseekApi.reset(script[:2])
    conversations = FakeConversationManager()
    tentacle = _tentacle(conversations)
    observed = asyncio.Event()

    async def consume() -> None:
        async with (
            invocation_for(
                tentacle, conversation_address=KEY, thread_id=_THREAD
            ) as invocation,
            tentacle.run_stream_events(
                "go", conversation_address=KEY, invocation=invocation
            ) as stream,
        ):
            async for _ in stream:
                observed.set()

    await tentacle.__aenter__()
    task = asyncio.create_task(consume())
    async with asyncio.timeout(2):
        await observed.wait()
    shutdown = asyncio.create_task(tentacle.__aexit__())
    try:
        await asyncio.sleep(0)
        if cancel_shutdown:
            shutdown.cancel()
            await asyncio.sleep(0)
        assert not shutdown.done()
        assert not (await tentacle.ink.acquire()).closing
        assert tentacle.driven_sessions == {"sess-1": 1}
        assert "sess-1" in (await tentacle.ink.acquire()).subscribers
        assert "sess-1" in tentacle.bridge_contexts
        mux_task = (await tentacle.ink.acquire()).mux_task
        assert mux_task is not None
        assert not mux_task.done()
        assert not calls_of("session/cancel")
        assert FakeDeepseekProcess.stopped == 0
    finally:
        FakeDeepseekApi.push("sess-1", script[2:])
        async with asyncio.timeout(2):
            await task
            if cancel_shutdown:
                with pytest.raises(asyncio.CancelledError):
                    await shutdown
            else:
                await shutdown

    assert len(conversations.runs) == 1
    assert not calls_of("session/cancel")
    assert FakeDeepseekProcess.stopped == 1
    assert not tentacle.ink.connections
    assert tentacle.driven_sessions == {}


async def test_rejected_interaction_reply_fails_its_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeDeepseekApi.reset()
    tentacle = _tentacle(FakeConversationManager())
    api = FakeDeepseekApi(HttpUrl("http://t"), None)
    connection = DeepseekConnection(cast(DeepseekApiClient, api))
    queue: asyncio.Queue[deepseek_base.TurnFrame] = asyncio.Queue()
    connection.subscribers["sess-1"] = queue

    async def refuse(event_id: str, result: RpcResult | None) -> RpcReceipt:
        return RpcReceipt(accepted=False, reason="HTTP 500")

    monkeypatch.setattr(api, "respond", refuse)
    await connection.respond(
        "event-1",
        ApprovalRequestedFrame(
            type="approval/requested",
            session_id="sess-1",
            approval_id="approval-1",
            tool_name="bash",
        ),
        answer_interaction=tentacle.answer_interaction,
    )
    frame = queue.get_nowait()
    assert isinstance(frame, StreamErrorFrame)
    assert frame.error.code == "interaction-reply-failed"
    assert "HTTP 500" in frame.error.message


@pytest.mark.parametrize("known_directory", [False, True])
async def test_resume_refuses_a_different_or_unverified_workspace(
    monkeypatch: pytest.MonkeyPatch,
    known_directory: bool,
    tmp_path: Path,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(turn_events())
    conversations = FakeConversationManager()
    conversation = await conversations.ensure(_THREAD, agent_tentacle_id="deepseek")
    conversation.external_id = "previous-session"
    monkeypatch.setattr(
        conversations,
        "latest_cwd",
        AsyncMock(
            return_value=tmp_path / "other-owner" if known_directory else None,
        ),
    )
    tentacle = _tentacle(conversations)
    async with (
        tentacle,
        invocation_for(
            tentacle,
            conversation_address=KEY,
            thread_id=_THREAD,
        ) as invocation,
    ):
        with pytest.raises(ValueError, match="different or unverified workspace"):
            await tentacle.run(
                "continue", conversation_address=KEY, invocation=invocation
            )
    assert calls_of("session/prompt") == []
    assert calls_of("session/create") == []
    assert calls_of("commands/execute") == []


async def test_shared_thread_cannot_resume_dsh_in_the_previous_owners_tree(
    in_memory_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(turn_events())
    app = Octomate()
    first, second = await a_user("alice"), await a_user("bob")
    thread = await app.threads.ensure(KEY, owner_id=first.id)
    agent = DeepseekTentacle(
        app, config=DeepseekConfig(type="deepseek"), deps=app.managers
    )
    async with agent:
        async with invocation_for(
            agent, conversation_address=KEY, thread_id=thread.id, owner_id=first.id
        ) as initial:
            await agent.run("start", conversation_address=KEY, invocation=initial)
        assert (
            await app.conversations.latest_cwd(initial.conversation.id)
            == initial.workspace.storage.path
        )
        FakeDeepseekApi.calls.clear()
        async with invocation_for(
            agent, conversation_address=KEY, thread_id=thread.id, owner_id=second.id
        ) as subsequent:
            with pytest.raises(ValueError, match="different or unverified workspace"):
                await agent.run(
                    "continue", conversation_address=KEY, invocation=subsequent
                )
        assert subsequent.workspace.storage.path != initial.workspace.storage.path
        assert calls_of("session/prompt") == []


@pytest.mark.parametrize("target", ["thread", "invocation"])
async def test_signal_interrupts_the_native_turn(
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
    target: Literal["thread", "invocation"],
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(turn_events("unfinished")[:2])
    ready = asyncio.Event()
    original = FakeDeepseekApi.call

    async def call(
        client: FakeDeepseekApi, method: str, payload: JsonValue
    ) -> RpcResult:
        result = await original(client, method, payload)
        if method == "session/prompt":
            ready.set()
        if method == "session/cancel":
            FakeDeepseekApi.push("sess-1", turn_events("unfinished")[2:])
        return result

    monkeypatch.setattr(FakeDeepseekApi, "call", call)
    host = Octomate()
    agent = host.connect(
        DeepseekTentacle(host, config=DeepseekConfig(gateway=False), deps=host.managers)
    )
    host.connect(
        MainOnlyChannelTentacle(config=ChannelConfig(type="fake", agents=[agent.id]))
    )
    owner = await a_user("alice", profiles={"im": "alice"})
    message = MessageEvent(
        tentacle_id="im",
        chat_type="dm",
        chat_id="alice",
        user_id="alice",
        sender=an_owned_profile(user=owner),
        segments=[TextSegment(data={"text": "Work"})],
    )
    async with agent:
        await interrupt_and_wait(
            agent, DrivenAwakeSignal([message], agent_id=agent.id), ready, target=target
        )
        assert calls_of("session/cancel") == [{"sessionId": "sess-1"}]
        assert not agent.run_tasks
        assert not agent.bridge_contexts
        assert not agent.driven_sessions
        async with async_session() as session:
            [run] = await session.list(AgentRun)
        saved = await agent.deps.conversations.get(run.conversation_id)
        assert len(saved.runs) == 1
        assert saved.runs[0].messages
        FakeDeepseekApi.turn_script = turn_events("resumed")
        async with invocation_for(
            agent,
            conversation_address=KEY,
            thread_id=saved.thread_id,
            conversation_id=saved.id,
            owner_id=owner.id,
        ) as invocation:
            result = await agent.run(
                "Continue", conversation_address=KEY, invocation=invocation
            )
        assert result.output == "resumed"
        resumed = await host.conversations.get(saved.id)
        assert len(resumed.runs) == 2
        assert resumed.external_id == saved.external_id
        assert len(calls_of("session/create")) == 1


async def test_uploaded_image_receipt_reaches_dsh_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_gateway(monkeypatch)
    FakeDeepseekApi.reset(turn_events("done"))
    tentacle = _tentacle(FakeConversationManager())
    image = BinaryContent(data=b"image", media_type="image/png")
    prepare = AsyncMock(
        return_value=[
            {"type": "text", "text": "describe"},
            {"type": "file", "receiptId": "receipt"},
        ]
    )
    monkeypatch.setattr(tentacle.ink, "prepare_prompt", prepare)
    async with (
        tentacle,
        invocation_for(
            tentacle, conversation_address=KEY, thread_id=_THREAD
        ) as invocation,
    ):
        result = await tentacle.run(
            ["describe", image], conversation_address=KEY, invocation=invocation
        )
    assert result.output == "done"
    prepare.assert_awaited_once()
    assert prepare.call_args.args[1:] == ("sess-1", "describe", [image])
    [payload] = calls_of("session/prompt")
    assert isinstance(payload, dict)
    assert payload["content"] == prepare.return_value
