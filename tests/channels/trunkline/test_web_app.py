from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest
from fastapi import UploadFile
from fastapi.routing import APIRoute, APIWebSocketRoute, iter_route_contexts
from octomate_protocol.stream import StreamHello, StreamLine, StreamWelcome
from pydantic import HttpUrl
from pydantic_ai.messages import (
    FunctionToolResultEvent,
    ModelMessage,
    PartDeltaEvent,
    TextPart,
    TextPartDelta,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import (
    AgentInfo,
    DeltaToolCall,
    DeltaToolCalls,
    FunctionModel,
)
from pydantic_ai.profiles import ModelProfile
from pydantic_ai.settings import ThinkingLevel
from pydantic_ai.tools import DeferredToolRequests
from sqlalchemy import Connection
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.types import Message, Scope
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.app import build_tentacle
from octomate.auth import current_user
from octomate.config import AcpAgentConfig, FileConfig, OctomateConfig
from octomate.config.acp import AcpProvider
from octomate.config.agents import (
    AgentConfig,
    CodexConfig,
    DeepseekConfig,
    InklingConfig,
)
from octomate.config.channels import FastapiChannelConfig
from octomate.database import async_session
from octomate.dependencies import invocation_manager
from octomate.events import (
    RunActivityChangedEvent,
    RunEndedEvent,
    RunStartedEvent,
    ThreadTitleChangedEvent,
)
from octomate.habitat import NativeHabitat
from octomate.habitat.srt import SrtHabitat
from octomate.managers.oauth import OAuthConnector
from octomate.nerve import Impulse, ThreadTopic, UserTopic
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.events import MessageEvent
from octomate.schemas.mcp import NoAuthMcp, OAuthMcp
from octomate.schemas.messages import ModelRequest, ModelResponse
from octomate.schemas.oauth import OAuthConnection
from octomate.schemas.runs import ExternalAgentRun
from octomate.schemas.segments import (
    FileSegment,
    HabitatFileData,
    MessageSegment,
    ReplyData,
    ReplySegment,
    StoredFileData,
    TextSegment,
)
from octomate.schemas.thread import ThreadKey
from octomate.schemas.user import (
    AgentPreferences,
    HabitatPreferences,
    User,
    UserProfile,
)
from octomate.tentacles.agent import AgentDeps
from octomate.tentacles.channel import ChannelTentacle
from octomate.tentacles.fastapi import (
    FastapiTentacle,
    build_fastapi_router,
)
from octomate.tentacles.fastapi import activity as trunkline_activity
from octomate.tentacles.fastapi.base import (
    ROUTE_SEP,
    FastapiDirective,
    RouteLockedError,
)
from octomate.types.deferred import DeferredResponseMode
from octomate.types.json import JsonObject
from octomate.types.model import ModelCatalog, ModelMeta
from octomate.types.permissions import InklingPermissionMode, PermissionMode
from octomate.types.providers import AgentProbeResult, HostProvider
from tentacles.codex import CodexTentacle
from tentacles.deepseek import DeepseekTentacle
from tentacles.inkling import InklingTentacle
from tentacles.inkling.agent import Agent
from tentacles.inkling.base import InklingOutput
from tentacles.inkling.prompts import SYSTEM_PROMPT
from tests.agent.acp.test_tentacle import custom_provider as custom_provider
from tests.agent.claude import test_stream as claude
from tests.agent.codex import test_stream as codex
from tests.agent.core.test_inbound_run import WaitingAgent
from tests.agent.deepseek import test_stream as deepseek
from tests.managers.test_oauth import FakeDeviceFlow
from tests.support.agents import (
    FakeAgent,
    build_non_stream_agent,
    build_scripted_agent,
    inkling_config,
    override_model,
)
from tests.support.invocations import prepare_mounts
from tests.support.managers import (
    a_loaded_thread,
    a_project,
    a_registry,
)
from tests.support.mcp import served_inkling_mcp
from tests.support.nerve import awake_on, listening, settled
from tests.support.users import a_api_key, a_linked_profile, a_user, auth_config

# The console drives one configured reception agent through octomate.kick.
RECEPTION_MODEL = "deepseek:deepseek-v4-pro"
CONSOLE_USER_ID = uuid.UUID("00000000-0000-7000-8000-000000000001")


def console_user() -> User:
    return User(id=CONSOLE_USER_ID, username="operator", name="Operator")


@pytest.fixture(autouse=True)
async def registered_console_user(in_memory_engine: AsyncEngine) -> None:
    async with async_session() as session:
        session.add(console_user())
        await session.commit()


@pytest.fixture
async def octomate(
    in_memory_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[Octomate]:
    host = Octomate(config=OctomateConfig(auth=auth_config()))
    async with served_inkling_mcp(host, monkeypatch):
        yield host


async def _register(
    octomate: Octomate,
    agent: Agent[AgentDeps, InklingOutput],
    *,
    permission_mode: InklingPermissionMode = "default",
) -> FastapiTentacle:
    octomate.dependency_overrides[current_user] = console_user
    assert agent.model is not None
    octomate.connect(
        InklingTentacle(
            "inkling",
            octomate,
            config=inkling_config(RECEPTION_MODEL, permission_mode=permission_mode),
            agent=agent,
            models={RECEPTION_MODEL: agent.model},
            deps=octomate.managers,
        )
    )
    channel = octomate.connect(
        FastapiTentacle(
            "trunkline",
            octomate,
            config=FastapiChannelConfig(
                agents=["inkling"],
            ),
            managers=octomate.managers,
        )
    )
    assert isinstance(channel, FastapiTentacle)
    await channel.probe()
    return channel


async def _post(
    channel: FastapiTentacle,
    prompt: str,
    *,
    thread_id: str = "thread-1",
    model: str | None = None,
    projects: list[uuid.UUID] | None = None,
) -> list[JsonObject]:
    key = ThreadKey.model_validate(_console_address(thread_id))
    async with (
        listening(channel.octomate),
        channel.octomate.nerves.events.subscribe(ThreadTopic(key)) as live,
    ):
        await channel.handle_directive(
            FastapiDirective(
                user=console_user(),
                thread_id=thread_id,
                text=prompt,
                model=model,
                projects=projects or [],
            )
        )
        return await settled(live)


async def _send(
    client: httpx2.AsyncClient,
    octomate: Octomate,
    thread_key: str,
    body: dict[str, str | bool | list[str] | list[JsonObject] | ReplyData | None],
) -> httpx2.Response:
    """Post a directive over HTTP and wait for its turn to settle, as the console
    does on the thread's socket."""
    key = ThreadKey.model_validate(_console_address(thread_key))
    async with (
        listening(octomate),
        octomate.nerves.events.subscribe(ThreadTopic(key)) as live,
    ):
        response = await client.post(f"/api/threads/{thread_key}/messages", json=body)
        if response.status_code == 202:
            await settled(live)
    return response


def _streamed_text(events: list[JsonObject]) -> str:
    """Concatenate the reply text from the native part events."""
    deltas: list[str] = []
    for event in events:
        match event:
            case {"event_kind": "part_start", "part": {"part_kind": "text"}}:
                part = event["part"]
                assert isinstance(part, dict)
                deltas.append(str(part["content"]))
            case {"event_kind": "part_delta", "delta": {"part_delta_kind": "text"}}:
                delta = event["delta"]
                assert isinstance(delta, dict)
                deltas.append(str(delta["content_delta"]))
    return "".join(deltas)


def _console_address(thread_id: str = "thread-1") -> ChannelAddress:
    return ChannelAddress(
        channel_tentacle_id="trunkline",
        chat_type="thread" if thread_id else "dm",
        chat_id=str(CONSOLE_USER_ID),
        user_id=str(CONSOLE_USER_ID),
        channel_thread_id=thread_id,
    )


def test_trunkline_router_requires_registered_channel() -> None:
    octomate = Octomate()

    with pytest.raises(ValueError, match="FastapiTentacle"):
        build_fastapi_router(octomate, channel_id="trunkline")

    channel = FastapiTentacle(
        "trunkline",
        octomate,
        config=FastapiChannelConfig(agents=["inkling"]),
        managers=octomate.managers,
    )
    assert isinstance(channel, ChannelTentacle)
    # connect mounts the channel's router (FastapiTentacle.routers) — no
    # manual include.
    octomate.connect(channel)

    app = octomate
    paths = {
        context.path
        for context in iter_route_contexts(app.routes)
        if isinstance(context.original_route, APIRoute)
    }
    assert "/api/agents/routes" in paths
    assert "/api/agents/permissions" in paths
    assert "/api/threads/conversations/{conversation_id}/permission-mode" in paths
    assert "/api/threads" in paths
    assert "/api/threads/{thread_id}" in paths
    assert "/api/threads/{thread_id}/messages" in paths
    assert "/api/threads/{thread_id}/conversations" in paths
    assert "/api/threads/{thread_id}/projects" in paths
    assert "/api/threads/{thread_id}/batches" in paths
    assert "/api/threads/{thread_key}/messages" in paths
    assert "/api/threads/batches/{batch_id}/resolve" in paths
    sockets = {
        context.path
        for context in iter_route_contexts(app.routes)
        if isinstance(context.original_route, APIWebSocketRoute)
    }
    assert "/api/live" in sockets
    assert "/api/live/user" in sockets


class ConsoleSocket:
    """The console's live socket, driven through the app's ASGI interface in the
    test's own loop: what the console sends is queued in, and what the relay
    sends is read back. Starlette's test client runs the app on a thread of its
    own, which the in-memory database cannot be shared with."""

    def __init__(
        self,
        octomate: Octomate,
        query: str = "",
        *,
        path: str = "/api/live",
        headers: list[tuple[bytes, bytes]] | None = None,
    ) -> None:
        self.inbound: asyncio.Queue[Message] = asyncio.Queue()
        self.outbound: asyncio.Queue[Message] = asyncio.Queue()
        self.inbound.put_nowait({"type": "websocket.connect"})
        scope: Scope = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "scheme": "ws",
            "path": path,
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": query.encode(),
            "headers": headers or [],
            "client": ("127.0.0.1", 1),
            "server": ("testserver", 80),
            "subprotocols": [],
        }
        self.task = asyncio.create_task(
            octomate(scope, self.inbound.get, self.outbound.put)
        )

    async def kinds_until_settled(self) -> list[str]:
        """The kinds of the events the socket carries, up to the reflex falling
        asleep."""
        kinds: list[str] = []
        while True:
            message = await self.outbound.get()
            assert message["type"] == "websocket.send"
            kind = json.loads(message["text"])["event_kind"]
            if kind == "reflex_asleep":
                return kinds
            kinds.append(kind)

    async def leave(self) -> None:
        self.inbound.put_nowait({"type": "websocket.disconnect", "code": 1000})
        await self.task


async def test_user_sockets_subscribe_only_to_the_authenticated_user(
    in_memory_engine: AsyncEngine,
) -> None:
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent)
    other = User(username="other")
    sockets = [
        ConsoleSocket(octomate, f"user_id={other.id}", path="/api/live/user")
        for _ in range(2)
    ]
    for socket in sockets:
        assert (await socket.outbound.get())["type"] == "websocket.accept"
    assert len(octomate.nerves.events.subscribers[UserTopic(CONSOLE_USER_ID)]) == 2

    octomate.dependency_overrides[current_user] = lambda: other
    other_socket = ConsoleSocket(octomate, path="/api/live/user")
    assert (await other_socket.outbound.get())["type"] == "websocket.accept"
    event = ThreadTitleChangedEvent(
        thread_id=uuid7(), title="Renamed", updated_at=datetime.now(UTC)
    )
    octomate.nerves.events.deliver(UserTopic(CONSOLE_USER_ID), Impulse(event))
    for socket in sockets:
        received = await asyncio.wait_for(socket.outbound.get(), 1)
        assert received["type"] == "websocket.send"
        assert json.loads(received["text"]) == event.model_dump(mode="json")
    assert other_socket.outbound.empty()

    octomate.nerves.events.deliver(UserTopic(other.id), Impulse(event))
    assert (await other_socket.outbound.get())["type"] == "websocket.send"
    for socket in sockets:
        assert socket.outbound.empty()
        await socket.leave()
    await other_socket.leave()
    assert octomate.nerves.events.subscribers == {}


@pytest.mark.parametrize("path", ["/api/live/user", "/api/live/activity"])
async def test_user_socket_requires_sign_in(
    in_memory_engine: AsyncEngine, path: str
) -> None:
    octomate = Octomate(config=OctomateConfig(auth=auth_config()))
    octomate.connect(
        FastapiTentacle(
            "trunkline",
            octomate,
            config=FastapiChannelConfig(agents=["inkling"]),
            managers=octomate.managers,
        )
    )
    socket = ConsoleSocket(octomate, path=path)
    # The disconnect ends a socket that was let in, so its accept is what fails.
    await socket.leave()
    refused = socket.outbound.get_nowait()
    assert refused["type"] == "websocket.http.response.start"
    assert refused["status"] == 401
    assert octomate.nerves.events.subscribers == {}


async def test_activity_socket_multiplexes_without_streaming_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = 100.0
    monkeypatch.setattr(trunkline_activity, "monotonic", lambda: clock)
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent)
    socket = ConsoleSocket(octomate, path="/api/live/activity")
    assert (await socket.outbound.get())["type"] == "websocket.accept"
    # Nerve exposes the subscription registry, without a readiness notification.
    keys = [f"thread-{i}" for i in range(30)]
    topics = [
        ThreadTopic(ThreadKey.model_validate(_console_address(key))) for key in keys
    ]
    try:
        socket.inbound.put_nowait(
            {"type": "websocket.receive", "text": json.dumps({"thread_keys": keys})}
        )
        async with asyncio.timeout(1):
            while len(octomate.nerves.events.subscribers) < 30:  # noqa: ASYNC110
                await asyncio.sleep(0)
        for _ in keys:
            initial = await asyncio.wait_for(socket.outbound.get(), 1)
            assert json.loads(initial["text"])["event"]["event_kind"] == "run_ended"
        for topic in topics:
            octomate.nerves.events.deliver(
                topic,
                Impulse(RunActivityChangedEvent(activity="thinking"), replay=True),
            )
        for topic in topics:
            for _ in range(100):
                octomate.nerves.events.deliver(
                    topic,
                    Impulse(
                        PartDeltaEvent(
                            index=0, delta=TextPartDelta(content_delta="private output")
                        )
                    ),
                )
        for _ in keys:
            received = await asyncio.wait_for(socket.outbound.get(), 1)
            assert "private output" not in received["text"]
            assert json.loads(received["text"])["event"]["activity"] == "writing"
        async with asyncio.timeout(1):
            while any(  # noqa: ASYNC110
                fiber.receiver.statistics().current_buffer_used
                for fibers in octomate.nerves.events.subscribers.values()
                for fiber in fibers
            ):
                await asyncio.sleep(0)
        assert socket.outbound.empty()
        heartbeat = FunctionToolResultEvent(
            part=ToolReturnPart(
                tool_name="tool", tool_call_id="call", content="private result"
            )
        )
        octomate.nerves.events.deliver(topics[0], Impulse(heartbeat))
        await asyncio.sleep(0)
        assert socket.outbound.empty()
        clock += 30
        octomate.nerves.events.deliver(topics[0], Impulse(heartbeat))
        refreshed = await asyncio.wait_for(socket.outbound.get(), 1)
        assert json.loads(refreshed["text"])["event"]["activity"] == "writing"
        assert "private result" not in refreshed["text"]
        socket.inbound.put_nowait(
            {"type": "websocket.receive", "text": json.dumps({"thread_keys": keys[:1]})}
        )
        async with asyncio.timeout(1):
            while len(octomate.nerves.events.subscribers) != 1:  # noqa: ASYNC110
                await asyncio.sleep(0)
        octomate.nerves.events.deliver(topics[0], Impulse(RunEndedEvent()))
        ended = await asyncio.wait_for(socket.outbound.get(), 1)
        assert json.loads(ended["text"])["event"]["event_kind"] == "run_ended"
    finally:
        await socket.leave()
    assert octomate.nerves.events.subscribers == {}


@pytest.mark.parametrize("replay_mode", ["false", "true", "batch"])
async def test_live_thread_socket_skips_replay_impulses(
    replay_mode: str,
) -> None:
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent)
    key = "thread-replay"
    address = _console_address(key)
    topic = ThreadTopic(ThreadKey.model_validate(address))
    octomate.nerves.events.retained[topic] = [
        Impulse(RunStartedEvent(address=address), replay=True),
        Impulse(RunActivityChangedEvent(activity="thinking"), replay=True),
        Impulse(RunActivityChangedEvent(activity="writing"), replay=False),
    ]
    socket = ConsoleSocket(octomate, f"thread_key={key}&replay={replay_mode}")
    assert (await socket.outbound.get())["type"] == "websocket.accept"
    try:
        if replay_mode == "batch":
            initial = json.loads(
                (await asyncio.wait_for(socket.outbound.get(), 1))["text"]
            )
            assert [item["activity"] for item in initial] == ["writing"]
        elif replay_mode == "true":
            initial = json.loads(
                (await asyncio.wait_for(socket.outbound.get(), 1))["text"]
            )
            assert initial["activity"] == "writing"

        octomate.nerves.events.deliver(
            topic,
            Impulse(
                PartDeltaEvent(index=0, delta=TextPartDelta(content_delta="old")),
                replay=True,
            ),
        )
        octomate.nerves.events.deliver(
            topic,
            Impulse(
                PartDeltaEvent(index=0, delta=TextPartDelta(content_delta="live")),
                replay=False,
            ),
        )
        live = json.loads((await asyncio.wait_for(socket.outbound.get(), 1))["text"])
        assert live["delta"]["content_delta"] == "live"
        assert socket.outbound.empty()
    finally:
        await socket.leave()
    assert octomate.nerves.events.subscribers == {}


async def test_activity_socket_checks_thread_access_and_scopes_new_keys() -> None:
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    channel = await _register(octomate, agent)
    await _post(channel, "private work")
    thread = await octomate.threads.ensure(_console_address())
    socket = ConsoleSocket(octomate, path="/api/live/activity")
    assert (await socket.outbound.get())["type"] == "websocket.accept"
    socket.inbound.put_nowait(
        {
            "type": "websocket.receive",
            "text": json.dumps({"thread_ids": [str(thread.id)]}),
        }
    )
    topic = ThreadTopic(thread.key)
    async with asyncio.timeout(1):
        while topic not in octomate.nerves.events.subscribers:  # noqa: ASYNC110
            await asyncio.sleep(0)
    initial = await asyncio.wait_for(socket.outbound.get(), 1)
    assert json.loads(initial["text"])["event"]["event_kind"] == "run_ended"
    octomate.nerves.events.deliver(
        topic, Impulse(RunActivityChangedEvent(activity="thinking"))
    )
    received = await asyncio.wait_for(socket.outbound.get(), 1)
    assert json.loads(received["text"])["key"] == f"id:{thread.id}"
    await socket.leave()

    other = User(username="other")
    octomate.dependency_overrides[current_user] = lambda: other
    denied = ConsoleSocket(octomate, path="/api/live/activity")
    assert (await denied.outbound.get())["type"] == "websocket.accept"
    denied.inbound.put_nowait(
        {
            "type": "websocket.receive",
            "text": json.dumps({"thread_ids": [str(thread.id)]}),
        }
    )
    refused = await asyncio.wait_for(denied.outbound.get(), 1)
    await denied.task
    assert refused["type"] == "websocket.close"
    assert refused["code"] == 1008
    assert octomate.nerves.events.subscribers == {}

    scoped = ConsoleSocket(octomate, path="/api/live/activity")
    assert (await scoped.outbound.get())["type"] == "websocket.accept"
    scoped.inbound.put_nowait(
        {"type": "websocket.receive", "text": json.dumps({"thread_keys": ["thread-1"]})}
    )
    async with asyncio.timeout(1):
        while not octomate.nerves.events.subscribers:  # noqa: ASYNC110
            await asyncio.sleep(0)
    assert topic not in octomate.nerves.events.subscribers
    assert (
        ThreadTopic(
            ThreadKey(
                channel_tentacle_id="trunkline",
                chat_type="thread",
                chat_id=str(other.id),
                channel_thread_id="thread-1",
            )
        )
        in octomate.nerves.events.subscribers
    )
    await scoped.leave()
    assert octomate.nerves.events.subscribers == {}


@pytest.mark.parametrize("by_key", [False, True])
async def test_activity_refresh_restores_awake_work_and_clears_finished_work(
    by_key: bool,
) -> None:
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    channel = await _register(octomate, agent)
    await _post(channel, "existing thread")
    address = _console_address()
    thread = await octomate.threads.ensure(address)
    request = (
        {"thread_keys": [address.channel_thread_id]}
        if by_key
        else {"thread_ids": [str(thread.id)]}
    )
    async with awake_on(octomate, address):
        for _ in range(2):
            socket = ConsoleSocket(octomate, path="/api/live/activity")
            assert (await socket.outbound.get())["type"] == "websocket.accept"
            socket.inbound.put_nowait(
                {"type": "websocket.receive", "text": json.dumps(request)}
            )
            initial = await asyncio.wait_for(socket.outbound.get(), 1)
            assert json.loads(initial["text"])["event"]["activity"] == "working"
            await socket.leave()
    # No terminal event was sent while the browser was disconnected.
    socket = ConsoleSocket(octomate, path="/api/live/activity")
    assert (await socket.outbound.get())["type"] == "websocket.accept"
    socket.inbound.put_nowait(
        {"type": "websocket.receive", "text": json.dumps(request)}
    )
    initial = await asyncio.wait_for(socket.outbound.get(), 1)
    assert json.loads(initial["text"])["event"]["event_kind"] == "run_ended"
    await socket.leave()
    assert octomate.nerves.events.subscribers == {}


@pytest.mark.parametrize(
    ("provider", "first_turn"),
    [
        ("codex", "completed"),
        ("codex", "replay"),
        ("claude", "completed"),
        ("claude", "replay"),
        ("deepseek", "completed"),
        ("deepseek", "interrupted"),
        ("deepseek", "error"),
    ],
)
async def test_activity_refresh_restores_a_native_turn_without_another_event(
    provider: str, first_turn: str, tmp_path: Path
) -> None:
    match provider:
        case "codex":
            _, agent = codex.stream_client(storage=tmp_path)
            path = codex.CODEX_STREAM_PATH
            hello = StreamHello.model_validate_json(codex.hello_json())
            first = codex.frames(codex.TURN_A)
            second = codex.frames(codex.TURN_B[:2], start=first[-1][2])
        case "claude":
            _, agent = claude.stream_client()
            path = claude.CLAUDE_STREAM_PATH
            hello = StreamHello.model_validate_json(claude.hello_json())
            first = claude.frames(
                [*claude.TURN_ONE, claude.stop_summary_record("a2", 5)]
            )
            second = claude.frames(claude.TURN_TWO[:1], start=first[-1][2])
        case "deepseek":
            _, agent = deepseek.stream_client()
            path = deepseek.DEEPSEEK_STREAM_PATH
            hello = StreamHello.model_validate_json(deepseek.hello_json())
            records = deepseek.turn_events(
                1, 0, "first ask", "first answer", reason=first_turn
            )
            next_records = deepseek.turn_events(
                2, len(records), "second ask", "second answer"
            )
            frames = [
                (None, seq, seq + 1, json.dumps({"event": record}))
                for seq, record in enumerate(records + next_records[:2])
            ]
            first, second = frames[: len(records)], frames[len(records) :]
        case _:
            pytest.fail(provider)
    if first_turn == "replay":
        hello.catchup_end = first[-1][2]
    host = agent.octomate
    scripted, _ = build_scripted_agent(["done"])
    await _register(host, scripted)
    await a_api_key(console_user(), "activity-test")
    key = ThreadKey(
        channel_tentacle_id=agent.id, chat_type="thread", chat_id=hello.session_id
    )

    async with (
        asyncio.timeout(5),
        host.nerves.events.subscribe(ThreadTopic(key)) as live,
        AsyncExitStack() as stack,
    ):
        upload = ConsoleSocket(
            host, path=path, headers=[(b"authorization", b"Bearer activity-test")]
        )
        stack.push_async_callback(upload.leave)
        assert (await upload.outbound.get())["type"] == "websocket.accept"
        upload.inbound.put_nowait(
            {"type": "websocket.receive", "text": hello.model_dump_json()}
        )
        welcome = StreamWelcome.model_validate_json(
            (await upload.outbound.get())["text"]
        )
        thread = await host.threads.get(key, with_messages=False)
        assert thread is not None

        async def snapshot() -> trunkline_activity.ActivityUpdate:
            socket = ConsoleSocket(host, path="/api/live/activity")
            try:
                assert (await socket.outbound.get())["type"] == "websocket.accept"
                socket.inbound.put_nowait(
                    {
                        "type": "websocket.receive",
                        "text": json.dumps({"thread_ids": [str(thread.id)]}),
                    }
                )
                initial = await socket.outbound.get()
                assert initial["type"] == "websocket.send"
                assert "second ask" not in initial["text"]
                assert "now commit" not in initial["text"]
                return trunkline_activity.ActivityUpdate.model_validate_json(
                    initial["text"]
                )
            finally:
                await socket.leave()

        def send(frames: list[codex.Frame]) -> None:
            for _, start, end, line in frames:
                frame = StreamLine(
                    conversation_id=welcome.conversation_id,
                    start=start,
                    end=end,
                    line=line,
                )
                upload.inbound.put_nowait(
                    {"type": "websocket.receive", "text": frame.model_dump_json()}
                )

        assert key not in host.active_reflexes
        send(first)
        if first_turn == "replay":
            boundary = await anext(
                item async for item in live if isinstance(item.event, RunEndedEvent)
            )
            assert boundary.replay
        else:
            await settled(live)
        assert key not in host.active_reflexes
        idle = await snapshot()
        assert isinstance(idle.event, RunEndedEvent)
        assert idle.started_at is None

        send(second)
        await anext(
            item async for item in live if item.event.event_kind == "enqueued_messages"
        )
        working = await snapshot()
        assert isinstance(working.event, RunActivityChangedEvent)
        assert working.event.activity == "working"
        assert working.started_at == host.active_reflexes[key].started_at
        assert await snapshot() == working

    assert key not in host.active_reflexes
    assert await asyncio.wait_for(snapshot(), 1) == idle
    assert host.nerves.events.subscribers == {}
    async with async_session() as session:
        assert await session.count(ExternalAgentRun) == 1


async def test_a_console_watches_a_thread_over_its_live_socket(
    octomate: Octomate,
) -> None:
    """The console's whole live path: the socket opens on the key a thread will
    have, the directive is answered at once, and the run's events arrive on the
    socket until the reflex falls asleep. The thread is then watched by its row
    id, as any channel's thread is."""
    agent, _ = build_scripted_agent(["all done!", "and again"])
    await _register(octomate, agent)

    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=octomate),
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        socket = ConsoleSocket(octomate, "thread_key=thread-1")
        assert (await socket.outbound.get())["type"] == "websocket.accept"
        posted = await client.post(
            "/api/threads/thread-1/messages", json={"text": "hi there"}
        )
        assert posted.status_code == 202
        first = await socket.kinds_until_settled()
        await socket.leave()

        [listed] = (await client.get("/api/threads")).json()["items"]
        socket = ConsoleSocket(octomate, f"thread_id={listed['id']}")
        assert (await socket.outbound.get())["type"] == "websocket.accept"
        await client.post("/api/threads/thread-1/messages", json={"text": "more"})
        second = await socket.kinds_until_settled()
        await socket.leave()

    assert "part_start" in first
    assert first[-3:] == ["run_result", "run_ended", "reflex_phase_changed"]
    assert second[-3:] == ["run_result", "run_ended", "reflex_phase_changed"]


async def test_thread_activity_is_not_delivered_to_an_unauthorized_socket() -> None:
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    channel = await _register(octomate, agent)
    await _post(channel, "private work")
    thread = await octomate.threads.ensure(_console_address())
    topic = ThreadTopic(thread.key)
    owner = ConsoleSocket(octomate, f"thread_id={thread.id}")
    assert (await owner.outbound.get())["type"] == "websocket.accept"
    try:
        other = User(username="other")
        octomate.dependency_overrides[current_user] = lambda: other
        denied = ConsoleSocket(octomate, f"thread_id={thread.id}")
        refused = await asyncio.wait_for(denied.outbound.get(), 1)
        await denied.task
        assert refused["type"] == "websocket.close"
        assert refused["code"] == 1008
        assert len(octomate.nerves.events.subscribers[topic]) == 1
        event = RunActivityChangedEvent(
            activity="thinking", display_text="Private work"
        )
        octomate.nerves.events.deliver(topic, Impulse(event))
        received = await asyncio.wait_for(owner.outbound.get(), 1)
        assert json.loads(received["text"]) == event.model_dump(mode="json")
        assert denied.outbound.empty()
    finally:
        await owner.leave()
    assert octomate.nerves.events.subscribers == {}


async def test_late_and_reconnected_sockets_only_receive_new_activity() -> None:
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    channel = await _register(octomate, agent)
    await _post(channel, "completed before subscribing")
    thread = await octomate.threads.ensure(_console_address())
    topic = ThreadTopic(thread.key)
    for event in (
        RunActivityChangedEvent(activity="thinking"),
        RunActivityChangedEvent(activity="writing"),
    ):
        octomate.nerves.events.deliver(topic, Impulse(event))
        socket = ConsoleSocket(octomate, f"thread_id={thread.id}")
        assert (await socket.outbound.get())["type"] == "websocket.accept"
        try:
            assert socket.outbound.empty()
            octomate.nerves.events.deliver(topic, Impulse(event))
            octomate.nerves.events.deliver(
                topic, Impulse(RunEndedEvent(outcome="completed"))
            )
            received = await asyncio.wait_for(socket.outbound.get(), 1)
            assert json.loads(received["text"]) == event.model_dump(mode="json")
            ended = await asyncio.wait_for(socket.outbound.get(), 1)
            assert json.loads(ended["text"])["event_kind"] == "run_ended"
            assert socket.outbound.empty()
        finally:
            await socket.leave()
    assert octomate.nerves.events.subscribers == {}


@pytest.mark.parametrize(
    "preferences",
    [
        {"provider": "bad name"},
        {"model": ""},
        {"permission_mode": ""},
        {"efforts": {"test": ""}},
        {"habitat": {}},
        {"habitat": {"name": "native"}},
        {"habitat": {"mode": "native"}},
        {"habitat": {"name": "native", "mode": "invalid"}},
    ],
)
async def test_invalid_agent_preferences_are_refused_before_dispatch(
    octomate: Octomate, preferences: JsonObject
) -> None:
    await _register(octomate, build_non_stream_agent())
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=octomate),
        base_url="http://testserver",
        headers={"X-Octomate-Request": "1"},
    ) as client:
        response = await client.post(
            "/api/threads/thread-1/messages",
            json={"text": "Start", "agents": {"inkling": preferences}},
        )
    assert response.status_code == 422
    assert (await octomate.threads.list_thread(user_id=CONSOLE_USER_ID)).total == 0


@pytest.mark.parametrize(
    ("saved", "reason"),
    [
        ({"model": "gone"}, "no longer serves model 'gone'"),
        ({"permission_mode": "gone"}, "is not one of codex's modes"),
        ({"efforts": {"test": "gone"}}, "does not take effort 'gone'"),
        ({"provider": "openai"}, "Unknown provider 'openai'"),
        ({"provider": "other"}, "provider 'other' must support OpenAI Responses"),
        (
            {"habitat": HabitatPreferences(name="gone", mode="hosted")},
            "unknown habitat 'gone'",
        ),
        (
            {"habitat": HabitatPreferences(name="native", mode="workspace")},
            "requested 'workspace'",
        ),
    ],
)
async def test_stale_preferences_block_every_turn_until_the_owner_clears_them(
    saved: AgentPreferences, reason: str
) -> None:
    app = Octomate(
        config=OctomateConfig.model_validate(
            {
                "providers": [
                    {"name": "work", "type": "openai", "api_key": "test"},
                    {"name": "other", "type": "openai-chat", "api_key": "test"},
                ]
            }
        )
    )
    agent = FakeAgent(id="codex", config=CodexConfig())
    agent.permission_modes = CodexTentacle.permission_modes
    app.connect(agent)
    channel = app.connect(
        FastapiTentacle(
            "trunkline",
            app,
            config=FastapiChannelConfig(agents=[agent.id]),
            managers=app.managers,
        )
    )
    await channel.probe()
    await app.users.update_preferences(CONSOLE_USER_ID, {"agents": {agent.id: saved}})
    key = ThreadKey.model_validate(_console_address())
    async with (
        listening(app),
        app.nerves.events.subscribe(ThreadTopic(key)) as live,
        asyncio.timeout(5),
    ):
        for attempt in range(2):
            directive = FastapiDirective(
                user=console_user(), thread_id="thread-1", text=f"Attempt {attempt}"
            )
            if attempt:
                directive.agents[agent.id] = {
                    "provider": "work",
                    "habitat": HabitatPreferences(name="native", mode="native"),
                }
            await channel.handle_directive(directive)
            events = await settled(live)
            [error] = [event for event in events if event["event_kind"] == "run_error"]
            assert reason in str(error["message"])
            assert "Update or clear" in str(error["message"])
            assert not agent.turns
            assert all(not pool.residences for pool in app.habitats.pools.values())
            assert await app.users.saved_preferences(CONSOLE_USER_ID) == {
                "agents": {agent.id: saved}
            }
        await app.users.update_preferences(CONSOLE_USER_ID, {})
        await channel.handle_directive(
            FastapiDirective(user=console_user(), thread_id="thread-1", text="Retry")
        )
        await settled(live)
        assert len(agent.turns) == 1


async def test_provider_routes_are_scoped_to_the_owner_and_reject_only_stale_agents() -> (
    None
):
    app = Octomate(
        config=OctomateConfig.model_validate(
            {
                "providers": {
                    "work": {
                        "type": "openai",
                        "api_key": "synthetic",
                        "models": {
                            "basic": {},
                            "pro:v2": {"efforts": ["high"], "default_effort": "high"},
                        },
                        "default_model": "pro:v2",
                    }
                }
            }
        )
    )
    agent = FakeAgent(id="codex", config=CodexConfig(), injected_models={"sdk": "sdk"})
    agent.permission_modes = CodexTentacle.permission_modes
    app.connect(agent)
    app.connect(FakeAgent(id="other", injected_models={"second": "second"}))
    channel = app.connect(
        FastapiTentacle(
            "web",
            app,
            config=FastapiChannelConfig(agents=["codex"]),
            managers=app.managers,
        )
    )
    await channel.probe()
    other = await a_user("other")
    await app.users.update_preferences(
        CONSOLE_USER_ID, {"agents": {"codex": {"provider": "work"}}}
    )
    app.dependency_overrides[current_user] = console_user
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        codex, _ = (await client.get("/api/agents")).json()
        assert codex["default_model"] == "work:pro:v2"
        basic, pro = codex["routes"]
        assert [basic["model"], pro["model"]] == ["work:basic", "work:pro:v2"]
        assert pro["meta"]["efforts"] == ["high"]
        assert pro["meta"]["default_effort"] == "high"
        options = (await client.get("/api/agents/options")).json()["codex"]
        assert "choices" not in options
        assert "unavailable" not in options
        catalogs = options["catalogs"]
        native = {"name": "native", "mode": "native"}
        assert catalogs[1] == {
            "choices": [{"provider": "work", "habitat": native}],
            "unavailable": [],
            "default_model": "work:pro:v2",
            "routes": [basic, pro],
        }
        routes = (await client.get("/api/agents/routes")).json()
        assert [route["id"] for route in routes] == [
            "codex:work:pro:v2",
            "codex:work:basic",
            "other:second",
        ]

        app.dependency_overrides[current_user] = lambda: other
        codex, _ = (await client.get("/api/agents")).json()
        assert codex["default_model"] == "sdk"
        assert [r["model"] for r in codex["routes"]] == ["sdk"]
        assert catalogs[0] == {
            "choices": [{"habitat": native}],
            "unavailable": [],
            "default_model": "sdk",
            "routes": codex["routes"],
        }
        routes = (await client.get("/api/agents/routes")).json()
        assert [route["id"] for route in routes] == ["codex:sdk", "other:second"]

        app.dependency_overrides[current_user] = console_user
        await app.users.update_preferences(
            CONSOLE_USER_ID, {"agents": {"codex": {"provider": "removed"}}}
        )
        codex, _ = (await client.get("/api/agents")).json()
        assert codex["id"] == "codex"
        assert codex["default_model"] is None
        assert codex["routes"] == []
        assert (await client.get("/api/agents/options")).json()["codex"][
            "catalogs"
        ] == catalogs
        routes = (await client.get("/api/agents/routes")).json()
        assert [route["id"] for route in routes] == ["other:second"]


async def test_closing_agent_stops_offering_prepared_routes() -> None:
    app = Octomate()
    agent = app.connect(FakeAgent(id="assistant"))
    channel = app.connect(
        FastapiTentacle(
            "web",
            app,
            config=FastapiChannelConfig(agents=[agent.id]),
            managers=app.managers,
        )
    )
    preferences = await app.invocations.prepare(None, app.agents, {})
    assert channel.routable_agents(preferences)

    agent.siphon.closing = True
    info = agent.info(preferences.catalogs[agent.id])
    assert info.default_model is None
    assert info.routes == []
    assert channel.routable_agents(preferences) == []
    assert (
        app.gateway.available_routes(app.channels, app.agents, preferences)[channel.id]
        == []
    )


async def test_directive_selects_a_model_outside_sdk_discovery() -> None:
    app = Octomate(
        config=OctomateConfig.model_validate(
            {
                "providers": {
                    "work": {
                        "type": "openai",
                        "api_key": "synthetic",
                        "models": {"basic": {}, "pro:v2": {"efforts": ["high"]}},
                    }
                }
            }
        )
    )
    agent = FakeAgent(id="codex", config=CodexConfig())
    agent.permission_modes = CodexTentacle.permission_modes
    app.connect(agent)
    agent.injected_models["work:pro:v2"] = "pro:v2"
    assert "work:pro:v2" not in agent.catalog.models
    channel = app.connect(
        FastapiTentacle(
            "trunkline",
            app,
            config=FastapiChannelConfig(agents=[agent.id]),
            managers=app.managers,
        )
    )
    await channel.probe()
    key = ThreadKey.model_validate(_console_address())
    async with listening(app), app.nerves.events.subscribe(ThreadTopic(key)) as live:
        await channel.handle_directive(
            FastapiDirective(
                user=console_user(),
                thread_id="thread-1",
                text="Start",
                agents={agent.id: {"provider": "work"}},
                model="codex:work:pro:v2",
                effort="high",
            )
        )
        await settled(live)
    [turn] = agent.turns
    assert turn.invocation.provider is app.providers.providers["work"]
    assert (turn.model, turn.effort) == ("pro:v2", "high")
    assert turn.invocation.conversation.model == "work:pro:v2"
    assert await app.users.saved_preferences(CONSOLE_USER_ID) == {}


async def test_a_followup_steers_the_running_trunkline_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(SrtHabitat, "prepare", prepare_mounts)
    octomate = Octomate(
        config=OctomateConfig.model_validate(
            {
                "habitats": {
                    "native": {"type": "native"},
                    "local-srt": {"type": "srt", "reh_dir": "/runtime"},
                }
            }
        )
    )
    octomate.dependency_overrides[current_user] = console_user
    agent = octomate.connect(WaitingAgent())
    channel = octomate.connect(
        FastapiTentacle(
            "trunkline",
            octomate,
            config=FastapiChannelConfig(agents=[agent.id]),
            managers=octomate.managers,
        )
    )
    await channel.probe()
    key = ThreadKey.model_validate(_console_address())
    url = "/api/threads/thread-1/messages"
    preferences = {"habitat": {"name": "local-srt", "mode": "hosted"}}
    async with (
        listening(octomate),
        octomate.nerves.events.subscribe(ThreadTopic(key)) as live,
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=octomate),
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
        asyncio.timeout(5),
    ):
        opening = await client.post(
            url, json={"text": "Start", "agents": {agent.id: preferences}}
        )
        assert opening.status_code == 202, opening.text
        await agent.entered.wait()
        followup = await client.post(
            url,
            json={
                "text": "Adjust",
                "message_id": "m2",
                "agents": {agent.id: {"habitat": {"name": "native", "mode": "native"}}},
            },
        )
        assert followup.status_code == 202, followup.text
        invocation, prompt = await agent.received.get()
        assert invocation is agent.turns[0].invocation
        assert invocation.habitat.config is octomate.habitats.pool("local-srt").config
        assert isinstance(invocation.habitat, SrtHabitat)
        assert invocation.habitat.mode == "hosted"
        assert isinstance(prompt, str)
        assert prompt.endswith("#msg:m2:\nAdjust")
        thread = await a_loaded_thread(octomate.threads, key)
        assert [
            row.message_text for row in thread.messages if row.direction == "inbound"
        ] == ["Start", "Adjust"]
        agent.release.set()
        await settled(live)
        assert len(agent.turns) == 1

        next_turn = await client.post(url, json={"text": "Next"})
        assert next_turn.status_code == 202, next_turn.text
        await settled(live)
    assert len(agent.turns) == 2
    assert agent.turns[1].invocation.model == agent.runtime_model("test")
    assert agent.turns[1].invocation.habitat.mode == "native"
    assert isinstance(agent.turns[1].invocation.habitat, NativeHabitat)


@pytest.mark.parametrize(
    ("settings", "interrupt_requested"),
    [
        ({"model": f"inkling:{RECEPTION_MODEL}"}, False),
        ({"projects": [str(uuid7())]}, False),
        ({"worktree": False}, False),
        ({"permission_mode": "default"}, False),
        ({"effort": "high"}, False),
        ({}, True),
    ],
)
async def test_an_awake_thread_refuses_run_settings_or_input_during_interruption(
    settings: JsonObject,
    interrupt_requested: bool,
) -> None:
    octomate = Octomate()
    agent, _ = build_scripted_agent(["unused"])
    await _register(octomate, agent)

    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=octomate),
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        async with awake_on(octomate, _console_address()):
            key = ThreadKey.model_validate(_console_address())
            octomate.active_reflexes[key].interrupt_requested = interrupt_requested
            refused = await client.post(
                "/api/threads/thread-1/messages",
                json={"text": "hi there", **settings},
            )

    assert refused.status_code == 409
    assert refused.json()["detail"] == "A turn is still running in this thread."
    assert (await octomate.threads.list_thread(user_id=CONSOLE_USER_ID)).total == 0


async def test_a_live_socket_names_one_thread(in_memory_engine: AsyncEngine) -> None:
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent)

    for query in (
        "",
        f"thread_id={uuid7()}",
        f"thread_id={CONSOLE_USER_ID}&thread_key=thread-1",
    ):
        socket = ConsoleSocket(octomate, query)
        refused = await socket.outbound.get()
        await socket.task
        assert refused["type"] == "websocket.close"
        assert refused["code"] == 1008


async def test_directive_streams_native_events(
    octomate: Octomate,
) -> None:
    agent, _ = build_scripted_agent(["all done!"])
    channel = await _register(octomate, agent)

    payload = await _post(channel, "hi there")
    kinds = [event["event_kind"] for event in payload]

    assert "part_start" in kinds
    assert kinds[-3:] == ["run_result", "run_ended", "reflex_phase_changed"]
    assert "run_error" not in kinds
    assert "all done!" in _streamed_text(payload)
    assert payload[-1]["phase"] == "finalizing"
    run_result = payload[-3]
    usage = run_result["usage"]
    assert isinstance(usage, dict)
    requests = usage["requests"]
    assert isinstance(requests, int)
    assert requests >= 1


async def test_directive_streams_every_text_delta(
    octomate: Octomate,
) -> None:
    """A token-streaming reply must reach the console in full — not just the
    first token before the model's FinalResultEvent."""
    tokens = ["Another", " day", " dawns", " bright", "."]

    async def stream_text(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str]:
        for token in tokens:
            yield token

    agent: Agent[AgentDeps, InklingOutput] = Agent(
        FunctionModel(stream_function=stream_text, model_name="scripted"),
        deps_type=AgentDeps,
        output_type=[str, list[MessageSegment], DeferredToolRequests],
        system_prompt=SYSTEM_PROMPT,
    )
    channel = await _register(octomate, agent)

    payload = await _post(channel, "write a poem")

    assert _streamed_text(payload) == "".join(tokens)


async def test_directive_records_chat_ledger(
    octomate: Octomate,
) -> None:
    """The console follows the channel pattern: the inbound directive and the
    agent reply land in the shared thread ledger, not a separate history path."""
    agent, _ = build_scripted_agent(["all done!"])
    channel = await _register(octomate, agent)

    await _post(channel, "hi there")

    thread = await a_loaded_thread(octomate.threads, _console_address())
    messages = list(thread.messages)
    inbound = [message for message in messages if message.direction == "inbound"]
    outbound = [message for message in messages if message.direction == "outbound"]

    assert [message.message_text for message in inbound] == ["hi there"]
    assert [message.message_text for message in outbound] == ["all done!"]
    assert thread.active_agent_tentacle_id == "inkling"


async def test_final_reply_records_workspace_references_and_marks_missing_files(
    octomate: Octomate, tmp_path: Path
) -> None:
    project = a_project(tmp_path, owner_id=CONSOLE_USER_ID)
    octomate.workspaces.projects = await a_registry(project)
    (tmp_path / "welcome.txt").write_bytes(b"welcome")

    async def respond(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[DeltaToolCalls]:
        args = json.dumps(
            {
                "response": [
                    {"type": "text", "data": {"text": "Files"}},
                    {"type": "file", "data": {"file": "welcome.txt"}},
                    {"type": "file", "data": {"file": "missing.txt"}},
                ]
            }
        )
        yield {0: DeltaToolCall(name=info.output_tools[0].name, json_args=args)}

    agent: Agent[AgentDeps, InklingOutput] = Agent(
        FunctionModel(stream_function=respond, model_name="scripted"),
        deps_type=AgentDeps,
        output_type=[str, list[MessageSegment], DeferredToolRequests],
    )
    channel = await _register(octomate, agent)
    await _post(channel, "send files", projects=[project.id])
    thread = await a_loaded_thread(octomate.threads, _console_address())
    [reply] = [m for m in thread.messages if m.direction == "outbound"]
    _, sent, missing = reply.segments
    assert isinstance(sent, FileSegment)
    assert sent.data == HabitatFileData(
        thread_id=thread.id,
        volume_id=project.volume_id,
        relative_path=PurePosixPath("welcome.txt"),
    )
    assert isinstance(missing, TextSegment)
    assert missing.data["text"] == "[file unavailable]"


@pytest.mark.parametrize(
    ("text", "image_only"), [("inspect these", False), ("", False), ("", True)]
)
async def test_uploaded_attachments_survive_directive_dispatch_and_history(
    octomate: Octomate, text: str, image_only: bool
) -> None:
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=octomate),
        base_url="http://test",
        headers={"X-Octomate-Request": "1"},
    ) as client:
        ids: list[str] = []
        for name, content, media_type in (
            ("notes.txt", b"exact file contents", "text/plain"),
            ("image.png", b"image contents", "image/png"),
        ):
            if image_only and media_type != "image/png":
                continue
            uploaded = await client.post(
                "/api/files", files={"file": (name, content, media_type)}
            )
            assert uploaded.status_code == 201, uploaded.text
            file_id = uploaded.json()["id"]
            ids.append(file_id)
            assert (
                await client.get(f"/api/files/{file_id}/content")
            ).content == content
        response = await _send(
            client, octomate, "thread-1", {"text": text, "attachment_ids": ids}
        )
        assert response.status_code == 202, response.text
        thread = await a_loaded_thread(octomate.threads, _console_address())
        inbound = next(m for m in thread.messages if m.direction == "inbound")
        assert [
            str(segment.data.file_id)
            for segment in inbound.segments
            if isinstance(segment, FileSegment)
            and isinstance(segment.data, StoredFileData)
        ] == ids
        assert any(m.direction == "outbound" for m in thread.messages)
        if not image_only:
            assert any(
                "exact file contents" == path.read_text()
                for path in octomate.volumes.host_storage.root.glob(
                    "**/attachments/**/notes.txt"
                )
            )


@pytest.mark.parametrize("max_files", [2, 1])
async def test_directive_counts_distinct_preuploaded_files_without_summing_bytes(
    octomate: Octomate, max_files: int
) -> None:
    octomate.files.config = FileConfig.model_validate(
        {"max_files_per_message": max_files, "max_message_size": 6}
    )
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=octomate),
        base_url="http://test",
        headers={"X-Octomate-Request": "1"},
    ) as client:
        ids = []
        for content in (b"1234", b"567"):
            uploaded = await client.post(
                "/api/files", files={"file": ("notes.txt", content)}
            )
            assert uploaded.status_code == 201
            ids.append(uploaded.json()["id"])
        response = await _send(
            client,
            octomate,
            "budget",
            {"text": "read", "attachment_ids": [*ids, ids[0]]},
        )
        assert response.status_code == 202, response.text
        thread = await a_loaded_thread(octomate.threads, _console_address("budget"))
        inbound = next(m for m in thread.messages if m.direction == "inbound")
        assert inbound.message_text == "read"
        assert any(m.direction == "outbound" for m in thread.messages)
        attached = [s for s in inbound.segments if isinstance(s, FileSegment)]
        if max_files == 2:
            assert len(attached) == 2
        else:
            assert not attached
            assert not list(
                octomate.volumes.host_storage.root.glob("**/attachments/**/notes.txt")
            )
            for file_id in ids:
                assert (await client.get(f"/api/files/{file_id}")).status_code == 200


@pytest.mark.parametrize("foreign", [False, True])
async def test_directive_refuses_unavailable_attachments_before_dispatch(
    octomate: Octomate, foreign: bool
) -> None:
    agent, _ = build_scripted_agent(["must not run"])
    await _register(octomate, agent)
    file_id = uuid7()
    if foreign:
        owner = await a_user("other-attachment-owner")
        stored = await octomate.files.write(
            UploadFile(BytesIO(b"private"), filename="private.txt"), owner_id=owner.id
        )
        file_id = stored.id
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=octomate),
        base_url="http://test",
        headers={"X-Octomate-Request": "1"},
    ) as client:
        response = await client.post(
            "/api/threads/refused/messages",
            json={"text": "", "attachment_ids": [str(file_id)]},
        )
    assert response.status_code == 422
    assert "attachment is unavailable" in response.text
    assert (
        await octomate.threads.get(
            ThreadKey.model_validate(_console_address("refused"))
        )
        is None
    )


@pytest.mark.parametrize(("text", "with_reply"), [("Check these", True), ("", False)])
async def test_review_segments_reach_the_agent_and_history(
    octomate: Octomate, text: str, with_reply: bool
) -> None:
    agent, _ = build_scripted_agent(["first answer", "done"])
    channel = await _register(octomate, agent)
    await _post(channel, "first question")
    thread = await a_loaded_thread(octomate.threads, _console_address())
    target = next(row for row in thread.messages if row.direction == "outbound")
    reply: ReplyData | None = (
        {"id": str(target.id), "content": "first answer"} if with_reply else None
    )
    volume = str(uuid7())
    message_id = uuid7().hex
    notes: list[JsonObject] = [
        {
            "source": "git",
            "path": f"/{volume}/repo/app.py",
            "revision": "a..b",
            "git": {
                "volume": volume,
                "repository": "repo",
                "path": "app.py",
                "original": None,
                "scope": "unstaged",
            },
            "context": 3,
            "comment": "Keep the original",
            "range": {"side": "old", "start": 2, "end": 3, "excerpt": "one\ntwo"},
        },
        {
            "source": "file",
            "path": f"/{volume}/README",
            "revision": "1/2/3",
            "workspacePath": "/volumes/project/README",
            "comment": "Update the docs",
        },
        {
            "source": "agent",
            "path": "test.py",
            "revision": "edit-1",
            "time": "10:00",
            "comment": "",
            "range": {"side": "new", "start": 8, "end": 8, "excerpt": "test()"},
        },
    ]
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=octomate),
        base_url="http://test",
        headers={"X-Octomate-Request": "1"},
    ) as client:
        response = await _send(
            client,
            octomate,
            "thread-1",
            {"message_id": message_id, "text": text, "reviews": notes, "reply": reply},
        )
        assert response.status_code == 202, response.text
        page = await client.get(f"/api/threads/{thread.id}/conversations/messages")
    [(request, row)] = [
        (message, entry)
        for message in page.json()["items"]
        for entry in message["thread_messages"]
        if entry["platform_message_id"] == message_id
    ]
    if reply:
        assert row["reply_id"] == reply["id"]
        assert row["segments"][0] == {"type": "reply", "data": reply}
    else:
        assert not row["reply_id"]
        assert [s["type"] for s in row["segments"]] == ["review"] * len(notes)
    assert row["message_text"] == (text or None)
    assert [s["data"] for s in row["segments"] if s["type"] == "review"] == notes
    prompt = next(
        p["content"] for p in request["parts"] if p["part_kind"] == "user-prompt"
    )
    assert f"[Code review: repo/app.py:2-3 (unstaged old, volume {volume}" in prompt
    assert "> one\n> two\nKeep the original" in prompt
    assert "/volumes/project/README" in prompt
    assert "Update the docs" in prompt
    assert "test.py:8 (agent edit 10:00" in prompt
    assert "> test()" in prompt
    if reply:
        assert f"[reply: {reply['id']}] first answer" in prompt
    if text:
        assert text in prompt


async def test_directive_quotes_an_earlier_message(octomate: Octomate) -> None:
    agent, _ = build_scripted_agent(["first answer", "second answer"])
    channel = await _register(octomate, agent)
    await _post(channel, "first question")
    thread = await a_loaded_thread(octomate.threads, _console_address())
    target = next(row for row in thread.messages if row.direction == "outbound")
    reply: ReplyData = {"id": str(target.id), "content": "first answer"}

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=octomate),
        base_url="http://testserver",
        headers={"X-Octomate-Request": "1"},
    ) as client:
        response = await _send(
            client, octomate, "thread-1", {"text": "why?", "reply": reply}
        )
    assert response.status_code == 202
    thread = await a_loaded_thread(octomate.threads, _console_address())
    followup = next(row for row in thread.messages if row.message_text == "why?")
    assert followup.reply_id == reply["id"]
    assert followup.segments == [
        ReplySegment(data=reply),
        TextSegment(data={"text": "why?"}),
    ]


async def _register_routes(
    octomate: Octomate, agents: dict[str, Agent[AgentDeps, InklingOutput]]
) -> FastapiTentacle:
    octomate.dependency_overrides[current_user] = console_user
    receptions = []
    for agent_id, agent in agents.items():
        assert agent.model is not None
        octomate.connect(
            InklingTentacle(
                agent_id,
                octomate,
                config=inkling_config(RECEPTION_MODEL),
                agent=agent,
                models={RECEPTION_MODEL: agent.model},
                deps=octomate.managers,
            )
        )
        receptions.append(agent_id)
    channel = octomate.connect(
        FastapiTentacle(
            "trunkline",
            octomate,
            config=FastapiChannelConfig(agents=receptions),
            managers=octomate.managers,
        )
    )
    assert isinstance(channel, FastapiTentacle)
    await channel.probe()
    return channel


async def test_preferred_agent_only_sets_the_initial_implicit_route(
    octomate: Octomate,
) -> None:
    channel = await _register_routes(
        octomate,
        {"inkling": build_non_stream_agent(), "claude": build_non_stream_agent()},
    )
    await octomate.users.update_preferences(CONSOLE_USER_ID, {"agent": "claude"})
    await _post(channel, "one")
    await _post(
        channel,
        "explicit",
        thread_id="explicit",
        model=f"inkling{ROUTE_SEP}{RECEPTION_MODEL}",
    )
    await octomate.users.update_preferences(CONSOLE_USER_ID, {})
    await _post(channel, "two")
    await _post(channel, "default", thread_id="default")

    existing = await octomate.threads.ensure(_console_address())
    assert existing.active_agent_tentacle_id == "claude"
    assert len(existing.handoffs) == 1
    for key in ("explicit", "default"):
        thread = await octomate.threads.ensure(_console_address(key))
        assert thread.active_agent_tentacle_id == "inkling"


async def test_selected_route_routes_to_and_owns_the_chosen_agent(
    octomate: Octomate,
) -> None:
    inkling, _ = build_scripted_agent(["from inkling"])
    claude, _ = build_scripted_agent(["from claude"])
    channel = await _register_routes(octomate, {"inkling": inkling, "claude": claude})

    payload = await _post(channel, "hello", model=f"claude{ROUTE_SEP}{RECEPTION_MODEL}")

    assert "from claude" in _streamed_text(payload)
    thread = await octomate.threads.ensure(_console_address())
    assert thread.active_agent_tentacle_id == "claude"


async def test_unchanged_selection_does_not_re_handoff(
    in_memory_engine: AsyncEngine,
) -> None:
    octomate = Octomate()
    channel = await _register_routes(
        octomate,
        {"inkling": build_non_stream_agent(), "claude": build_non_stream_agent()},
    )
    selected = f"claude{ROUTE_SEP}{RECEPTION_MODEL}"

    await _post(channel, "one", model=selected)
    await _post(channel, "two", model=selected)

    thread = await octomate.threads.ensure(_console_address())
    assert [handoff.to_agent_tentacle_id for handoff in thread.handoffs] == ["claude"]


async def test_route_change_after_first_directive_is_refused(
    in_memory_engine: AsyncEngine,
) -> None:
    """The route is fixed once the thread has an owner — a mid-thread model
    switch busts the provider KV cache, so it needs a manual handoff."""
    octomate = Octomate()
    channel = await _register_routes(
        octomate,
        {"inkling": build_non_stream_agent(), "claude": build_non_stream_agent()},
    )

    await _post(channel, "one", model=f"claude{ROUTE_SEP}{RECEPTION_MODEL}")
    with pytest.raises(RouteLockedError, match="manual handoff"):
        await _post(channel, "two", model=f"inkling{ROUTE_SEP}{RECEPTION_MODEL}")

    thread = await octomate.threads.ensure(_console_address())
    assert [handoff.to_agent_tentacle_id for handoff in thread.handoffs] == ["claude"]


async def test_routes_offer_and_run_all_registered_agents(
    octomate: Octomate,
) -> None:
    inkling, _ = build_scripted_agent(["from inkling"])
    claude, _ = build_scripted_agent(["from claude"])
    channel = await _register_routes(
        octomate,
        {"inkling": inkling, "claude": claude},
    )
    channel.config.agents = ["claude"]

    preferences = await channel.managers.invocations.prepare(None, channel.agents, {})
    offered = [
        (agent_config.agent, agent_config.model)
        for agent_config in channel.routable_agents(preferences)
    ]

    assert offered == [("claude", RECEPTION_MODEL), ("inkling", RECEPTION_MODEL)]
    assert [
        (route.agent_id, route.model)
        for route in octomate.gateway.available_routes(
            octomate.channels, octomate.agents
        )[channel.id]
    ] == offered

    payload = await _post(
        channel, "hello", model=f"inkling{ROUTE_SEP}{RECEPTION_MODEL}"
    )

    assert [event["event_kind"] for event in payload[-3:]] == [
        "run_result",
        "run_ended",
        "reflex_phase_changed",
    ]
    assert "from inkling" in _streamed_text(payload)
    thread = await octomate.threads.ensure(_console_address())
    assert thread.active_agent_tentacle_id == "inkling"


@pytest.mark.parametrize("other_agents", [[], ["codex", "deepseek"]])
async def test_model_choices_keep_only_the_configured_entry_default(
    in_memory_engine: AsyncEngine,
    other_agents: list[str],
) -> None:
    octomate = Octomate()
    channel = FastapiTentacle(
        "trunkline",
        octomate,
        config=FastapiChannelConfig(agents=["claude"]),
        managers=octomate.managers,
    )
    octomate.connect(channel)
    for agent_id in [*other_agents, "claude"]:
        provider = "anthropic" if agent_id == "claude" else agent_id
        agent = FakeAgent(
            id=agent_id,
            octomate=octomate,
            injected_models={f"{provider}:future-model": "future-model"},
        )
        octomate.providers.register_models(agent_id, ModelCatalog(agent.catalog.models))
        octomate.connect(agent)
    await channel.probe()

    preferences = await channel.managers.invocations.prepare(None, channel.agents, {})
    assert [
        (route.agent, route.model) for route in channel.routable_agents(preferences)
    ] == [
        ("claude", None),
        ("claude", "anthropic:future-model"),
        *((agent_id, f"{agent_id}:future-model") for agent_id in other_agents),
    ]
    selected_route = f"claude{ROUTE_SEP}"
    reply = await _post(channel, "one", model=selected_route)
    await _post(channel, "two", model=selected_route)

    assert reply[-3]["output"] == "handled"
    assert [turn.model for turn in agent.turns] == [None, None]
    thread = await octomate.threads.ensure(_console_address())
    assert thread.active_model is None
    assert len(thread.handoffs) == 1


async def test_a_first_directive_files_the_thread_under_a_project(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    # A console thread has no directory of its own to be filed from, so the
    # operator's pick is the whole of how it gets one.
    inky = tmp_path / "inky"
    inky.mkdir()
    octomate = Octomate()
    other = await a_user("other")
    owned = a_project(inky, owner_id=CONSOLE_USER_ID)
    additional_root = tmp_path / "additional"
    additional_root.mkdir()
    additional = a_project(additional_root, owner_id=CONSOLE_USER_ID)
    octomate.workspaces.projects = await a_registry(
        a_project(tmp_path / "other", name="inky", owner_id=other.id),
        owned,
        additional,
    )
    agent, _ = build_scripted_agent(["done"])
    channel = await _register(octomate, agent)

    await _post(channel, "what is this repo?", projects=[owned.id, additional.id])

    thread = await octomate.threads.ensure(_console_address())
    project = await thread.project
    assert project is not None
    assert project.root == inky
    assert [project.id for project in await thread.additional_projects] == [
        additional.id
    ]


async def test_a_directive_naming_no_project_leaves_the_thread_a_chat(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    # None is a real answer, not a missing one: the thread is a chat, and its
    # agent works nowhere in particular.
    inky = tmp_path / "inky"
    inky.mkdir()
    octomate = Octomate()
    octomate.workspaces.projects = await a_registry(
        a_project(inky, owner_id=CONSOLE_USER_ID)
    )
    agent, _ = build_scripted_agent(["done"])
    channel = await _register(octomate, agent)

    await _post(channel, "just talk to me")

    thread = await octomate.threads.ensure(_console_address())
    assert await thread.project is None


async def test_a_directive_naming_an_unregistered_project_is_refused(
    in_memory_engine: AsyncEngine,
) -> None:
    # A typo would otherwise read as "no project", which is a real answer here.
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    channel = await _register(octomate, agent)

    with pytest.raises(ValueError, match="Selected project is unavailable"):
        await _post(channel, "hello", projects=[uuid7()])


async def test_a_directive_cannot_bind_another_owners_project(
    tmp_path: Path,
) -> None:
    octomate = Octomate()
    other = await a_user("other")
    private = a_project(tmp_path / "private", owner_id=other.id)
    octomate.workspaces.projects = await a_registry(private)
    agent, _ = build_scripted_agent(["done"])
    channel = await _register(octomate, agent)

    with pytest.raises(ValueError, match="Selected project is unavailable"):
        await _post(channel, "hello", projects=[private.id])

    assert (
        await octomate.threads.get(ThreadKey.model_validate(_console_address())) is None
    )


@pytest.mark.parametrize("worktree", [False, True])
async def test_a_new_thread_posted_by_the_console_carries_its_project(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    worktree: bool,
) -> None:
    """The whole path the console drives: pick a project, post the first directive
    to a fresh thread key, and read the thread back filed under it."""
    inky = tmp_path / "inky"
    inky.mkdir()
    octomate = Octomate()
    octomate.workspaces.projects = await a_registry(
        a_project(inky, owner_id=CONSOLE_USER_ID)
    )
    if worktree:
        habitat = NativeHabitat(mode="native")
        result = await habitat.run(
            ["git", "-C", str(inky), "init", "--template="], workdir=str(inky)
        )
        assert result.exit_code == 0, result.stderr
        result = await habitat.run(["git", "worktree", "add", "-h"], workdir=str(inky))
        if "relative-paths" not in result.stdout + result.stderr:
            pytest.skip("Git 2.48+ is required for session worktrees")
        result = await habitat.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "--allow-empty",
                "-m",
                "initial",
            ],
            workdir=str(inky),
        )
        assert result.exit_code == 0, result.stderr
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent)

    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        offered = (
            await client.get("/api/projects", params={"enabled": "true"})
        ).json()["items"]
        await _send(
            client,
            octomate,
            "trunkline-abc123",
            {
                "text": "what is this repo?",
                "projects": [offered[0]["id"]],
                "worktree": worktree,
            },
        )
        [listed] = (await client.get("/api/threads")).json()["items"]
        workspace = await client.get(
            "/api/threads",
            params={
                "project_id": json.dumps({"eq": offered[0]["id"]}),
                "kind": '{"eq":"thread"}',
                "active_agent_tentacle_id": '{"is_null":false}',
                "order_by": ["-updated_at", "-id"],
                "limit": 1,
            },
        )
        assert workspace.json()["items"] == [listed]
        filed = (await client.get(f"/api/threads/{listed['id']}/projects")).json()
        thread = await octomate.threads.get(
            uuid.UUID(listed["id"]), with_messages=False
        )
        assert thread is not None
        assert thread.worktree is worktree
        refused = await client.post(
            "/api/threads/trunkline-abc123/messages",
            json={"text": "change mode", "worktree": not worktree},
        )
        assert refused.status_code == 422

    assert filed[0]["name"] == "inky"
    assert filed[0]["root"] == str(inky)


async def test_the_permission_modes_endpoint_lists_each_agents_own_in_order(
    in_memory_engine: AsyncEngine,
) -> None:
    """The switcher steps through this list, so the order is part of the answer — and
    the default rides along, because a conversation declaring nothing is running under
    something and the console has no other way to know what.

    Only registered agents appear: a posture is stored on a conversation, and an agent
    nobody routes to has none to store it on. The tailed runtimes are absent for the
    same reason, which is what keeps their posture read-only in the console."""
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent)

    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        offered = (await client.get("/api/agents/permissions")).json()

    assert offered == {
        "inkling": {
            "modes": [
                {"value": mode, "name": mode, "description": None}
                for mode in ("default", "dontAsk", "bypassPermissions")
            ],
            "default": "default",
        }
    }


async def test_an_agent_that_did_not_start_leaves_the_others_listed(
    in_memory_engine: AsyncEngine,
) -> None:
    """DeepSeek learns its modes from the harness at start; one that failed to start
    has none to offer, and must not take every other agent's switcher down with it."""
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent)
    octomate.connect(
        DeepseekTentacle(octomate, config=DeepseekConfig(), deps=octomate.managers)
    )

    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        response = await client.get("/api/agents/permissions")

    assert response.status_code == 200
    assert list(response.json()) == ["inkling"]


async def test_the_configured_default_is_what_the_endpoint_reports(
    in_memory_engine: AsyncEngine,
) -> None:
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent, permission_mode="dontAsk")

    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        offered = (await client.get("/api/agents/permissions")).json()

    assert offered["inkling"]["default"] == "dontAsk"


async def test_a_posture_rides_the_first_directive_then_switches_on_the_row(
    in_memory_engine: AsyncEngine,
) -> None:
    """The whole path the console drives: a thread with no row yet carries its
    posture on the directive that creates it, and every switch after that is a
    PATCH of the conversation that now remembers it."""
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done", "done again"])
    await _register(octomate, agent)
    route = f"inkling{ROUTE_SEP}{RECEPTION_MODEL}"

    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        await _send(
            client,
            octomate,
            "trunkline-abc123",
            {"text": "get on with it", "model": route, "permission_mode": "dontAsk"},
        )
        [listed] = (await client.get("/api/threads")).json()["items"]
        [opened] = (
            await client.get(f"/api/threads/{listed['id']}/conversations")
        ).json()
        assert opened["permission_mode"] == "dontAsk"

        switched = await client.patch(
            f"/api/threads/conversations/{opened['id']}/permission-mode",
            json={"permission_mode": "bypassPermissions"},
        )
        [reread] = (
            await client.get(f"/api/threads/{listed['id']}/conversations")
        ).json()

    assert switched.status_code == 200
    assert switched.json()["permission_mode"] == "bypassPermissions"
    assert reread["permission_mode"] == "bypassPermissions"


async def test_a_posture_from_another_providers_vocabulary_is_refused(
    in_memory_engine: AsyncEngine,
) -> None:
    """`user_review` is a real posture — Codex's. On an inkling conversation it is
    refused where it is written, rather than ignored at the run."""
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent)
    route = f"inkling{ROUTE_SEP}{RECEPTION_MODEL}"

    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        await _send(
            client, octomate, "trunkline-abc123", {"text": "hello", "model": route}
        )
        [listed] = (await client.get("/api/threads")).json()["items"]
        [opened] = (
            await client.get(f"/api/threads/{listed['id']}/conversations")
        ).json()
        refused = await client.patch(
            f"/api/threads/conversations/{opened['id']}/permission-mode",
            json={"permission_mode": "user_review"},
        )
        unknown = await client.patch(
            f"/api/threads/conversations/{uuid7()}/permission-mode",
            json={"permission_mode": "default"},
        )

    assert refused.status_code == 422
    assert "not one of inkling's modes" in refused.json()["detail"]
    assert unknown.status_code == 404


@pytest.mark.parametrize("explicit", [False, True])
async def test_user_agent_defaults_apply_only_to_omitted_choices(
    octomate: Octomate, explicit: bool
) -> None:
    seen: list[ThinkingLevel | None] = []

    async def respond(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str]:
        seen.append(info.model_request_parameters.thinking)
        yield "done"

    def model(name: str) -> FunctionModel:
        return FunctionModel(
            stream_function=respond,
            model_name=name,
            profile=ModelProfile(supports_thinking=True),
        )

    await _register(
        octomate,
        Agent(
            model("first"),
            deps_type=AgentDeps,
            output_type=[str, DeferredToolRequests],
        ),
    )
    agent = octomate.agents["inkling"]
    override_model(agent, "other", runtime=model("second"))
    agent.deps.providers.register_models(
        agent.id,
        replace(
            agent.catalog,
            models={
                name: ModelMeta("Test", efforts=("low", "high"), default_effort="high")
                for name in agent.catalog.models
            },
        ),
    )
    octomate.invocations.register(agent)
    defaults = octomate.users.defaults["agents"][agent.id]
    assert defaults["model"] == RECEPTION_MODEL
    assert defaults["permission_mode"] == "default"
    assert defaults["efforts"] == {RECEPTION_MODEL: "high", "other": "high"}
    preferences = {
        "agents": {
            "inkling": {
                "model": "other",
                "permission_mode": "dontAsk",
                "efforts": {RECEPTION_MODEL: "high", "other": "low"},
            }
        }
    }
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=octomate),
        base_url="http://testserver",
        headers={"X-Octomate-Request": "1"},
    ) as client:
        path = "/api/system/profile/preferences"
        assert (await client.put(path, json=preferences)).status_code == 204
        assert (await client.get(path)).json() == preferences
        response = await _send(
            client,
            octomate,
            "defaults",
            {
                "text": "hello",
                "model": f"inkling:{RECEPTION_MODEL}" if explicit else None,
                "permission_mode": "default" if explicit else None,
                "effort": "low" if explicit else None,
            },
        )
        assert response.status_code == 202
        [thread] = (await client.get("/api/threads")).json()["items"]
        [opened] = (
            await client.get(f"/api/threads/{thread['id']}/conversations")
        ).json()
        assert opened["model"] == (RECEPTION_MODEL if explicit else None)
        assert (await client.put(path, json={})).status_code == 204
        follow_up = await _send(client, octomate, "defaults", {"text": "continue"})
        assert follow_up.status_code == 202
    conversation = await octomate.conversations.get(uuid.UUID(opened["id"]))
    run, continued = conversation.runs
    assert run.model_name == ("first" if explicit else "second")
    assert run.permission_mode == ("default" if explicit else "dontAsk")
    assert continued.model_name == "first"
    assert continued.permission_mode == "default"
    assert seen == ["low", "low" if explicit else "high"]
    assert conversation.model == (RECEPTION_MODEL if explicit else None)
    assert conversation.effort == ("low" if explicit else None)
    assert conversation.permission_mode == ("default" if explicit else None)
    assert agent.catalog.default_model == RECEPTION_MODEL
    assert agent.default_permission_mode == "default"


@pytest.mark.parametrize("effort", [None, "high", "invalid"])
async def test_first_directive_applies_effort_to_its_first_run(
    octomate: Octomate, effort: str | None
) -> None:
    seen: list[ThinkingLevel | None] = []

    async def respond(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str]:
        seen.append(info.model_request_parameters.thinking)
        yield "done"

    agent: Agent[AgentDeps, InklingOutput] = Agent(
        FunctionModel(
            stream_function=respond,
            model_name="scripted",
            profile=ModelProfile(supports_thinking=True),
        ),
        deps_type=AgentDeps,
        output_type=[str, DeferredToolRequests],
        system_prompt=SYSTEM_PROMPT,
    )
    await _register(octomate, agent)
    inkling = octomate.agents["inkling"]
    override_model(inkling, RECEPTION_MODEL, meta=ModelMeta("Test", efforts=("high",)))
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=octomate),
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        response = await _send(
            client,
            octomate,
            "first-effort",
            {"text": "hello", "model": f"inkling:{RECEPTION_MODEL}", "effort": effort},
        )
        assert response.status_code == (422 if effort == "invalid" else 202)
        if effort == "invalid":
            assert seen == []
            return
        [thread] = (await client.get("/api/threads")).json()["items"]
        [conversation] = (
            await client.get(f"/api/threads/{thread['id']}/conversations")
        ).json()
    assert seen == [effort]
    assert conversation["effort"] == effort


@pytest.mark.parametrize(
    ("path", "body"),
    [("permission-mode", {"permission_mode": None}), ("effort", {"effort": "high"})],
)
async def test_conversation_settings_resolve_defaults_through_injected_manager(
    in_memory_engine: AsyncEngine, path: str, body: dict[str, str | None]
) -> None:
    app = Octomate()
    channel = await _register(app, build_non_stream_agent())
    await _post(channel, "hello")
    thread = await app.threads.ensure(_console_address())
    [conversation] = thread.conversations
    invocations = Mock(
        resolve=AsyncMock(side_effect=ValueError("Unavailable provider"))
    )
    app.dependency_overrides[invocation_manager] = lambda: invocations
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="http://testserver",
        headers={"X-Octomate-Request": "1"},
    ) as client:
        response = await client.patch(
            f"/api/threads/conversations/{conversation.id}/{path}", json=body
        )
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "Unavailable provider"
    invocations.resolve.assert_awaited_once_with(app.agents["inkling"], CONSOLE_USER_ID)


async def test_an_effort_set_mid_thread_stays_on_the_row_until_cleared(
    in_memory_engine: AsyncEngine,
) -> None:
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent)
    inkling = octomate.agents["inkling"]
    override_model(
        inkling, RECEPTION_MODEL, meta=ModelMeta(description="test", efforts=("high",))
    )
    route = f"inkling{ROUTE_SEP}{RECEPTION_MODEL}"

    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        await _send(
            client, octomate, "trunkline-abc123", {"text": "hello", "model": route}
        )
        [listed] = (await client.get("/api/threads")).json()["items"]
        conversations = f"/api/threads/{listed['id']}/conversations"
        [opened] = (await client.get(conversations)).json()
        effort = f"/api/threads/conversations/{opened['id']}/effort"
        raised = await client.patch(effort, json={"effort": "high"})
        [reread] = (await client.get(conversations)).json()
        cleared = await client.patch(effort, json={"effort": None})

    assert opened["effort"] is None
    assert raised.status_code == 200
    assert raised.json()["effort"] == "high"
    assert reread["effort"] == "high"
    assert cleared.json()["effort"] is None


async def test_an_effort_the_route_does_not_claim_is_refused(
    in_memory_engine: AsyncEngine,
) -> None:
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent)
    inkling = octomate.agents["inkling"]
    override_model(
        inkling,
        RECEPTION_MODEL,
        meta=ModelMeta(description="test", efforts=("low", "medium")),
    )
    route = f"inkling{ROUTE_SEP}{RECEPTION_MODEL}"

    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        await _send(
            client, octomate, "trunkline-abc123", {"text": "hello", "model": route}
        )
        [listed] = (await client.get("/api/threads")).json()["items"]
        [opened] = (
            await client.get(f"/api/threads/{listed['id']}/conversations")
        ).json()
        refused = await client.patch(
            f"/api/threads/conversations/{opened['id']}/effort",
            json={"effort": "xhigh"},
        )
        unknown = await client.patch(
            f"/api/threads/conversations/{uuid7()}/effort", json={"effort": "low"}
        )

    assert refused.status_code == 422
    assert "does not take effort 'xhigh'" in refused.json()["detail"]
    assert unknown.status_code == 404


async def test_a_posture_with_no_agent_to_read_it_is_refused(
    in_memory_engine: AsyncEngine,
) -> None:
    # The vocabularies do not overlap, so storing one against a thread nothing has
    # routed would be picking a provider on the operator's behalf.
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    channel = await _register(octomate, agent)

    with pytest.raises(ValueError, match="routed to none"):
        await channel.handle_directive(
            FastapiDirective(
                user=console_user(),
                thread_id="thread-1",
                text="hello",
                permission_mode="dontAsk",
            )
        )


async def test_the_agents_endpoint_keeps_the_models_routes_drops(
    in_memory_engine: AsyncEngine,
) -> None:
    octomate = Octomate()
    inkling, _ = build_scripted_agent(["from inkling"])
    claude, _ = build_scripted_agent(["from claude"])
    channel = await _register_routes(octomate, {"inkling": inkling, "claude": claude})
    channel.config.agents = ["claude"]

    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        listed = (await client.get("/api/agents")).json()

    assert [agent["id"] for agent in listed] == ["inkling", "claude"]
    # /routes answers the composer with the entry agent's default alone; the page
    # asks what the instance is made of, so every agent keeps its whole catalog.
    assert all(
        [route["model"] for route in agent["routes"]] == [RECEPTION_MODEL]
        for agent in listed
    )
    assert all(agent["default_model"] == RECEPTION_MODEL for agent in listed)
    assert all(agent["driven_sessions"] == 0 for agent in listed)
    assert all(agent["native_sessions"] == 0 for agent in listed)


async def test_codex_options_match_sbx_credentials_at_dispatch() -> None:
    sbx = {"type": "sbx", "image": "example.org/octomate@sha256:" + "a" * 64}
    config = OctomateConfig.model_validate(
        {
            "habitats": {"managed": sbx},
            "providers": [{"type": "openai", "name": "team", "api_key": "synthetic"}],
            "tentacles": {"codex": {"type": "codex", "habitat": {"name": "managed"}}},
        }
    )
    app = Octomate(config=config)
    app.connect(build_tentacle("codex", config.tentacles["codex"], app))
    app.dependency_overrides[current_user] = console_user
    channel = FastapiTentacle(
        "trunkline",
        app,
        config=FastapiChannelConfig(agents=["codex"]),
        managers=app.managers,
    )
    app.connect(channel)
    await channel.probe()
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.get("/api/agents/options")
    assert response.status_code == 200
    (catalog,) = response.json()["codex"]["catalogs"]
    choices = catalog["choices"]
    assert len(choices) == 4
    assert {
        (c["habitat"]["name"], c["habitat"]["mode"], c.get("provider")) for c in choices
    } == {
        ("managed", "hosted", None),
        ("managed", "workspace", None),
        ("managed", "hosted", "team"),
        ("managed", "workspace", "team"),
    }
    app.invocations.validate(
        app.agents["codex"],
        AgentPreferences(habitat=HabitatPreferences(name="managed", mode="hosted")),
    )
    assert all(not pool.residences for pool in app.habitats.pools.values())


@pytest.mark.parametrize(
    "stale",
    [
        AgentPreferences(provider="removed"),
        AgentPreferences(habitat=HabitatPreferences(name="tools", mode="hosted")),
    ],
)
async def test_agent_options_list_deployment_choices_independently_of_saved_preferences(
    in_memory_engine: AsyncEngine,
    stale: AgentPreferences,
) -> None:
    config = OctomateConfig.model_validate(
        {
            "habitats": {
                "native": {"type": "native"},
                "tools": {
                    "type": "srt",
                    "reh_dir": "/runtime",
                    "modes": ["workspace", "hosted", "workspace", "hosted"],
                },
                "isolated": {"type": "srt", "reh_dir": "/runtime", "modes": ["hosted"]},
            },
            "providers": [
                {
                    "name": name,
                    "type": "openai",
                    "auth": {"type": "api_key", "key": "secret"},
                }
                for name in ("team", "other")
            ]
            + [
                {"name": "dsh-key", "type": "deepseek", "api_key": "synthetic"},
                {"name": "dsh-empty", "type": "deepseek"},
                {"name": "unconfigured", "type": "openai"},
                {"name": "messages", "type": "anthropic", "api_key": "synthetic"},
                {"name": "empty", "type": "anthropic"},
                {
                    "name": "local",
                    "type": "anthropic",
                    "api_key": "synthetic",
                    "base_url": "http://localhost:5000",
                    "models": {"local-model": {}},
                },
            ],
            "tentacles": {
                "codex": {"type": "codex"},
                "claude": {"type": "claude"},
                "deepseek": {"type": "deepseek"},
                "external": {
                    "type": "acp_agent",
                    "provider": {"command": "unused-agent"},
                },
            },
        }
    )
    app = Octomate(config=config)
    for name, settings in config.tentacles.items():
        app.connect(build_tentacle(name, settings, app))
    agent, _ = build_scripted_agent(["done"])
    await _register(app, agent)
    app.agents["inkling"].config = inkling_config(
        "team:first", "team:second", RECEPTION_MODEL, "openai-chat:third"
    )
    await app.users.update_preferences(CONSOLE_USER_ID, {"agents": {"codex": stale}})
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.get("/api/agents/options")

    assert response.status_code == 200
    native = {"habitat": {"name": "native", "mode": "native"}}
    workspace = {"habitat": {"name": "tools", "mode": "workspace"}}
    hosted = {"habitat": {"name": "tools", "mode": "hosted"}}
    isolated = {"habitat": {"name": "isolated", "mode": "hosted"}}
    no_workspace = {
        **workspace,
        "reason": "Agent 'claude' does not support workspace mode.",
    }
    expected = {
        "codex": {
            "default": {**native, "permission_mode": "user_review"},
            "unavailable": [
                {
                    **hosted,
                    "reason": "Hosted codex requires nested OS sandbox support in 'tools'",
                },
                {
                    **isolated,
                    "reason": "Hosted codex requires nested OS sandbox support in 'isolated'",
                },
            ],
            "choices": [
                native,
                {**native, "provider": "team"},
                {**native, "provider": "other"},
                workspace,
                {**workspace, "provider": "team"},
                {**workspace, "provider": "other"},
            ],
        },
        "claude": {
            "default": native,
            "unavailable": [no_workspace],
            "choices": [
                native,
                {**native, "provider": "messages"},
                hosted,
                {**hosted, "provider": "messages"},
                isolated,
                {**isolated, "provider": "messages"},
            ],
        },
        "deepseek": {
            "default": native,
            "unavailable": [
                {
                    **hosted,
                    "reason": "Hosted deepseek requires TCP port publishing in 'tools'",
                },
                {
                    **isolated,
                    "reason": "Hosted deepseek requires TCP port publishing in 'isolated'",
                },
            ],
            "choices": [
                native,
                {**native, "provider": "dsh-key"},
                workspace,
                {**workspace, "provider": "dsh-key"},
            ],
        },
        "external": {
            "default": native,
            "choices": [native],
            "unavailable": [
                {
                    **workspace,
                    "reason": "Agent 'external' does not support workspace mode.",
                },
                {
                    **hosted,
                    "reason": "Hosted external requires nested OS sandbox support in 'tools'",
                },
                {
                    **isolated,
                    "reason": "Hosted external requires nested OS sandbox support in 'isolated'",
                },
            ],
        },
        "inkling": {
            "default": {
                **native,
                "model": RECEPTION_MODEL,
                "permission_mode": "default",
            },
            "choices": [native, workspace],
            "unavailable": [
                {**hosted, "reason": "Agent 'inkling' does not support hosted mode."},
                {**isolated, "reason": "Agent 'inkling' does not support hosted mode."},
            ],
            "model_providers": ["team", "deepseek", "openai"],
        },
    }
    actual = response.json()
    local = actual["claude"]["catalogs"].pop()
    assert local["choices"] == [{**native, "provider": "local"}]
    assert no_workspace in local["unavailable"]
    https = {"provider": "local", "reason": "claude hosted providers require HTTPS"}
    assert {**hosted, **https} in local["unavailable"]
    assert {**isolated, **https} in local["unavailable"]
    for name, options in expected.items():
        (catalog,) = actual[name].pop("catalogs")
        for field in ("choices", "unavailable"):
            entries = options.pop(field)
            assert isinstance(entries, list)
            assert sorted(catalog[field], key=json.dumps) == sorted(
                entries, key=json.dumps
            )
    assert actual == expected
    with pytest.raises(ValueError, match="Update or clear your saved preferences"):
        await app.invocations.resolve(app.agents["codex"], CONSOLE_USER_ID)
    assert await app.users.saved_preferences(CONSOLE_USER_ID) == {
        "agents": {"codex": stale}
    }
    assert all(not pool.residences for pool in app.habitats.pools.values())


@pytest.mark.parametrize(
    "identity",
    [
        {"type": "codex", "account_id": "private-account"},
        {"type": "chatgpt", "client_id": "private-client"},
    ],
)
async def test_providers_list_only_public_fields_without_native_cli_agents(
    in_memory_engine: AsyncEngine,
    identity: dict[str, str],
) -> None:
    config = OctomateConfig.model_validate(
        {
            "providers": [
                {
                    "name": "glm",
                    "type": "openai-chat",
                    "description": "Team gateway",
                    "source": "personal",
                    "base_url": "https://user:secret@glm.example:8443/api/v1?key=private#token",
                    "auth": {"type": "api_key", "key": "private-test-key"},
                },
                {"name": "work", "type": "openai-chat"},
                {
                    "name": "subscription",
                    "type": "openai",
                    "auth": {
                        **identity,
                        "access_token": "private-access",
                        "refresh_token": "private-refresh",
                    },
                },
            ]
        }
    )
    octomate = Octomate(config=config)
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=octomate),
        base_url="http://testserver",
        headers={"X-Octomate-Request": "1"},
    ) as client:
        response = await client.get("/api/agents/providers")

    assert response.status_code == 200
    assert response.json() == [
        {
            "name": "glm",
            "type": "openai-chat",
            "api_format": "openai-chat",
            "description": "Team gateway",
            "source": "operator",
            "auth_type": "api_key",
            "base_url": "https://glm.example:8443/api/v1",
        },
        {
            "name": "work",
            "type": "openai-chat",
            "api_format": "openai-chat",
            "description": None,
            "source": "operator",
            "auth_type": None,
            "base_url": None,
        },
        {
            "name": "subscription",
            "type": "openai",
            "api_format": "openai-responses",
            "description": None,
            "source": "operator",
            "auth_type": "oauth",
            "base_url": None,
        },
    ]


@pytest.mark.parametrize(
    ("shared", "probed"),
    [
        ([], []),
        (["codex"], ["codex"]),
        (["claude", "deepseek"], ["claude"]),
        (["codex", "claude", "deepseek"], ["claude", "codex"]),
    ],
)
async def test_host_providers_are_discovered_once_at_startup(
    monkeypatch: pytest.MonkeyPatch, shared: list[str], probed: list[str]
) -> None:
    for name in shared:
        monkeypatch.setenv(
            f"OCTOMATE__TENTACLES__{name.upper()}__HOST_PROVIDER", "true"
        )
    config = OctomateConfig.model_validate(
        {
            "providers": [{"name": "work", "type": "openai"}],
            "tentacles": {
                "codex": {"type": "codex"},
                "claude": {"type": "claude"},
                "deepseek": {"type": "deepseek", "enabled": False},
            },
        }
    )
    calls: list[str] = []

    def probe(agent: AgentConfig) -> AgentProbeResult:
        calls.append(agent.type)
        if agent.type == "codex":
            return AgentProbeResult(
                "credentials detected",
                HostProvider(
                    "codex",
                    "openai-responses",
                    "oauth",
                    HttpUrl("https://proxy.example/v1"),
                ),
            )
        return AgentProbeResult("signed out")

    app = Octomate(config=config)
    for name, settings in config.tentacles.items():
        if isinstance(settings, AgentConfig) and settings.enabled:
            monkeypatch.setattr(type(settings), "probe_host_provider", probe)
            app.connect(FakeAgent(id=name, octomate=app)).config = settings
    agent, _ = build_scripted_agent(["done"])
    await _register(app, agent)
    async with (
        app.lifespan(app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        assert sorted(calls) == probed
        if "codex" in probed:
            app.providers.discovered["codex"].name = "work"
        first = await client.get("/api/agents/providers")
        second = await client.get("/api/agents/providers")
        options = (await client.get("/api/agents/options")).json()
    assert options["codex"].get("agent_provider") == (
        "work" if "codex" in probed else None
    )
    assert "agent_provider" not in options["claude"]
    assert "provider" not in options["codex"]["default"]
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert len(calls) == len(probed)
    assert [item.name for item in config.providers] == ["work"]
    assert first.json()[0]["name"] == "work"
    assert first.json()[0]["type"] == "openai"
    host = {
        "name": "octomate-codex",
        "agent_id": "codex",
        "display_name": "work",
        "type": "host",
        "api_format": "openai-responses",
        "description": "Detected on the server host for codex.",
        "source": "operator",
        "auth_type": "oauth",
        "base_url": "https://proxy.example/v1",
    }
    assert first.json()[1:] == ([host] if "codex" in probed else [])


async def test_providers_include_the_adapter_reported_by_acp(
    octomate: Octomate, custom_provider: AcpProvider
) -> None:
    adapter = octomate.connect(
        build_tentacle("external", AcpAgentConfig(provider=custom_provider), octomate)
    )
    await _register(octomate, build_non_stream_agent())
    await octomate.providers.discover_host_providers(octomate.agents)
    async with (
        adapter,
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=octomate), base_url="http://testserver"
        ) as client,
    ):
        options = (await client.get("/api/agents/options")).json()
        providers = (await client.get("/api/agents/providers")).json()

    assert options["external"]["agent_provider"] == "scripted"
    assert providers == [
        {
            "name": "octomate-external",
            "agent_id": "external",
            "display_name": "scripted",
            "type": "host",
            "source": "operator",
            "description": "Detected on the server host for external.",
            "api_format": None,
            "auth_type": None,
            "base_url": None,
        }
    ]


async def test_the_agents_endpoint_reports_each_routes_effort_vocabulary(
    in_memory_engine: AsyncEngine,
) -> None:
    octomate = Octomate()
    inkling, _ = build_scripted_agent(["from inkling"])
    await _register_routes(octomate, {"inkling": inkling})
    tentacle = octomate.agents["inkling"]
    tentacle.config = InklingConfig.model_validate(
        {"models": [{"name": RECEPTION_MODEL}], "icon_url": "/agent-icons/custom.svg"}
    )
    tentacle.deps.providers.register_models(
        tentacle.id,
        replace(
            tentacle.catalog,
            models={
                RECEPTION_MODEL: ModelMeta("triage and reply", efforts=("low", "high"))
            },
        ),
    )

    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        [listed] = (await client.get("/api/agents")).json()

    assert listed["icon_url"] == "/agent-icons/custom.svg"
    assert listed["routes"] == [
        {
            "agent_id": "inkling",
            "model": RECEPTION_MODEL,
            "meta": {
                "description": "triage and reply",
                "efforts": ["low", "high"],
                "default_effort": None,
            },
        }
    ]


async def test_a_model_without_thinking_support_has_no_effort_controls(
    in_memory_engine: AsyncEngine,
) -> None:
    octomate = Octomate()
    inkling, _ = build_scripted_agent(["from inkling"])
    await _register_routes(octomate, {"inkling": inkling})

    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        [listed] = (await client.get("/api/agents")).json()

    # Inkling serves the model's metadata even without configured descriptions.
    assert listed["routes"][0]["meta"]["efforts"] == []
    assert listed["routes"][0]["meta"]["description"] == "scripted"


async def test_the_profile_endpoint_answers_identity_and_channels(
    in_memory_engine: AsyncEngine,
) -> None:
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent)
    async with async_session() as session:
        session.add(
            UserProfile(
                channel_tentacle_id="slack",
                channel_user_id="U1",
                name="Operator",
                user_id=CONSOLE_USER_ID,
            )
        )
        await session.commit()

    async with async_session() as session:
        user = await session.get(User, CONSOLE_USER_ID)
    assert user is not None
    octomate.dependency_overrides[current_user] = lambda: user

    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        listed = (await client.get("/api/system/profile")).json()

    assert listed["user"]["username"] == "operator"
    assert [
        (profile["channel_tentacle_id"], profile["channel_user_id"])
        for profile in listed["profiles"]
    ] == [("slack", "U1")]
    # The profile rows carry their channel identity, not the account they hang off.
    assert "user" not in listed["profiles"][0]


async def test_the_profile_endpoint_does_not_treat_uninstalled_connectors_as_grants(
    in_memory_engine: AsyncEngine,
) -> None:
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent)
    octomate.oauth.register(OAuthConnector(id="github", flows=[FakeDeviceFlow()]))

    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        listed = (await client.get("/api/system/profile")).json()

    assert listed["mcps"] == []


async def test_profile_oauth_status_belongs_to_each_users_installation(
    in_memory_engine: AsyncEngine,
) -> None:
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent)
    octomate.oauth.register(OAuthConnector(id="github", flows=[FakeDeviceFlow()]))
    other = User(username="other")
    mcps = [
        OAuthMcp(
            user_id=user_id,
            name=name,
            namespace=f"personal/{name}",
            url="https://mcp.example/mcp",
            tentacle_id="github",
            enabled=name != "work",
        )
        for user_id, name in [
            (CONSOLE_USER_ID, "home"),
            (CONSOLE_USER_ID, "work"),
            (CONSOLE_USER_ID, "new"),
            (other.id, "other"),
        ]
    ]
    async with async_session() as session:
        session.add(other)
        await session.commit()
        for mcp in mcps:
            session.add(mcp)
        session.add(
            NoAuthMcp(
                user_id=CONSOLE_USER_ID,
                name="public",
                namespace="personal/public",
                url="https://public.example/mcp",
            )
        )
        await session.commit()
        for mcp in (mcps[0], mcps[1], mcps[3]):
            session.add(
                OAuthConnection(
                    user_id=mcp.user_id,
                    connector_id="github",
                    mcp_id=mcp.id,
                    status="invalid" if mcp.name == "work" else "active",
                    encrypted_tokens=b"secret-token",
                )
            )
        await session.commit()

    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=octomate),
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        response = await client.get("/api/system/profile")

    assert response.status_code == 200
    listed = {mcp["name"]: mcp for mcp in response.json()["mcps"]}
    assert set(listed) == {"home", "work", "new"}
    assert listed["home"]["oauth"] == {"flows": ["device"], "status": "active"}
    assert listed["work"]["oauth"]["status"] == "invalid"
    assert listed["work"]["enabled"] is False
    assert listed["new"]["oauth"]["status"] is None
    assert "encrypted_tokens" not in response.text
    assert "secret-token" not in response.text
    assert "password_hash" not in response.text


async def test_the_projects_endpoint_offers_only_the_owners_enabled_ones(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    inky = tmp_path / "inky"
    inky.mkdir()
    octomate = Octomate()
    other = await a_user("other")
    octomate.workspaces.projects = await a_registry(
        a_project(inky, owner_id=CONSOLE_USER_ID),
        a_project(tmp_path / "deleted", owner_id=CONSOLE_USER_ID, enabled=False),
        a_project(tmp_path / "private", owner_id=other.id),
        a_project(tmp_path / "other", name="inky", owner_id=other.id),
    )
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent)

    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        assert (await client.get("/api/trunkline/projects")).status_code == 404
        offered = (
            await client.get("/api/projects", params={"enabled": "true"})
        ).json()["items"]

    assert [project["name"] for project in offered] == ["inky"]
    assert "root" not in offered[0]


async def test_project_pages_validate_continuation_and_limits(tmp_path: Path) -> None:
    octomate = Octomate()
    other = await a_user("other-page-owner")
    await a_registry(
        a_project(tmp_path / "disabled", owner_id=CONSOLE_USER_ID, enabled=False),
        a_project(tmp_path / "first", owner_id=CONSOLE_USER_ID),
        a_project(tmp_path / "private", owner_id=other.id),
        a_project(tmp_path / "second", owner_id=CONSOLE_USER_ID),
    )
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=octomate), base_url="http://testserver"
    ) as client:
        first = (
            await client.get("/api/projects", params={"enabled": "true", "limit": 1})
        ).json()
        assert [p["name"] for p in first["items"]] == ["first"]
        assert first["total"] == 2
        assert first["has_more"]
        last = (
            await client.get(
                "/api/projects",
                params={
                    "enabled": "true",
                    "limit": 1,
                    "cursor": first["next_cursor"],
                },
            )
        ).json()
        assert [p["name"] for p in last["items"]] == ["second"]
        assert not last["has_more"]
        searched = (
            await client.get(
                "/api/projects",
                params={"enabled": "true", "query": " SECOND ", "limit": 1},
            )
        ).json()
        assert [p["name"] for p in searched["items"]] == ["second"]
        assert searched["total"] == 1
        assert not searched["has_more"]
        for query in ({"limit": 0}, {"limit": 101}, {"cursor": "invalid"}):
            response = await client.get(
                "/api/projects", params={"enabled": "true", **query}
            )
            assert response.status_code == 422


async def test_thread_status_requires_ownership_and_keeps_history(
    octomate: Octomate,
) -> None:
    agent, _ = build_scripted_agent([])
    await _register(octomate, agent)
    sender = await a_linked_profile(octomate.users, "slack", "U1", CONSOLE_USER_ID)
    other = await a_user("other")
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=octomate),
        base_url="http://testserver",
        headers={"X-Octomate-Request": "1"},
    ) as client:
        for owner, expected in [(CONSOLE_USER_ID, 204), (other.id, 403)]:
            key = str(owner)
            thread = await octomate.threads.ensure(
                ThreadKey(
                    channel_tentacle_id="slack",
                    chat_type="thread",
                    chat_id="C123",
                    channel_thread_id=key,
                ),
                owner_id=owner,
            )
            await octomate.threads.record_inbounds(
                [
                    MessageEvent(
                        tentacle_id="slack",
                        message_id=key,
                        chat_type="thread",
                        chat_id="C123",
                        user_id="U1",
                        channel_thread_id=key,
                        sender=sender,
                        segments=[TextSegment(data={"text": "Preserve this"})],
                    )
                ]
            )
            base = f"/api/threads/{thread.id}"
            response = await client.patch(f"{base}/status", json={"status": "archived"})
            assert response.status_code == expected
            detail = (await client.get(base)).json()
            assert detail["status"] == ("archived" if expected == 204 else "active")
            history = (await client.get(f"{base}/messages")).json()
            assert history["items"][0]["message_text"] == "Preserve this"

        archived = await client.get(
            "/api/threads", params={"status": '{"eq":"archived"}'}
        )
        [item] = archived.json()["items"]
        assert item["channel_thread_id"] == str(CONSOLE_USER_ID)
        base = f"/api/threads/{item['id']}"
        invalid = await client.patch(f"{base}/status", json={"status": "closed"})
        assert invalid.status_code == 422
        restored = await client.patch(f"{base}/status", json={"status": "active"})
        assert restored.status_code == 204
        assert (await client.get(base)).json()["status"] == "active"
        history = (await client.get(f"{base}/messages")).json()
        assert history["items"][0]["message_text"] == "Preserve this"


async def test_archived_thread_skips_live_and_activity_until_restored(
    octomate: Octomate,
) -> None:
    agent, _ = build_scripted_agent(["done"])
    channel = await _register(octomate, agent)
    await _post(channel, "work")
    thread = await octomate.threads.ensure(_console_address())
    lifecycle = ConsoleSocket(octomate, path="/api/live/user")
    assert (await lifecycle.outbound.get())["type"] == "websocket.accept"
    await octomate.threads.set_status(thread, "archived")
    queries = [
        f"thread_id={thread.id}&replay=false",
        f"thread_id={thread.id}&replay=true",
        f"thread_id={thread.id}&replay=batch",
        "thread_key=thread-1",
    ]
    for query in queries:
        socket = ConsoleSocket(octomate, query)
        await socket.task
        assert socket.outbound.get_nowait()["code"] == 1008

    activity = ConsoleSocket(octomate, path="/api/live/activity")
    assert (await activity.outbound.get())["type"] == "websocket.accept"
    request = {
        "thread_ids": [str(thread.id)],
        "thread_keys": ["thread-1", "draft"],
    }
    watch = {"type": "websocket.receive", "text": json.dumps(request)}
    try:
        activity.inbound.put_nowait(watch)
        first = await asyncio.wait_for(activity.outbound.get(), 1)
        assert json.loads(first["text"])["key"] == "key:draft"
        assert ThreadTopic(thread.key) not in octomate.nerves.events.subscribers
        await octomate.threads.set_status(thread, "active")
        activity.inbound.put_nowait(watch)
        for expected in (f"id:{thread.id}", "key:thread-1"):
            message = await asyncio.wait_for(activity.outbound.get(), 1)
            assert json.loads(message["text"])["key"] == expected
    finally:
        await activity.leave()
        await lifecycle.leave()
    for status in ("archived", "active"):
        assert json.loads(lifecycle.outbound.get_nowait()["text"]) == {
            "event_kind": "thread_status_changed",
            "thread_id": str(thread.id),
            "status": status,
        }
    for query in queries:
        socket = ConsoleSocket(octomate, query)
        assert (await socket.outbound.get())["type"] == "websocket.accept"
        await socket.leave()


async def test_thread_search_precedes_pagination(octomate: Octomate) -> None:
    agent, _ = build_scripted_agent([])
    await _register(octomate, agent)
    sender = await a_linked_profile(octomate.users, "slack", "U1", CONSOLE_USER_ID)
    ids = []
    for index in range(27):
        title = "Older %_ title" if index == 0 else f"Task {index}"
        [message] = await octomate.threads.record_inbounds(
            [
                MessageEvent(
                    tentacle_id="slack",
                    message_id=str(index),
                    chat_type="thread",
                    chat_id="C123",
                    user_id="U1",
                    channel_thread_id=f"thread-{index}",
                    sender=sender,
                    segments=[TextSegment(data={"text": title})],
                )
            ]
        )
        ids.append(str(message.thread_id))
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=octomate),
        base_url="http://testserver",
    ) as client:
        path = "/api/threads"
        order = ["-updated_at", "-id"]
        result = await client.get(
            path,
            params={
                "status": '{"eq":"active"}',
                "order_by": order,
                "parent_thread_id": '{"is_null":true}',
                "limit": 25,
            },
        )
        assert result.status_code == 200, result.text
        newest = result.json()
        assert [row["id"] for row in newest["items"]] == list(reversed(ids[2:]))
        assert newest["total"] == 27
        assert newest["has_more"]
        older = (
            await client.get(
                path,
                params={
                    "cursor": newest["next_cursor"],
                    "status": '{"eq":"archived"}',
                    "offset": 1,
                },
            )
        ).json()
        assert [row["id"] for row in older["items"]] == [ids[1], ids[0]]
        assert older["total"] == 27
        assert not older["has_more"]
        destination = await client.get(
            path,
            params={
                "limit": 1,
                "channel_tentacle_id": '{"eq":"slack"}',
                "chat_type": '{"eq":"thread"}',
                "chat_id": '{"eq":"C123"}',
                "channel_thread_id": '{"eq":"thread-0"}',
            },
        )
        assert destination.json()["items"] == [older["items"][-1]]
        for field, condition in (
            ("title", {"contains": "older"}),
            ("title", {"contains": "%_"}),
            ("id", {"eq": ids[0]}),
            ("id", {"eq": ids[0].replace("-", "")}),
        ):
            [match] = (
                await client.get(
                    path, params={field: json.dumps(condition), "limit": 1}
                )
            ).json()["items"]
            assert match["id"] == ids[0]
            assert "messages" not in match
            assert "participants" not in match
        head = (
            await client.get(
                path,
                params=[
                    (
                        "or",
                        json.dumps(
                            [
                                {"title": {"starts_with": "Task 2"}},
                                {"title": {"starts_with": "Older"}},
                                {
                                    "title": {"is_null": True},
                                    "channel_thread_id": {"contains": "thread"},
                                },
                                {
                                    "kind": {"ne": "native_thread"},
                                    "project_id": {"is_null": False},
                                },
                            ]
                        ),
                    ),
                    ("not", '{"title":{"eq":"Task 2"}}'),
                    ("channel_tentacle_id", '{"in":["slack"]}'),
                    ("kind", '{"ne":"native_thread"}'),
                    ("order_by", "+id"),
                    ("limit", "2"),
                ],
            )
        ).json()
        assert head["total"] == 8
        assert [row["id"] for row in head["items"]] == [ids[0], ids[20]]
        for start in (21, 23, 25):
            head = (
                await client.get(path, params={"cursor": head["next_cursor"]})
            ).json()
            assert [row["id"] for row in head["items"]] == ids[start : start + 2]
            assert head["total"] == 8
            assert head["has_more"] == (start < 25)
        # Moving an old row to the top between reads must not repeat the page boundary.
        oldest = await octomate.threads.get(
            ThreadKey(
                channel_tentacle_id="slack",
                chat_type="thread",
                chat_id="C123",
                channel_thread_id="thread-0",
            ),
            with_messages=False,
        )
        assert oldest is not None
        await octomate.threads.rename(oldest, "Reopened")
        refreshed = (
            await client.get(path, params={"limit": 1, "order_by": order})
        ).json()
        assert refreshed["items"][0]["id"] == ids[0]
        remaining = (
            await client.get(path, params={"cursor": newest["next_cursor"]})
        ).json()
        assert [row["id"] for row in remaining["items"]] == [ids[1]]
        for params in (
            {"limit": 0},
            {"offset": -1},
            {"cursor": "invalid"},
            {"order_by": "-unknown"},
            {"participants": '{"user_id":{"is_null":true}}'},
            {"or": '{"participants":{"user_id":{"is_null":true}}}'},
            {"status": '{"eq":"invalid"}'},
        ):
            assert (await client.get(path, params=params)).status_code == 422


async def test_threads_and_detail_endpoints(
    octomate: Octomate,
) -> None:
    agent, _ = build_scripted_agent(["all done!"])
    channel = await _register(octomate, agent)
    sender = await a_linked_profile(octomate.users, "slack", "U1", CONSOLE_USER_ID)
    await _post(channel, "triage the failing checks", thread_id="thread-9")
    # Bound profiles make this user's other channels visible too.
    await octomate.threads.ensure(
        ThreadKey(
            channel_tentacle_id="slack",
            chat_type="thread",
            chat_id="C123",
            channel_thread_id="171234.5678",
        ),
        owner_id=CONSOLE_USER_ID,
    )
    await octomate.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id="slack",
                message_id="slack-1",
                chat_type="thread",
                chat_id="C123",
                user_id="U1",
                channel_thread_id="171234.5678",
                sender=sender,
                segments=[TextSegment(data={"text": "A linked channel message"})],
            )
        ]
    )

    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        listing = await client.get("/api/threads")
        assert listing.status_code == 200
        threads = listing.json()["items"]
        by_channel = {thread["channel_tentacle_id"]: thread for thread in threads}
        assert set(by_channel) == {"trunkline", "slack"}
        console = by_channel["trunkline"]
        assert console["channel_thread_id"] == "thread-9"
        # The ledger is its own request: a listing that carried every thread's
        # messages would be the ledger.
        assert "messages" not in console
        assert [h["to_agent_tentacle_id"] for h in console["handoffs"]] == ["inkling"]
        assert console["updated_at"].endswith("Z") or "+" in console["updated_at"]
        assert by_channel["slack"]["channel_thread_id"] == "171234.5678"

        detail = await client.get(f"/api/threads/{console['id']}")
        assert detail.status_code == 200
        assert "messages" not in detail.json()

        base = f"/api/threads/{console['id']}"
        messages = await client.get(f"{base}/messages")
        assert messages.status_code == 200
        ledger = messages.json()["items"]
        assert [entry["message_text"] for entry in ledger] == [
            "all done!",
            "triage the failing checks",
        ]
        assert [entry["direction"] for entry in ledger] == ["outbound", "inbound"]
        assert [entry["sender"]["name"] for entry in ledger] == [
            "FastAPI",
            "Operator",
        ]
        # The model ledger is the agent's own history, never a reader's.
        assert all("model_messages" not in entry for entry in ledger)

        conversations = await client.get(f"/api/threads/{console['id']}/conversations")
        assert conversations.status_code == 200
        [conversation] = conversations.json()
        assert conversation["agent_tentacle_id"] == "inkling"
        assert "messages" not in conversation
        assert "all_messages" not in conversation
        [run] = conversation["runs"]
        assert run["kind"] == "octomate"
        assert run["started_at"].endswith("Z") or "+" in run["started_at"]
        # A run can hold thousands of model messages, so they are paged on their
        # own rather than carried by the run.
        assert "messages" not in run

        page = (await client.get(f"{base}/conversations/messages")).json()
        assert (page["total"], page["has_more"]) == (2, False)
        response, request = page["items"]
        assert (request["kind"], response["kind"]) == ("request", "response")
        assert response["run_id"] == run["id"]
        assert response["parts"][0]["part_kind"] == "text"
        # The prompt carries who asked, in their own words, and the answer what
        # was delivered.
        [asked] = request["thread_messages"]
        assert (asked["message_text"], asked["sender"]["name"]) == (
            "triage the failing checks",
            "Operator",
        )
        assert [said["message_text"] for said in response["thread_messages"]] == [
            "all done!"
        ]
        assert "model_messages" not in asked
        # A page's cursor reads on from where it stopped.
        first = (
            await client.get(f"{base}/conversations/messages", params={"limit": 1})
        ).json()
        rest = (
            await client.get(
                f"{base}/conversations/messages",
                params={"cursor": first["next_cursor"]},
            )
        ).json()
        assert [m["id"] for m in first["items"] + rest["items"]] == [
            m["id"] for m in page["items"]
        ]
        assert (first["has_more"], rest["has_more"]) == (True, False)
        assert first["total"] == rest["total"] == page["total"] == 2
        # Everything said here rides on a model message, so none of it is unbound.
        unbound = (
            await client.get(f"{base}/messages", params={"unbound": True, "limit": 1})
        ).json()
        assert (unbound["items"], unbound["total"]) == ([], 0)

        usage = await client.get(f"/api/threads/{console['id']}/usage")
        assert usage.status_code == 200
        assert set(usage.json()) >= {"input_tokens", "output_tokens"}

        batches = await client.get(f"/api/threads/{console['id']}/batches")
        assert batches.json() == []

        opening = await client.get(f"{base}/detail", params={"limit": 1})
        assert opening.status_code == 200
        selected_detail = await client.get(
            f"{base}/detail", params={"conversation_id": conversation["id"]}
        )
        assert selected_detail.status_code == 200
        snapshot, selected_snapshot = opening.json(), selected_detail.json()
        for payload in (snapshot, selected_snapshot):
            for message in payload["model"]["items"]:
                for row in message["thread_messages"]:
                    assert row.pop("model_messages") == []
        assert snapshot == {
            "thread": {**detail.json(), "parent": None, "messages": []},
            "projects": [],
            "batches": batches.json(),
            "conversations": [
                {**conversation, "messages": [], "runs": [{**run, "messages": []}]}
            ],
            "usage": usage.json(),
            "model": first,
            "unbound": unbound,
        }
        assert selected_snapshot == {
            **snapshot,
            "model": page,
            "unbound": None,
        }

        # Any channel's thread is readable through the same endpoints.
        foreign_id = by_channel["slack"]["id"]
        foreign = await client.get(f"/api/threads/{foreign_id}")
        assert foreign.status_code == 200
        assert foreign.json()["channel_tentacle_id"] == "slack"
        foreign_detail = await client.get(
            f"/api/threads/{foreign_id}/detail",
            params={"conversation_id": conversation["id"]},
        )
        assert foreign_detail.status_code == 404
        scoped = await client.get(
            f"{base}/messages",
            params={"thread_id": json.dumps({"eq": foreign_id})},
        )
        assert scoped.json()["total"] == 0
        replay = await client.get(
            f"/api/threads/{foreign_id}/conversations/messages",
            params={"cursor": first["next_cursor"]},
        )
        assert replay.json()["total"] == 0
        assert (
            await client.get(f"/api/threads/{foreign_id}/conversations")
        ).json() == []

        for suffix, expected in (("/messages", page), ("/usage", usage.json())):
            selected = await client.get(
                f"{base}/conversations/{conversation['id']}{suffix}"
            )
            assert selected.status_code == 200
            assert selected.json() == expected
            for denied_base, conversation_id in (
                (base, str(uuid7())),
                (f"/api/threads/{foreign_id}", conversation["id"]),
            ):
                denied = await client.get(
                    f"{denied_base}/conversations/{conversation_id}{suffix}",
                )
                assert denied.status_code == 404

        # Every read hangs off a thread, so a stray id is a 404 on all of them
        # rather than an empty list that reads as "nothing here yet".
        stray = uuid.UUID("00000000-0000-7000-8000-000000000007")
        for suffix in (
            "",
            "/detail",
            "/messages",
            "/conversations/messages",
            "/usage",
            f"/conversations/{conversation['id']}/messages",
            f"/conversations/{conversation['id']}/usage",
            "/conversations",
            "/projects",
            "/batches",
        ):
            missing = await client.get(f"/api/threads/{stray}{suffix}")
            assert missing.status_code == 404, suffix
        # A cursor is checked before any query runs.
        forged = await client.get(
            f"{base}/conversations/messages", params={"cursor": "not-a-cursor"}
        )
        assert forged.status_code == 422
        scoped_messages = f"{base}/conversations/{conversation['id']}/messages"
        scoped_first = (await client.get(scoped_messages, params={"limit": 1})).json()
        scoped_rest = (
            await client.get(
                scoped_messages, params={"cursor": scoped_first["next_cursor"]}
            )
        ).json()
        assert scoped_first == first
        assert scoped_rest == rest
        for params in (
            {"cursor": "not-a-cursor"},
            {"cursor": messages.json()["next_cursor"]},
            {"role": '{"eq":"invalid"}'},
            {"message_text": '{"unknown":"text"}'},
            {"id": "{bad json"},
            {"id": "null"},
            {"not": "null"},
            {"or": '[{"role":{"eq":"invalid"}}]'},
            {"order_by": "-unknown"},
            {"limit": "0"},
            {"limit": "501"},
        ):
            invalid = await client.get(scoped_messages, params=params)
            assert invalid.status_code == 422, params

        connected = await client.get("/api/system/channels")
        assert connected.status_code == 200
        assert [c["id"] for c in connected.json()] == ["trunkline"]

        routes = await client.get("/api/agents/routes")
        assert routes.json() == [
            {
                "id": f"inkling{ROUTE_SEP}{RECEPTION_MODEL}",
                "agent": "inkling",
                "model": RECEPTION_MODEL,
            }
        ]


async def test_console_reads_never_load_the_model_ledger(
    in_memory_engine: AsyncEngine,
) -> None:
    """Keeping the model ledger out of the payload is not keeping it out of the
    query. Every message relation on this path is lazy="selectin", so without the
    loader options each read would fetch every model message the thread ever
    produced and then drop it on the floor.

    `/conversations/messages` is the one read that wants them, and it reads one
    page of them in one statement. The unbound chat filter asks only whether a
    binding exists, and `/usage` sums the usage column alone."""
    octomate = Octomate()
    agent, _ = build_scripted_agent(["all done!"])
    channel = await _register(octomate, agent)
    await _post(channel, "triage the failing checks", thread_id="thread-9")
    thread = await octomate.threads.ensure(_console_address("thread-9"))

    parent = await octomate.conversations.ensure(thread.id, agent_tentacle_id="inkling")
    await octomate.conversations.ensure(thread.id, agent_tentacle_id="other")
    child = await octomate.conversations.ensure(
        thread.id,
        agent_tentacle_id="inkling",
        subagent_id="child",
        parent_conversation_id=parent.id,
    )

    selects: list[str] = []
    transactions = 0

    @sqlalchemy_event.listens_for(in_memory_engine.sync_engine, "begin")
    def record_transaction(conn: Connection) -> None:
        nonlocal transactions
        transactions += 1

    @sqlalchemy_event.listens_for(in_memory_engine.sync_engine, "before_cursor_execute")
    def record(
        conn: object,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            selects.append(statement)

    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        base = f"/api/threads/{thread.id}"
        for url in (
            "/api/threads",
            base,
            f"{base}/messages",
            f"{base}/conversations",
            f"{base}/projects",
            f"{base}/batches",
        ):
            selects.clear()
            assert (await client.get(url)).status_code == 200
            assert not any("model_messages" in select for select in selects), url

        for url in (f"{base}/conversations/messages", f"{base}/detail"):
            selects.clear()
            transactions = 0
            assert (await client.get(url)).status_code == 200
            if url.endswith("/detail"):
                assert transactions == 1
                assert len(selects) <= 8
            [parts_read] = [s for s in selects if "model_messages.parts" in s]
            assert "LIMIT" in parts_read

        selected = await client.get(
            f"{base}/detail", params={"conversation_id": str(child.id)}
        )
        assert selected.status_code == 200
        assert selected.json()["model"]["total"] == 0
        assert selected.json()["unbound"] is None
        assert (
            selected.json()["usage"]
            == (await client.get(f"{base}/conversations/{child.id}/usage")).json()
        )

        selects.clear()
        search = await client.post(f"{base}/messages/search", json={"query": "triage"})
        assert search.status_code == 200
        assert not any(
            "model_messages.parts" in s or "thread_messages.segments" in s
            for s in selects
        )

        for url in (f"{base}/messages?unbound=true", f"{base}/usage"):
            selects.clear()
            assert (await client.get(url)).status_code == 200
            assert not any("model_messages.parts" in s for s in selects), url

        selects.clear()
        assert (await client.get(f"{base}/usage")).status_code == 200
        assert any("model_messages.usage" in select for select in selects)

        # Routing reads conversation metadata in one batch, without histories.
        selects.clear()
        [listed] = (await client.get("/api/threads")).json()["items"]
        assert listed["nested_session_count"] == 1
        assert not any(
            select.lstrip().startswith("SELECT thread_messages.") for select in selects
        )
        assert sum("FROM conversations" in select for select in selects) == 1
        assert not any("FROM agent_runs" in select for select in selects)


async def test_a_native_thread_reads_back_with_its_project_and_run_directory(
    in_memory_engine: AsyncEngine,
) -> None:
    """A session Octomate did not drive is a thread like any other here: the
    console lists it, reads its ledger, and sees where the work happened — the
    project the thread is filed under and the directory each run ran in."""
    octomate = Octomate()
    octomate.dependency_overrides[current_user] = console_user
    sender = await a_linked_profile(octomate.users, "claude", "native", CONSOLE_USER_ID)
    octomate.connect(
        FastapiTentacle(
            "trunkline",
            octomate,
            config=FastapiChannelConfig(agents=["inkling"]),
            managers=octomate.managers,
        )
    )
    project = a_project(Path("/srv/inky"), owner_id=CONSOLE_USER_ID)
    octomate.workspaces.projects = await a_registry(project)
    thread = await octomate.threads.ensure(
        ThreadKey(
            channel_tentacle_id="claude", chat_type="thread", chat_id="session-1"
        ),
        project=project,
        native=True,
        owner_id=CONSOLE_USER_ID,
    )
    await octomate.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id="claude",
                message_id="turn-1",
                chat_id="session-1",
                chat_type="thread",
                user_id="native",
                sender=sender,
                segments=[TextSegment(data={"text": "read the migration"})],
            )
        ]
    )
    conversation = await octomate.conversations.ensure(
        thread.id, agent_tentacle_id="claude"
    )
    await octomate.conversations.record_external_run(
        conversation,
        run_id="turn-1",
        messages=[
            ModelRequest(
                parts=[UserPromptPart(content="read the migration")],
                timestamp=datetime(2026, 8, 9, 12, tzinfo=UTC),
            )
        ],
        name="claude",
        # A run drifts into a subdirectory of the project it belongs to.
        cwd=Path("/srv/inky/migrations"),
        native_session_id="session-1",
    )

    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        [listed] = (await client.get("/api/threads")).json()["items"]
        assert listed["channel_tentacle_id"] == "claude"
        assert listed["kind"] == "native_thread"
        native = await client.get(
            "/api/threads",
            params={
                "kind": '{"eq":"native_thread"}',
                "active_agent_tentacle_id": '{"in":["claude"]}',
                "status": '{"eq":"active"}',
            },
        )
        assert native.json()["items"] == [listed]
        other_agent = await client.get(
            "/api/threads",
            params={"active_agent_tentacle_id": '{"in":["codex"]}'},
        )
        assert other_agent.json()["total"] == 0
        channel = await client.get(
            "/api/threads",
            params={
                "channel_tentacle_id": '{"in":["claude"]}',
                "kind": '{"ne":"native_thread"}',
            },
        )
        assert channel.json()["items"] == []
        # The runtime's own session id: what its editor extension reopens by.
        assert listed["chat_id"] == "session-1"

        thread_url = f"/api/threads/{listed['id']}"
        [registered] = (await client.get(f"{thread_url}/projects")).json()
        assert (registered["name"], registered["root"]) == ("inky", "/srv/inky")
        [conversation] = (await client.get(f"{thread_url}/conversations")).json()
        [run] = conversation["runs"]
        assert run["kind"] == "external"
        assert run["cwd"] == "/srv/inky/migrations"
        assert run["native_session_id"] == "session-1"


async def test_a_thread_no_project_claims_reads_back_without_one(
    octomate: Octomate,
) -> None:
    """An unbound thread reports no project and records its temporary directory."""
    agent, _ = build_scripted_agent(["done"])
    channel = await _register(octomate, agent)
    await _post(channel, "what changed?", thread_id="thread-8")

    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        [listed] = (await client.get("/api/threads")).json()["items"]
        assert listed["project_id"] is None
        thread_url = f"/api/threads/{listed['id']}"
        assert (await client.get(f"{thread_url}/projects")).json() == []
        [conversation] = (await client.get(f"{thread_url}/conversations")).json()
        [run] = conversation["runs"]
        assert run["cwd"] is not None
        assert not await asyncio.to_thread(Path(run["cwd"]).exists)


async def test_batch_resolve_resolves_and_streams(
    in_memory_engine: AsyncEngine,
) -> None:
    """Resolving a deferred batch resolves its actions and answers with an
    SSE stream (the resumed run's events, or a run_error if resume fails)."""
    octomate = Octomate()
    agent, _ = build_scripted_agent(["resumed"])
    channel = await _register(octomate, agent)
    await _post(channel, "kick off", thread_id="thread-2")

    thread = await octomate.threads.ensure(_console_address("thread-2"))
    conversation = await octomate.conversations.ensure(
        thread.id, agent_tentacle_id="inkling"
    )
    requests = DeferredToolRequests(
        approvals=[
            ToolCallPart(
                tool_name="dangerous_tool",
                args={"path": "/tmp/x"},
                tool_call_id="tc-1",
            )
        ]
    )
    batch = await octomate.deferred_actions.create_batch(
        response_mode="resume",
        conversation=conversation,
        agent_tentacle_id="inkling",
        run_name="react",
        source_address=_console_address("thread-2"),
        target_address=_console_address("thread-2"),
        target_mode="main",
        decision=None,
        requests=requests,
    )
    approval_id = next(iter(batch.approvals)).id

    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        # A reload finds the waiting feeler on the thread it blocks.
        waiting = await client.get(f"/api/threads/{thread.id}/batches")
        [pending] = waiting.json()
        assert pending["id"] == str(batch.id)
        assert pending["status"] == "pending"
        # The tool-call payload is the agent's; the action carries what a reader
        # needs to render the card.
        assert "requests" not in pending
        [approval] = pending["approvals"]
        assert approval["id"] == str(approval_id)
        assert approval["args"]["tool_name"] == "dangerous_tool"

        missing = await client.post(
            "/api/threads/batches/00000000-0000-7000-8000-000000000000/resolve",
            json={"approvals": {}},
        )
        assert missing.status_code == 404

        # Waiting out a turn running there would hold the request open: refused,
        # and the batch stays answerable.
        async with awake_on(octomate, _console_address("thread-2")):
            busy = await client.post(
                f"/api/threads/batches/{batch.id}/resolve",
                json={"approvals": {str(approval_id): True}},
            )
        assert busy.status_code == 409
        assert busy.json()["detail"] == "A turn is still running in this thread."
        assert (await octomate.deferred_actions.get_batch(batch.id)).status == "pending"

        async with octomate.nerves.events.subscribe(ThreadTopic(thread.key)) as live:
            response = await client.post(
                f"/api/threads/batches/{batch.id}/resolve",
                json={"approvals": {str(approval_id): True}},
            )
            assert response.status_code == 202
            await settled(live)

        # A resolved batch must not resume twice.
        again = await client.post(
            f"/api/threads/batches/{batch.id}/resolve",
            json={"approvals": {str(approval_id): True}},
        )
        assert again.status_code == 409
        [saved] = (await client.get(f"/api/threads/{thread.id}/batches")).json()
        assert saved["id"] == str(batch.id)
        assert saved["approvals"][0]["status"] == "approved"
        assert saved["approvals"][0]["resolved_at"]
        assert "requests" not in saved
        assert not await octomate.deferred_actions.for_thread(thread.id)

    resolved = await octomate.deferred_actions.get_batch(batch.id)
    assert next(iter(resolved.approvals)).status == "approved"
    assert resolved.status in {"resolved", "resuming", "completed"}


@pytest.mark.parametrize("mode", ["live", "resume"])
async def test_another_user_cannot_answer_a_batch(
    in_memory_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    mode: DeferredResponseMode,
) -> None:
    host = Octomate()
    await _register(host, build_non_stream_agent())
    thread = await host.threads.ensure(_console_address("private"))
    conversation = await host.conversations.ensure(
        thread.id, agent_tentacle_id="inkling"
    )
    batch = await host.deferred_actions.create_batch(
        response_mode=mode,
        conversation=conversation,
        agent_tentacle_id="inkling",
        run_name="react",
        source_address=_console_address("private"),
        target_address=_console_address("private"),
        target_mode="main",
        decision=None,
        requests=DeferredToolRequests(
            approvals=[ToolCallPart(tool_name="shell", args={}, tool_call_id="work")]
        ),
    )
    other = await a_user("other")
    host.dependency_overrides[current_user] = lambda: other
    dispatch = Mock(side_effect=AssertionError("Unauthorized reply was dispatched"))
    monkeypatch.setattr(host.nerves.signals, "dispatch", dispatch)
    [approval] = batch.approvals
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=host),
        base_url="http://testserver",
        headers={"X-Octomate-Request": "1"},
    ) as client:
        response = await client.post(
            f"/api/threads/batches/{batch.id}/resolve",
            json={"approvals": {str(approval.id): True}},
        )
    assert response.status_code == 404
    assert (await host.deferred_actions.get_batch(batch.id)).status == "pending"
    dispatch.assert_not_called()


async def test_custom_agent_permissions_are_listed_and_validated_on_selection(
    in_memory_engine: AsyncEngine,
) -> None:
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    await _register_routes(octomate, {"auditor": agent})
    tentacle = octomate.agents["auditor"]
    tentacle.permission_modes = (
        PermissionMode(value="default", name="Review changes"),
        PermissionMode(value="audit-only", name="Audit", description="Read only."),
    )
    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        offered = (await client.get("/api/agents/permissions")).json()
        [listed] = (await client.get("/api/agents")).json()
        await _send(
            client,
            octomate,
            "trunkline-custom-permissions",
            {"text": "hello", "model": f"auditor{ROUTE_SEP}{RECEPTION_MODEL}"},
        )
        [thread] = (await client.get("/api/threads")).json()["items"]
        [conversation] = (
            await client.get(f"/api/threads/{thread['id']}/conversations")
        ).json()
        url = f"/api/threads/conversations/{conversation['id']}/permission-mode"
        selected = await client.patch(url, json={"permission_mode": "audit-only"})
        rejected = await client.patch(
            url, json={"permission_mode": "bypassPermissions"}
        )
        cleared = await client.patch(url, json={"permission_mode": None})

    assert offered["auditor"]["modes"] == listed["permission_modes"]
    assert listed["permission_modes"][1] == {
        "value": "audit-only",
        "name": "Audit",
        "description": "Read only.",
    }
    assert listed["default_permission_mode"] == "default"
    assert selected.status_code == 200
    assert selected.json()["permission_mode"] == "audit-only"
    assert rejected.status_code == 422
    assert cleared.status_code == 200
    assert cleared.json()["permission_mode"] is None


async def test_first_directive_refuses_a_mode_absent_from_its_agent(
    in_memory_engine: AsyncEngine,
) -> None:
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent)
    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        response = await client.post(
            "/api/threads/trunkline-bad-mode/messages",
            json={
                "text": "hello",
                "model": f"inkling{ROUTE_SEP}{RECEPTION_MODEL}",
                "permission_mode": "unknown-mode",
            },
        )
    assert response.status_code == 422
    assert "not one of inkling's modes" in response.json()["detail"]


async def test_native_history_endpoints_page_by_message_id() -> None:
    octomate = Octomate()
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent)
    sender = await a_linked_profile(
        octomate.users, "claude", "operator", CONSOLE_USER_ID
    )
    key = ThreadKey(
        channel_tentacle_id="claude", chat_type="thread", chat_id="native-session"
    )
    thread = await octomate.threads.ensure(key, owner_id=CONSOLE_USER_ID)
    conversation = await octomate.conversations.ensure(
        thread.id, agent_tentacle_id="claude"
    )
    for index, (run_id, minute) in enumerate(
        (("fixture", 0), ("first", 2), ("second", 1))
    ):
        at = datetime(2026, 10, 14, 9, minute, tzinfo=UTC)
        await octomate.threads.record_inbounds(
            [
                MessageEvent(
                    tentacle_id="claude",
                    chat_type="thread",
                    chat_id=key.chat_id,
                    message_id=run_id,
                    timestamp=at.timestamp(),
                    user_id=sender.channel_user_id,
                    sender=sender,
                    segments=[TextSegment(data={"text": run_id})],
                )
            ]
        )
        await octomate.conversations.record_external_run(
            conversation,
            run_id=run_id,
            native_session_id=key.chat_id,
            messages=[ModelRequest(parts=[UserPromptPart(run_id)], timestamp=at)],
            start_offset=index * 100,
            end_offset=(index + 1) * 100,
        )
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=octomate), base_url="http://testserver"
        ) as client,
    ):
        for suffix, identity, group in (
            ("messages", "platform_message_id", "+direction"),
            ("conversations/messages", "run_id", "+role"),
            (f"conversations/{conversation.id}/messages", "run_id", "-role"),
        ):
            url = f"/api/threads/{thread.id}/{suffix}"
            first = (await client.get(url, params={"limit": 1})).json()
            continued = await client.get(
                url,
                params={
                    "cursor": first["next_cursor"],
                    "message_text": '{"eq":"second"}',
                    "order_by": "+id",
                    "offset": 1,
                },
            )
            assert continued.status_code == 200
            rest = continued.json()
            assert [m[identity] for m in first["items"] + rest["items"]] == [
                "second",
                "first",
                "fixture",
            ]
            assert not rest["has_more"]
            newer = await client.get(
                url,
                params={
                    "id": json.dumps({"gt": rest["items"][0]["id"]}),
                    "order_by": "+id",
                },
            )
            assert newer.status_code == 200
            assert [m[identity] for m in newer.json()["items"]] == ["second"]
            assert newer.json()["total"] == 1

            filtered = await client.get(
                url,
                params=[
                    ("or", '{"message_text":{"starts_with":"f"}}'),
                    ("or", json.dumps({identity: {"eq": "second"}})),
                    ("not", '{"message_text":{"eq":"fixture"}}'),
                    ("order_by", group),
                    ("order_by", "+id"),
                    ("limit", "1"),
                ],
            )
            assert filtered.status_code == 200
            head = filtered.json()
            assert [m[identity] for m in head["items"]] == ["first"]
            assert head["total"] == 2
            tail = (
                await client.get(
                    url,
                    params={
                        "cursor": head["next_cursor"],
                        "message_text": '{"eq":"first"}',
                        "limit": 500,
                    },
                )
            ).json()
            assert [m[identity] for m in tail["items"]] == ["second"]
            assert tail["total"] == 2
            assert not tail["has_more"]

            # All rows tie on the group. The cursor adds -id and consumes the offset once.
            offset = (
                await client.get(
                    url,
                    params={
                        "and": '[{"message_text":{"is_null":false}}]',
                        "order_by": group,
                        "offset": 1,
                        "limit": 1,
                    },
                )
            ).json()
            end = (
                await client.get(url, params={"cursor": offset["next_cursor"]})
            ).json()
            assert [m[identity] for m in offset["items"] + end["items"]] == [
                "first",
                "fixture",
            ]
            assert offset["total"] == end["total"] == 3


async def test_timeline_search_scopes_and_pages_message_excerpts(
    octomate: Octomate,
) -> None:
    agent, _ = build_scripted_agent(["a" * 400 + " Match%_ here", "match%_ other"])
    await _register(octomate, agent)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=octomate),
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        await _send(client, octomate, "search", {"text": "match%_ prompt"})
        await _send(client, octomate, "other", {"text": "match%_ elsewhere"})
        threads = (await client.get("/api/threads")).json()["items"]
        thread_id = next(
            row["id"] for row in threads if row["channel_thread_id"] == "search"
        )
        base = f"/api/threads/{thread_id}"
        [parent] = (await client.get(f"{base}/conversations")).json()
        child = await octomate.conversations.ensure(
            uuid.UUID(thread_id),
            agent_tentacle_id="inkling",
            subagent_id="child",
            parent_conversation_id=uuid.UUID(parent["id"]),
        )
        await octomate.conversations.record_external_run(
            child,
            run_id=str(uuid7()),
            native_session_id="child",
            messages=[
                ModelRequest(parts=[UserPromptPart("match%_ child")]),
                ModelResponse(parts=[TextPart("match_other")]),
            ],
        )
        url = f"{base}/messages/search"
        search = {"query": "MATCH%_", "limit": 1}
        page = await client.post(url, json=search)
        assert page.status_code == 200, page.text
        first = page.json()
        assert first["total"] == 2
        assert first["has_more"]
        [reply] = first["items"]
        assert reply["role"] == "assistant"
        assert reply["id"] == reply["model_id"]
        assert reply["excerpt"].endswith("Match%_ here")
        assert len(reply["excerpt"]) < 100
        second = (
            await client.post(url, json={**search, "cursor": first["next_cursor"]})
        ).json()
        assert not second["has_more"]
        [prompt] = second["items"]
        assert prompt["excerpt"] == "match%_ prompt"
        assert prompt["role"] == "user"
        assert prompt["model_id"] != prompt["id"]
        window = await client.get(
            f"{base}/conversations/messages",
            params={"id": json.dumps({"le": prompt["model_id"]}), "limit": 6},
        )
        assert window.json()["items"][0]["thread_messages"][0]["id"] == prompt["id"]
        earlier = await client.post(url, json={**search, "before": reply["id"]})
        assert earlier.json()["items"] == [prompt]
        scoped = await client.post(
            url, json={**search, "conversation_id": str(child.id)}
        )
        assert scoped.json()["total"] == 1
        assert scoped.json()["items"][0]["excerpt"] == "match%_ child"
        missing = await client.post(
            url, json={**search, "conversation_id": str(uuid7())}
        )
        assert missing.status_code == 404
        assert (await client.post(url, json={"query": "  "})).status_code == 422


async def test_thread_run_briefs_load_lazily_for_requested_runs_including_subagents(
    octomate: Octomate,
) -> None:
    agent, _ = build_scripted_agent(
        ["first reply", "second reply", "third reply", "other reply"]
    )
    await _register(octomate, agent)
    transport = httpx2.ASGITransport(app=octomate)
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        for prompt in ("first prompt", "second prompt", "third prompt"):
            await _send(client, octomate, "trunkline-runs-whole", {"text": prompt})
        await _send(client, octomate, "trunkline-runs-other", {"text": "other thread"})
        threads = (await client.get("/api/threads")).json()["items"]
        thread = next(
            t for t in threads if t["channel_thread_id"] == "trunkline-runs-whole"
        )
        other_thread = next(
            t for t in threads if t["channel_thread_id"] == "trunkline-runs-other"
        )
        [parent_conversation] = (
            await client.get(f"/api/threads/{thread['id']}/conversations")
        ).json()
        [other_conversation] = (
            await client.get(f"/api/threads/{other_thread['id']}/conversations")
        ).json()
        parent_run_ids = [run["id"] for run in parent_conversation["runs"]]
        other_run_id = other_conversation["runs"][0]["id"]
        assert len(parent_run_ids) == 3

        # Subagent runs inside the same owned thread use the same single route.
        subagent = await octomate.conversations.ensure(
            uuid.UUID(thread["id"]),
            agent_tentacle_id="inkling",
            subagent_id="worker-1",
            parent_conversation_id=uuid.UUID(parent_conversation["id"]),
        )
        sub_req = ModelRequest(parts=[UserPromptPart("subagent brief")])
        sub_resp = ModelResponse(parts=[TextPart("subagent report")])
        sub_run_id = str(uuid7())
        await octomate.conversations.record_external_run(
            subagent,
            run_id=sub_run_id,
            native_session_id="worker-1",
            messages=[sub_req, sub_resp],
        )

        # Fetch only the second run lazily (plus a run from another thread, which must be excluded).
        single_res = await client.post(
            f"/api/threads/{thread['id']}/runs/briefs",
            json={"run_ids": [parent_run_ids[1], other_run_id]},
        )
        assert single_res.status_code == 200, single_res.text
        single_briefs = single_res.json()

        batch_res = await client.post(
            f"/api/threads/{thread['id']}/runs/briefs",
            json={"run_ids": parent_run_ids},
        )
        assert batch_res.status_code == 200, batch_res.text
        batch_briefs = batch_res.json()

        subagent_res = await client.post(
            f"/api/threads/{thread['id']}/runs/briefs",
            json={"run_ids": [sub_run_id]},
        )
        assert subagent_res.status_code == 200, subagent_res.text
        subagent_briefs = subagent_res.json()

        missing_param = await client.post(f"/api/threads/{thread['id']}/runs/briefs")
        for invalid_ids in ([], parent_run_ids[:1] * 201):
            invalid_batch = await client.post(
                f"/api/threads/{thread['id']}/runs/briefs",
                json={"run_ids": invalid_ids},
            )
            assert invalid_batch.status_code == 422
        missing_thread = await client.post(
            f"/api/threads/{uuid7()}/runs/briefs",
            json={"run_ids": [parent_run_ids[0]]},
        )
        ledger = (await client.get(f"/api/threads/{thread['id']}/messages")).json()[
            "items"
        ]

    inbound_ids = [
        row["id"]
        for row in reversed(ledger)
        if row["direction"] == "inbound" and row["actor_kind"] == "human"
    ]
    assert len(single_briefs) == 1
    assert single_briefs[0]["run_id"] == parent_run_ids[1]
    assert single_briefs[0]["uid"] == inbound_ids[1]
    assert single_briefs[0]["prompt"] == "second prompt"
    assert single_briefs[0]["reply"] == "second reply"

    assert [run["uid"] for run in batch_briefs] == inbound_ids
    assert [run["conversation_id"] for run in batch_briefs] == [
        parent_conversation["id"]
    ] * 3
    assert [run["prompt"] for run in batch_briefs] == [
        "first prompt",
        "second prompt",
        "third prompt",
    ]
    assert [run["reply"] for run in batch_briefs] == [
        "first reply",
        "second reply",
        "third reply",
    ]
    assert [run["uid"] for run in subagent_briefs] == [str(sub_req.id)]
    assert [run["conversation_id"] for run in subagent_briefs] == [str(subagent.id)]
    assert [run["run_id"] for run in subagent_briefs] == [sub_run_id]
    assert [run["prompt"] for run in subagent_briefs] == ["subagent brief"]
    assert [run["reply"] for run in subagent_briefs] == ["subagent report"]
    assert missing_param.status_code == 422
    assert missing_thread.status_code == 404


async def test_thread_run_briefs_support_multi_conversation_and_promptless_resumed_runs(
    octomate: Octomate,
) -> None:
    agent, _ = build_scripted_agent(["done"])
    await _register(octomate, agent)
    sender = await a_linked_profile(
        octomate.users, "codex", "operator", CONSOLE_USER_ID
    )
    key = ThreadKey(
        channel_tentacle_id="codex", chat_type="thread", chat_id="multi-conv-runs"
    )
    thread = await octomate.threads.ensure(key, native=True, owner_id=CONSOLE_USER_ID)
    codex_conv = await octomate.conversations.ensure(
        thread.id, agent_tentacle_id="codex"
    )
    claude_conv = await octomate.conversations.ensure(
        thread.id, agent_tentacle_id="claude"
    )
    at = datetime(2026, 10, 14, 9, 1, tzinfo=UTC)
    [inbound] = await octomate.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id="codex",
                chat_type="thread",
                chat_id=key.chat_id,
                message_id="run-1",
                timestamp=at.timestamp(),
                user_id=sender.channel_user_id,
                sender=sender,
                segments=[TextSegment(data={"text": "investigate turn dial"})],
            )
        ]
    )
    first_req = ModelRequest(
        parts=[UserPromptPart("investigate turn dial")], timestamp=at
    )
    first_resp = ModelResponse(parts=[TextPart("checking logs")], timestamp=at)
    first_run_id = str(uuid7())
    await octomate.conversations.record_external_run(
        codex_conv,
        run_id=first_run_id,
        native_session_id=key.chat_id,
        messages=[first_req, first_resp],
    )
    await octomate.threads.bind_messages(
        [inbound.id], first_req.id, kind="request_source", run_id=first_run_id
    )
    # A second conversation in the same thread runs next.
    at_second = datetime(2026, 10, 14, 9, 2, tzinfo=UTC)
    second_req = ModelRequest(
        parts=[UserPromptPart("summon claude for review")], timestamp=at_second
    )
    second_resp = ModelResponse(
        parts=[TextPart("claude review complete")], timestamp=at_second
    )
    second_run_id = str(uuid7())
    await octomate.conversations.record_external_run(
        claude_conv,
        run_id=second_run_id,
        native_session_id="claude-session",
        messages=[second_req, second_resp],
    )
    # A resumed run in the first conversation with no user prompt still surfaces
    # its spoken content rather than an empty/model-name fallback.
    at_followup = datetime(2026, 10, 14, 9, 3, tzinfo=UTC)
    followup_resp = ModelResponse(
        parts=[TextPart("codex root cause confirmed")], timestamp=at_followup
    )
    followup_run_id = str(uuid7())
    await octomate.conversations.record_external_run(
        codex_conv,
        run_id=followup_run_id,
        native_session_id=key.chat_id,
        messages=[followup_resp],
    )
    async with (
        listening(octomate),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=octomate), base_url="http://testserver"
        ) as client,
    ):
        response = await client.post(
            f"/api/threads/{thread.id}/runs/briefs",
            json={"run_ids": [first_run_id, second_run_id, followup_run_id]},
            headers={"X-Octomate-Request": "1"},
        )
        assert response.status_code == 200, response.text
        runs = response.json()

    assert [run["run_id"] for run in runs] == [
        first_run_id,
        second_run_id,
        followup_run_id,
    ]
    assert runs[0]["uid"] == str(inbound.id)
    assert runs[0]["conversation_id"] == str(codex_conv.id)
    assert runs[0]["prompt"] == "investigate turn dial"
    assert runs[0]["reply"] == "checking logs"
    assert runs[1]["uid"] == str(second_req.id)
    assert runs[1]["conversation_id"] == str(claude_conv.id)
    assert runs[1]["prompt"] == "summon claude for review"
    assert runs[1]["reply"] == "claude review complete"
    assert runs[2]["uid"] == str(followup_resp.id)
    assert runs[2]["conversation_id"] == str(codex_conv.id)
    assert runs[2]["prompt"] == "codex root cause confirmed"
    assert runs[2]["reply"] == ""
