"""The public ACP endpoint drives registered agents through the real reflex graph."""

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, call
from uuid import UUID

import pytest
from arcanus import Page
from claude_agent_sdk import ClaudeAgentOptions, ToolPermissionContext
from claude_agent_sdk.types import Message as ClaudeMessage
from fastapi.testclient import TestClient
from pydantic import JsonValue
from pydantic_ai.capabilities import Toolset
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models.function import (
    AgentInfo,
    DeltaThinkingCalls,
    DeltaThinkingPart,
    DeltaToolCall,
    DeltaToolCalls,
    FunctionModel,
)
from pydantic_ai.toolsets import FunctionToolset
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.testclient import WebSocketTestSession
from starlette.websockets import WebSocketDisconnect

from octomate import Octomate
from octomate.config import OctomateConfig
from octomate.config.agents import ClaudeCodeConfig, CodexConfig
from octomate.config.habitat import SbxHabitatConfig, SrtHabitatConfig
from octomate.database import async_session
from octomate.events import (
    ReflexAsleepEvent,
    RunEndedEvent,
    RunStartedEvent,
)
from octomate.nerve import AgentTopic, ThreadTopic
from octomate.schemas.conversation import Conversation
from octomate.schemas.messages import ModelRequest as StoredModelRequest
from octomate.schemas.messages import ModelResponse as StoredModelResponse
from octomate.schemas.project import Project
from octomate.schemas.runs import AgentRun
from octomate.schemas.thread import Thread, ThreadKey, ThreadMessage
from octomate.schemas.user import HabitatPreferences, User
from octomate.schemas.volumes import Volume
from octomate.signals import AsleepSignal
from octomate.tentacles.acp.channel import AcpChannelTentacle
from octomate.tentacles.agent import AgentDeps
from octomate.types.model import ModelCatalog, ModelMeta
from tentacles.claude import ClaudeTentacle
from tentacles.claude import ink as claude_ink
from tentacles.codex import CodexTentacle
from tentacles.inkling.base import InklingTentacle
from tentacles.inkling.capabilities.ask import AskCapability
from tests.agent.claude.test_tentacle import FakeClaudeClient
from tests.support.agents import (
    FakeAgent,
    ScriptedStream,
    ScriptedTurn,
    inkling_config,
    override_model,
)
from tests.support.managers import a_project, a_registry
from tests.support.mcp import served_inkling_mcp
from tests.support.nerve import listening
from tests.support.users import a_user, auth_config


@pytest.fixture
async def client(
    in_memory_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[TestClient]:
    app = Octomate(
        config=OctomateConfig.model_validate(
            {
                "auth": auth_config(),
                "providers": {
                    name: {
                        "type": "openai",
                        "api_key": "synthetic",
                        "models": {"pro:v2": {}},
                    }
                    for name in ("work", "lab")
                },
            }
        )
    )
    for name in ("first", "second"):
        model = FunctionModel(
            stream_function=ScriptedStream(turns=[f"{name} answer"] * 20)
        )
        app.connect(
            InklingTentacle(
                config=inkling_config("test", "alternate", gateway=False),
                id=name,
                octomate=app,
                models={
                    "test": model,
                    "alternate": FunctionModel(
                        stream_function=ScriptedStream(
                            turns=[f"{name} alternate answer"] * 20
                        )
                    ),
                },
                deps=app.managers,
            )
        )
    app.connect(AcpChannelTentacle(id="bridge", octomate=app))
    user = await a_user("alice")
    root = app.volumes.owner_root(user.id) / "projects" / "primary"
    root.mkdir(parents=True)
    project = a_project(root, name="primary", owner_id=user.id)
    await a_registry(project)
    app.state.acp_cwd = str(project.root)
    assert app.auth is not None
    key = await app.auth.create_api_key(user.id, name="ACP client", scopes=["acp"])
    assert key.bearer is not None
    async with served_inkling_mcp(app, monkeypatch, lifespan=False):
        with TestClient(
            app, headers={"Authorization": f"Bearer {key.bearer.get_secret_value()}"}
        ) as client:
            assert client.portal is not None
            with client.portal.wrap_async_context_manager(listening(app)):
                yield client


def rpc(
    socket: WebSocketTestSession,
    method: str,
    params: dict[str, JsonValue],
    request_id: str = "call",
) -> list[dict[str, JsonValue]]:
    socket.send_json(
        {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    )
    frames: list[dict[str, JsonValue]] = []
    while True:
        frame = socket.receive_json()
        frames.append(frame)
        if frame.get("id") == request_id:
            return frames


def initialize(
    socket: WebSocketTestSession, *, elicitation: bool = False, plan: bool = False
) -> None:
    capabilities: dict[str, JsonValue] = {}
    if elicitation:
        capabilities["elicitation"] = {"form": {}}
    if plan:
        capabilities["plan"] = {}
    frames = rpc(
        socket,
        "initialize",
        {
            "protocolVersion": 1,
            "clientCapabilities": capabilities,
        },
    )
    result = frames[-1]["result"]
    assert isinstance(result, dict)
    assert result["agentInfo"] == {"name": "octomate", "version": "1"}
    assert result["agentCapabilities"] == {
        "loadSession": True,
        "mcpCapabilities": {"acp": False, "http": False, "sse": False},
        "promptCapabilities": {
            "audio": False,
            "embeddedContext": False,
            "image": False,
        },
        "sessionCapabilities": {"additionalDirectories": {}, "list": {}, "resume": {}},
    }


def new_session(socket: WebSocketTestSession) -> str:
    frames = rpc(
        socket, "session/new", {"cwd": workspace_cwd(socket), "mcpServers": []}
    )
    result = frames[-1]["result"]
    assert isinstance(result, dict)
    assert isinstance(result["sessionId"], str)
    return result["sessionId"]


def workspace_cwd(socket: WebSocketTestSession) -> str:
    app = socket.scope["app"]
    assert isinstance(app, Octomate)
    cwd = app.state.acp_cwd
    assert isinstance(cwd, str)
    return cwd


@pytest.fixture
async def extra_workspaces(client: TestClient) -> list[Volume]:
    app = client.app
    assert isinstance(app, Octomate)
    assert client.portal is not None
    async with async_session() as session:
        owner = await session.one(User, expressions=[User["username"] == "alice"])
    volumes: list[Volume] = []
    for name in ("extra", "replacement"):
        root = app.volumes.owner_root(owner.id) / "projects" / name
        root.mkdir(parents=True)
        project = a_project(root, name=name, owner_id=owner.id)
        await a_registry(project)
        volumes.append(project.volume.value)
    return volumes


def prompt(socket: WebSocketTestSession, session_id: str) -> list[dict[str, JsonValue]]:
    return rpc(
        socket,
        "session/prompt",
        {"sessionId": session_id, "prompt": [{"type": "text", "text": "hello"}]},
    )


@pytest.mark.parametrize(
    ("choice", "answer"),
    [("second:test", "second answer"), ("first:alternate", "first alternate answer")],
)
async def test_unified_model_selection_stream_and_history(
    client: TestClient, choice: str, answer: str
) -> None:
    agent_id, model = choice.split(":")
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        session_id = new_session(socket)
        app = client.app
        assert isinstance(app, Octomate)
        thread = await app.threads.get(UUID(session_id), with_messages=False)
        assert thread is not None
        async with app.nerves.events.subscribe(ThreadTopic(thread.key)) as events:
            first = prompt(socket, session_id)
            heard = []
            while True:
                event = (await events.receive()).event
                heard.append(event)
                if isinstance(event, ReflexAsleepEvent):
                    break
        assert sum(isinstance(event, RunStartedEvent) for event in heard) == 1
        assert sum(isinstance(event, RunEndedEvent) for event in heard) == 1
        assert first[-1]["result"] == {"stopReason": "end_turn"}
        assert "first answer" in str(first)
        selected = rpc(
            socket,
            "session/set_config_option",
            {"sessionId": session_id, "configId": "model", "value": choice},
        )
        assert "config_option_update" in str(selected)
        assert choice in str(selected)
        second = prompt(socket, session_id)
        assert answer in str(second)
    async with async_session() as session:
        thread = await session.get(Thread, UUID(session_id))
        assert thread is not None
        assert str(thread.id) == session_id
        assert thread.active_agent_tentacle_id == agent_id
        assert thread.active_model == model
        conversations = await session.list(Conversation)
        assert {conversation.agent_tentacle_id for conversation in conversations} == {
            "first",
            agent_id,
        }
        assert all(
            conversation.thread_id == thread.id for conversation in conversations
        )
        assert len(await session.list(AgentRun)) == 2
        assert len(await session.list(ThreadMessage)) == 4


async def test_session_tracks_selected_provider_and_rejects_stale_routes(
    client: TestClient,
) -> None:
    app = client.app
    assert isinstance(app, Octomate)
    agent = FakeAgent(id="codex", config=CodexConfig(), injected_models={"sdk": "sdk"})
    agent.permission_modes = CodexTentacle.permission_modes
    app.connect(agent)
    agent.injected_models.update({"work:pro:v2": "pro:v2", "lab:pro:v2": "pro:v2"})
    async with async_session() as session:
        owner = await session.one(User, expressions=[User["username"] == "alice"])
    await app.users.update_preferences(
        owner.id, {"agent": "codex", "agents": {"codex": {"provider": "work"}}}
    )
    assert client.portal is not None
    with (
        client.portal.wrap_async_context_manager(listening(app)),
        client.websocket_connect("/api/acp") as socket,
    ):
        initialize(socket)
        created = rpc(
            socket, "session/new", {"cwd": workspace_cwd(socket), "mcpServers": []}
        )
        result = created[-1]["result"]
        assert isinstance(result, dict)
        session_id = result["sessionId"]
        assert isinstance(session_id, str)
        assert "codex:work:pro:v2" in str(result)
        assert "codex:sdk" not in str(result)
        assert "codex:lab:pro:v2" not in str(result)
        assert prompt(socket, session_id)[-1]["result"] == {"stopReason": "end_turn"}
        assert agent.turns[-1].invocation.provider is app.providers.providers["work"]
        selection: dict[str, JsonValue] = {
            "sessionId": session_id,
            "configId": "model",
            "value": "codex:work:pro:v2",
        }
        assert "error" not in rpc(socket, "session/set_config_option", selection)[-1]
        await app.users.update_preferences(
            owner.id, {"agents": {"codex": {"provider": "lab"}}}
        )
        assert "unavailable" in str(prompt(socket, session_id))
        assert "error" in rpc(socket, "session/set_config_option", selection)[-1]
        assert len(agent.turns) == 1
        updated = rpc(
            socket,
            "session/set_config_option",
            {**selection, "value": "codex:lab:pro:v2"},
        )
        assert "codex:work:pro:v2" not in str(updated)
        assert "codex:lab:pro:v2" in str(updated)
        assert prompt(socket, session_id)[-1]["result"] == {"stopReason": "end_turn"}
        assert agent.turns[-1].invocation.provider is app.providers.providers["lab"]

    await app.users.update_preferences(
        owner.id, {"agents": {"codex": {"provider": "work"}}}
    )
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        resumed = rpc(
            socket,
            "session/resume",
            {"sessionId": session_id, "cwd": workspace_cwd(socket), "mcpServers": []},
        )
        assert "selected model is unavailable" in str(resumed)


async def test_stale_acp_preference_only_blocks_the_affected_agent(
    client: TestClient,
) -> None:
    app = client.app
    assert isinstance(app, Octomate)
    async with async_session() as session:
        owner = await session.one(User, expressions=[User["username"] == "alice"])
    await app.users.update_preferences(
        owner.id, {"agents": {"first": {"provider": "gone"}}}
    )
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        params: dict[str, JsonValue] = {"cwd": workspace_cwd(socket), "mcpServers": []}
        assert "Unknown provider 'gone'" in str(rpc(socket, "session/new", params))
        await app.users.update_preferences(
            owner.id, {"agent": "second", "agents": {"first": {"provider": "gone"}}}
        )
        created = rpc(socket, "session/new", params)
        assert "first:test" not in str(created)
        assert "second:test" in str(created)


async def test_closing_agent_is_skipped_only_for_implicit_selection(
    client: TestClient,
) -> None:
    app = client.app
    assert isinstance(app, Octomate)
    app.agents["first"].siphon.closing = True
    async with async_session() as session:
        owner = await session.one(User, expressions=[User["username"] == "alice"])
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        params: dict[str, JsonValue] = {"cwd": workspace_cwd(socket), "mcpServers": []}
        created = rpc(socket, "session/new", params)
        assert "first:test" not in str(created)
        assert "second:test" in str(created)
        await app.users.update_preferences(owner.id, {"agent": "first"})
        assert "preferred agent is unavailable" in str(
            rpc(socket, "session/new", params)
        )


async def test_resetting_model_clears_the_conversation_choice(
    client: TestClient,
) -> None:
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        session_id = new_session(socket)
        for choice, answer in (
            ("first:alternate", "first alternate answer"),
            ("first:", "first answer"),
        ):
            result = rpc(
                socket,
                "session/set_config_option",
                {"sessionId": session_id, "configId": "model", "value": choice},
            )
            assert "result" in result[-1]
            assert answer in str(prompt(socket, session_id))

    app = client.app
    assert isinstance(app, Octomate)
    thread = await app.threads.get(UUID(session_id), with_messages=False)
    assert thread is not None
    assert [handoff.to_model for handoff in thread.handoffs] == [
        None,
        "alternate",
        None,
    ]
    assert thread.active_model is None
    assert thread.conversations[0].model is None


@pytest.mark.parametrize("plan", [False, True])
async def test_todos_follow_client_capabilities_live_and_on_load(
    client: TestClient, plan: bool
) -> None:
    app = client.app
    assert isinstance(app, Octomate)
    agent = app.agents["first"]
    assert isinstance(agent, InklingTentacle)
    override_model(
        agent,
        "test",
        runtime=FunctionModel(
            stream_function=ScriptedStream(
                turns=[
                    ScriptedTurn("load_capability", {"id": "todos"}, "load"),
                    ScriptedTurn(
                        "add_todo",
                        {"content": "Check", "active_form": "Checking"},
                        "add",
                    ),
                    ScriptedTurn("write_todos", {"todos": []}, "clear"),
                    "Done",
                ]
            )
        ),
    )
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket, plan=plan)
        session_id = new_session(socket)
        live = prompt(socket, session_id)
        assert live[-1]["result"] == {"stopReason": "end_turn"}
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket, plan=not plan)
        loaded = rpc(
            socket,
            "session/load",
            {"sessionId": session_id, "cwd": workspace_cwd(socket), "mcpServers": []},
        )
        assert "result" in loaded[-1]
    async with async_session() as session:
        [conversation] = await session.list(Conversation)
    entries = [{"content": "Check", "priority": "medium", "status": "pending"}]
    for frames, identified in [(live, plan), (loaded, not plan)]:
        updates = [
            update
            for frame in frames
            if isinstance(params := frame.get("params"), dict)
            and isinstance(update := params.get("update"), dict)
            and update.get("sessionUpdate") in ("plan", "plan_update", "plan_removed")
        ]
        if identified:
            assert updates == [
                {
                    "sessionUpdate": "plan_update",
                    "plan": {
                        "type": "items",
                        "planId": str(conversation.id),
                        "entries": entries,
                    },
                },
                {"sessionUpdate": "plan_removed", "planId": str(conversation.id)},
            ]
        else:
            assert updates == [
                {"sessionUpdate": "plan", "entries": entries},
                {"sessionUpdate": "plan", "entries": []},
            ]


@pytest.mark.parametrize("partial", [False, True])
async def test_failed_prompt_reports_error_after_cleanup_and_can_continue(
    client: TestClient, partial: bool
) -> None:
    app = client.app
    assert isinstance(app, Octomate)
    agent = app.agents["first"]
    assert isinstance(agent, InklingTentacle)
    closed = False
    attempts = 0

    async def reply(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str]:
        nonlocal closed, attempts
        attempts += 1
        if attempts > 1:
            yield "Recovered answer"
            return
        try:
            if partial:
                yield "Partial answer"
            raise RuntimeError("Scripted model failure")
        finally:
            closed = True

    override_model(agent, "test", runtime=FunctionModel(stream_function=reply))
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        session_id = new_session(socket)
        frames = prompt(socket, session_id)
        assert closed
        assert not app.active_reflexes
        assert "result" not in frames[-1]
        error = frames[-1]["error"]
        assert isinstance(error, dict)
        assert error["code"] == -32603
        assert "Scripted model failure" in str(error)
        assert ("Partial answer" in str(frames[:-1])) == partial
        continued = prompt(socket, session_id)
        assert continued[-1]["result"] == {"stopReason": "end_turn"}
        assert "Recovered answer" in str(continued)
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        loaded = rpc(
            socket,
            "session/load",
            {"sessionId": session_id, "cwd": workspace_cwd(socket), "mcpServers": []},
        )
        assert "error" not in loaded[-1]
        assert ("Partial answer" in str(loaded)) == partial
        assert "Recovered answer" in str(loaded)
        assert "Scripted model failure" not in str(loaded)


@pytest.mark.parametrize("method", ["session/load", "session/resume"])
async def test_reopen_replays_only_delivered_content_in_order(
    client: TestClient, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = client.app
    assert isinstance(app, Octomate)
    agent = app.agents["first"]
    assert isinstance(agent, InklingTentacle)
    calls = 0
    effects: list[str] = []

    def echo() -> str:
        """Return a fixture result."""
        effects.append("echo")
        return "Tool result"

    async def reply(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls | DeltaThinkingCalls]:
        nonlocal calls
        calls += 1
        if calls == 1:
            yield {0: DeltaThinkingPart(content="Considering the request")}
            yield "Checking the tool"
            yield {
                1: DeltaToolCall(name="echo", json_args="{}", tool_call_id="echo-call")
            }
            return
        yield "Tool finished"

    override_model(agent, "test", runtime=FunctionModel(stream_function=reply))
    agent.capabilities.append(Toolset(FunctionToolset[AgentDeps]([echo])))
    content: list[JsonValue] = [
        {"type": "text", "text": "Read this "},
        {"type": "resource_link", "uri": "file:///example.py", "name": "example.py"},
    ]
    expected: list[JsonValue] = [
        {"sessionUpdate": "user_message_chunk", "content": block} for block in content
    ]
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        session_id = new_session(socket)
        first = rpc(
            socket, "session/prompt", {"sessionId": session_id, "prompt": content}
        )
        assert first[-1]["result"] == {"stopReason": "end_turn"}
        expected.extend(
            frame["params"]["update"]
            for frame in first[:-1]
            if isinstance(frame["params"], dict)
        )
        assert all(
            kind in str(first)
            for kind in ("agent_thought_chunk", "tool_call", "tool_call_update")
        )
        rpc(
            socket,
            "session/set_config_option",
            {"sessionId": session_id, "configId": "model", "value": "second:test"},
        )
        second = prompt(socket, session_id)
        assert second[-1]["result"] == {"stopReason": "end_turn"}
        expected.append(
            {
                "sessionUpdate": "user_message_chunk",
                "content": {"type": "text", "text": "hello"},
            }
        )
        expected.extend(
            frame["params"]["update"]
            for frame in second[:-1]
            if isinstance(frame["params"], dict)
        )
    messages_page = app.conversations.messages_page
    pages = 0

    async def small_page(
        thread_id: UUID, cursor: str | None = None, *, limit: int
    ) -> Page[StoredModelRequest | StoredModelResponse]:
        nonlocal pages
        pages += 1
        return await messages_page(thread_id, cursor, limit=2)

    monkeypatch.setattr(app.conversations, "messages_page", small_page)
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        loaded = rpc(
            socket,
            method,
            {"sessionId": session_id, "cwd": workspace_cwd(socket), "mcpServers": []},
        )
        assert "error" not in loaded[-1]
        updates = [
            frame["params"]["update"]
            for frame in loaded[:-1]
            if isinstance(frame["params"], dict)
        ]
        assert updates == (expected if method == "session/load" else [])
    assert effects == ["echo"]
    assert calls == 2
    assert pages == (3 if method == "session/load" else 0)


@pytest.mark.parametrize("partial", [False, True])
async def test_load_replays_segment_output_without_internal_tool_calls(
    client: TestClient, partial: bool
) -> None:
    app = client.app
    assert isinstance(app, Octomate)
    agent = app.agents["first"]
    assert isinstance(agent, InklingTentacle)

    async def reply(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[DeltaToolCalls]:
        yield {
            0: DeltaToolCall(
                name=info.output_tools[0].name,
                json_args=json.dumps(
                    {
                        "response": [
                            {"type": "reply", "data": {"id": "hidden-reply"}},
                            {"type": "markdown", "data": {"text": "**Answer**"}},
                            {"type": "text", "data": {"text": "Segment response"}},
                        ]
                    }
                ),
                tool_call_id="output-call",
            )
        }
        if partial:
            yield {0: DeltaToolCall(json_args=" ")}
            raise RuntimeError("Segment stream failed")

    override_model(agent, "test", runtime=FunctionModel(stream_function=reply))
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        session_id = new_session(socket)
        frames = prompt(socket, session_id)
        assert ("error" in frames[-1]) == partial
        assert "Segment response" in str(frames)
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        loaded = rpc(
            socket,
            "session/load",
            {"sessionId": session_id, "cwd": workspace_cwd(socket), "mcpServers": []},
        )
        assert "error" not in loaded[-1]
        assert str(loaded).count("**Answer**") == 1
        assert str(loaded).count("Segment response") == 1
        assert "hidden-reply" not in str(loaded)
        assert "output-call" not in str(loaded)
        assert "Final result processed" not in str(loaded)


@pytest.mark.parametrize("method", ["session/load", "session/resume"])
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize(
    ("choice", "answer"),
    [("second:test", "second answer"), ("first:alternate", "first alternate answer")],
)
async def test_reopen_preserves_selected_model_without_duplicate_history(
    client: TestClient, method: str, legacy: bool, choice: str, answer: str
) -> None:
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        session_id = new_session(socket)
        rpc(
            socket,
            "session/set_config_option",
            {"sessionId": session_id, "configId": "model", "value": choice},
        )
        assert answer in str(prompt(socket, session_id))
    if legacy:
        async with async_session() as session:
            for message in await session.list(ThreadMessage):
                message.raw = ""
            await session.commit()
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        listing = rpc(socket, "session/list", {})
        assert session_id in str(listing)
        loaded = rpc(
            socket,
            method,
            {"sessionId": session_id, "cwd": workspace_cwd(socket), "mcpServers": []},
        )
        assert choice in str(loaded)
        assert ("agent_message_chunk" in str(loaded)) == (method == "session/load")
        assert answer in str(prompt(socket, session_id))
    async with async_session() as session:
        assert len(await session.list(AgentRun)) == 2
        assert len(await session.list(ThreadMessage)) == 4


@pytest.mark.parametrize("move", [False, True])
async def test_empty_session_reopens_and_attachment_is_exclusive(
    client: TestClient,
    move: bool,
) -> None:
    with client.websocket_connect("/api/acp") as first:
        initialize(first)
        session_id = new_session(first)
        cwd = workspace_cwd(first)
        with client.websocket_connect("/api/acp") as second:
            initialize(second)
            result = rpc(
                second,
                "session/resume",
                {
                    "sessionId": session_id,
                    "cwd": workspace_cwd(second),
                    "mcpServers": [],
                },
            )
            assert "already attached" in str(result)
            assert "not attached" in str(prompt(second, session_id))
    if move:
        app = client.app
        assert isinstance(app, Octomate)
        thread = await app.threads.get(UUID(session_id), with_messages=False)
        assert thread is not None
        assert thread.owner_id is not None
        project = await app.projects.get(thread.owner_id, thread=thread)
        assert project is not None
        cwd = str(Path(cwd).with_name("relocated"))
        async with async_session() as session:
            volume = await session.get(Volume, project.volume_id)
            assert volume is not None
            volume.storage = app.volumes.host_storage.get(Path(cwd))
            await session.commit()
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        assert session_id in str(rpc(socket, "session/list", {"cwd": cwd}))
        assert (
            "error"
            not in rpc(
                socket,
                "session/resume",
                {
                    "sessionId": session_id,
                    "cwd": cwd,
                    "mcpServers": [],
                },
            )[-1]
        )


async def test_foreign_account_cannot_load_list_or_prompt(client: TestClient) -> None:
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        session_id = new_session(socket)
    app = client.app
    assert isinstance(app, Octomate)
    assert app.auth is not None
    other = await a_user("bob")
    key = await app.auth.create_api_key(other.id, name="other", scopes=["acp"])
    assert key.bearer is not None
    with client.websocket_connect(
        "/api/acp", headers={"Authorization": f"Bearer {key.bearer.get_secret_value()}"}
    ) as socket:
        initialize(socket)
        assert session_id not in str(rpc(socket, "session/list", {}))
        assert "unavailable" in str(
            rpc(
                socket,
                "session/load",
                {
                    "sessionId": session_id,
                    "cwd": workspace_cwd(socket),
                    "mcpServers": [],
                },
            )
        )
        assert "not attached" in str(prompt(socket, session_id))


@pytest.mark.parametrize("method", ["session/load", "session/resume"])
async def test_reopen_requires_the_stored_owner_not_only_the_chat_address(
    client: TestClient, method: str
) -> None:
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        session_id = new_session(socket)
    other = await a_user("bob")
    async with async_session() as session:
        thread = await session.get(Thread, UUID(session_id))
        assert thread is not None
        thread.owner_id = other.id
        await session.commit()
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        result = rpc(
            socket,
            method,
            {"sessionId": session_id, "cwd": workspace_cwd(socket), "mcpServers": []},
        )
        assert "Only the thread owner" in str(result)
        assert "not attached" in str(prompt(socket, session_id))


@pytest.mark.parametrize("path", ["/api/acp/claude", "/api/acp/codex"])
def test_provider_routes_are_removed(client: TestClient, path: str) -> None:
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(path):
        pass


@pytest.mark.parametrize(
    "params",
    [
        {"cwd": "relative", "mcpServers": []},
        {"cwd": "/", "additionalDirectories": ["/extra"], "mcpServers": []},
        {
            "cwd": "/",
            "mcpServers": [
                {
                    "name": "remote",
                    "type": "http",
                    "url": "https://example.com/mcp",
                    "headers": [],
                }
            ],
        },
        {
            "cwd": "/",
            "mcpServers": [
                {
                    "name": "process",
                    "command": "/bin/echo",
                    "args": ["not-run"],
                    "env": [],
                }
            ],
        },
        {
            "cwd": "/",
            "mcpServers": [
                {
                    "name": "unsupported",
                    "type": "sse",
                    "url": "http://example.com",
                    "headers": [],
                }
            ],
        },
    ],
)
async def test_invalid_session_creates_no_thread(
    client: TestClient, params: dict[str, JsonValue]
) -> None:
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        assert "error" in rpc(socket, "session/new", params)[-1]
    async with async_session() as session:
        assert not await session.list(
            Thread, expressions=[Thread["channel_tentacle_id"] == "bridge"]
        )


@pytest.mark.parametrize("method", ["session/load", "session/resume"])
@pytest.mark.parametrize(
    "server",
    [
        {"name": "process", "command": "/bin/echo", "args": [], "env": []},
        {
            "name": "remote",
            "type": "http",
            "url": "https://example.com/mcp",
            "headers": [],
        },
        {
            "name": "remote",
            "type": "sse",
            "url": "https://example.com/sse",
            "headers": [],
        },
    ],
)
async def test_reopen_refuses_mcp_without_attaching(
    client: TestClient, method: str, server: dict[str, JsonValue]
) -> None:
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        session_id = new_session(socket)
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        frames = rpc(
            socket,
            method,
            {
                "sessionId": session_id,
                "cwd": "/",
                "mcpServers": [server],
            },
        )
        assert "Session-supplied MCP servers are not supported" in str(frames)
        assert "not attached" in str(prompt(socket, session_id))


async def test_initialize_required_and_unknown_model_leaves_selection(
    client: TestClient,
) -> None:
    with client.websocket_connect("/api/acp") as socket:
        assert "Initialize first" in str(
            rpc(socket, "session/new", {"cwd": "/", "mcpServers": []})
        )
        initialize(socket)
        assert "Already initialized" in str(
            rpc(socket, "initialize", {"protocolVersion": 1})
        )
        session_id = new_session(socket)
        assert "Unknown configuration" in str(
            rpc(
                socket,
                "session/set_config_option",
                {
                    "sessionId": session_id,
                    "configId": "model",
                    "value": "missing:model",
                },
            )
        )
        assert "first answer" in str(prompt(socket, session_id))


@pytest.mark.parametrize("cancel", [False, True])
async def test_questions_resume_or_cancel_through_reflex(
    client: TestClient, cancel: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = client.app
    assert isinstance(app, Octomate)
    model = FunctionModel(
        stream_function=ScriptedStream(
            turns=[
                ScriptedTurn(
                    "ask_questions",
                    {
                        "questions": [
                            {"question": "Which color?", "choices": ["blue", "green"]}
                        ]
                    },
                    "ask-color",
                ),
                "Selected blue",
            ]
        )
    )
    app.connect(
        InklingTentacle(
            config=inkling_config("test", gateway=False),
            id="questions",
            octomate=app,
            models={"test": model},
            capabilities=[AskCapability()],
            deps=app.managers,
        )
    )
    assert client.portal is not None
    with (
        client.portal.wrap_async_context_manager(listening(app)),
        client.websocket_connect("/api/acp") as socket,
    ):
        initialize(socket, elicitation=True)
        session_id = new_session(socket)
        rpc(
            socket,
            "session/set_config_option",
            {"sessionId": session_id, "configId": "model", "value": "questions:test"},
        )
        socket.send_json(
            {
                "jsonrpc": "2.0",
                "id": "prompt",
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": "ask me"}],
                },
            }
        )
        while True:
            frame = socket.receive_json()
            assert "error" not in frame, frame
            assert frame.get("id") != "prompt", frame
            if frame.get("method") == "elicitation/create":
                break
        thread = await app.threads.get(UUID(session_id), with_messages=False)
        assert thread is not None
        dispatched = Mock(wraps=app.nerves.signals.dispatch)
        delivered = Mock(wraps=app.nerves.signals.deliver)
        monkeypatch.setattr(app.nerves.signals, "dispatch", dispatched)
        monkeypatch.setattr(app.nerves.signals, "deliver", delivered)
        if cancel:
            socket.send_json(
                {
                    "jsonrpc": "2.0",
                    "method": "session/cancel",
                    "params": {"sessionId": session_id},
                }
            )
        else:
            socket.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": frame["id"],
                    "result": {"action": "accept", "content": {"answer": "blue"}},
                }
            )
        while True:
            frame = socket.receive_json()
            if frame.get("id") == "prompt":
                break
        assert frame["result"] == {"stopReason": "cancelled" if cancel else "end_turn"}
        interruptions = [
            sent
            for sent in dispatched.call_args_list
            if isinstance(sent.args[1], AsleepSignal)
        ]
        # A deferred question may have settled before the client cancels it.
        assert interruptions in (
            [[], [call(AgentTopic("questions"), AsleepSignal(thread=thread.key))]]
            if cancel
            else [[]]
        )
        delivered.assert_not_called()
    assert not app.active_reflexes


@pytest.mark.parametrize("decision", ["allow", "deny", "cancel", "disconnect"])
async def test_agent_permissions_and_cancellation(
    client: TestClient, decision: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = client.app
    assert isinstance(app, Octomate)
    calls: list[str] = []

    def echo() -> str:
        """Return a fixture response after approval."""
        calls.append("echo")
        return "Tool answered"

    toolset = FunctionToolset[AgentDeps]([echo], requires_approval=True)
    script = ScriptedStream(
        turns=[ScriptedTurn("echo", {}, "tool-call"), "Tool finished"]
    )

    async def reply(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        assert "echo" in {tool.name for tool in info.function_tools}
        assert info.instructions is not None
        assert "- tentacles: Discover and manage MCP tools" in info.instructions
        async for chunk in script(messages, info):
            yield chunk

    model = FunctionModel(stream_function=reply)
    app.connect(
        InklingTentacle(
            config=inkling_config("test"),
            id="tools",
            octomate=app,
            models={"test": model},
            capabilities=[Toolset(toolset)],
            deps=app.managers,
        )
    )
    assert client.portal is not None
    with (
        client.portal.wrap_async_context_manager(listening(app)),
        client.websocket_connect("/api/acp") as socket,
    ):
        initialize(socket)
        session_id = new_session(socket)
        rpc(
            socket,
            "session/set_config_option",
            {"sessionId": session_id, "configId": "model", "value": "tools:test"},
        )
        socket.send_json(
            {
                "jsonrpc": "2.0",
                "id": "prompt",
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": "use the tool"}],
                },
            }
        )
        while True:
            frame = socket.receive_json()
            assert frame.get("id") != "prompt", frame
            if frame.get("method") == "session/request_permission":
                assert frame["params"]["toolCall"]["status"] == "pending"
                break
        thread = await app.threads.get(UUID(session_id), with_messages=False)
        assert thread is not None
        dispatched = Mock(wraps=app.nerves.signals.dispatch)
        delivered = Mock(wraps=app.nerves.signals.deliver)
        monkeypatch.setattr(app.nerves.signals, "dispatch", dispatched)
        monkeypatch.setattr(app.nerves.signals, "deliver", delivered)
        if decision != "disconnect":
            # Configuration remains usable while a request waits for human input.
            selection = rpc(
                socket,
                "session/set_config_option",
                {"sessionId": session_id, "configId": "model", "value": "second:test"},
            )
            assert "error" not in selection[-1]
            if decision == "cancel":
                socket.send_json(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/cancel",
                        "params": {"sessionId": session_id},
                    }
                )
            else:
                socket.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": frame["id"],
                        "result": {
                            "outcome": {"outcome": "selected", "optionId": decision}
                        },
                    }
                )
            while True:
                frame = socket.receive_json()
                if frame.get("id") == "prompt":
                    break
            assert frame["result"] == {
                "stopReason": "cancelled" if decision == "cancel" else "end_turn"
            }
            assert "second answer" in str(prompt(socket, session_id))
    interruptions = [
        sent
        for sent in dispatched.call_args_list
        if isinstance(sent.args[1], AsleepSignal)
    ]
    # A deferred approval may have settled before cancellation or disconnect.
    assert interruptions in (
        [[], [call(AgentTopic("tools"), AsleepSignal(thread=thread.key))]]
        if decision in {"cancel", "disconnect"}
        else [[]]
    )
    delivered.assert_not_called()
    assert calls == (["echo"] if decision == "allow" else [])
    assert not app.active_reflexes
    bridge = app.tentacles["bridge"]
    assert isinstance(bridge, AcpChannelTentacle)
    assert not bridge.clients


@pytest.mark.parametrize("source", ["acp", "core"])
async def test_cancel_targets_the_running_agent_after_selection_changes(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    app = client.app
    assert isinstance(app, Octomate)
    agent = app.agents["first"]
    assert isinstance(agent, InklingTentacle)
    closed = False

    async def reply(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str]:
        nonlocal closed
        try:
            yield "Still working"
            await asyncio.Event().wait()
        finally:
            closed = True

    override_model(agent, "test", runtime=FunctionModel(stream_function=reply))
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        session_id = new_session(socket)
        socket.send_json(
            {
                "jsonrpc": "2.0",
                "id": "prompt",
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": "work"}],
                },
            }
        )
        while True:
            frame = socket.receive_json()
            assert frame.get("id") != "prompt", frame
            if frame.get("method") == "session/update" and "Still working" in str(
                frame
            ):
                break
        rpc(
            socket,
            "session/set_config_option",
            {
                "sessionId": session_id,
                "configId": "model",
                "value": "second:test",
            },
        )
        thread = await app.threads.get(UUID(session_id), with_messages=False)
        assert thread is not None
        dispatched = Mock(wraps=app.nerves.signals.dispatch)
        delivered = Mock(wraps=app.nerves.signals.deliver)
        monkeypatch.setattr(app.nerves.signals, "dispatch", dispatched)
        monkeypatch.setattr(app.nerves.signals, "deliver", delivered)
        if source == "acp":
            socket.send_json(
                {
                    "jsonrpc": "2.0",
                    "method": "session/cancel",
                    "params": {"sessionId": session_id},
                }
            )
        else:
            assert client.portal is not None
            assert client.portal.call(app.interrupt_thread, thread.key)
        while True:
            frame = socket.receive_json()
            if frame.get("id") == "prompt":
                break
        assert frame["result"] == {"stopReason": "cancelled"}
        assert closed
        assert not app.active_reflexes
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        loaded = rpc(
            socket,
            "session/load",
            {"sessionId": session_id, "cwd": workspace_cwd(socket), "mcpServers": []},
        )
        assert "error" not in loaded[-1]
        assert "Still working" in str(loaded)
        assert "config_option_update" not in str(loaded)
    assert dispatched.call_args_list == [
        call(AgentTopic("first"), AsleepSignal(thread=thread.key))
    ]
    delivered.assert_not_called()
    assert closed
    assert not app.active_reflexes


async def test_permission_config_and_empty_model_catalog(client: TestClient) -> None:
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        session_id = new_session(socket)
        frames = rpc(
            socket,
            "session/set_config_option",
            {"sessionId": session_id, "configId": "mode", "value": "dontAsk"},
        )
        assert "dontAsk" in str(frames)
        assert "error" not in frames[-1]
        assert (
            "error"
            in rpc(
                socket,
                "session/set_config_option",
                {"sessionId": session_id, "configId": "mode", "value": "invalid"},
            )[-1]
        )
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        frames = rpc(
            socket,
            "session/resume",
            {"sessionId": session_id, "cwd": workspace_cwd(socket), "mcpServers": []},
        )
        assert "dontAsk" in str(frames)
    app = client.app
    assert isinstance(app, Octomate)
    for agent in app.agents.values():
        agent.deps.providers.register_models(agent.id, ModelCatalog({}))
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        assert "No agent models" in str(
            rpc(socket, "session/new", {"cwd": "/", "mcpServers": []})
        )


@pytest.mark.parametrize("frame", ["not json", "[]", "{}"])
def test_invalid_frames_close_the_connection(client: TestClient, frame: str) -> None:
    with client.websocket_connect("/api/acp") as socket:
        socket.send_text(frame)
        with pytest.raises(WebSocketDisconnect) as error:
            socket.receive_json()
        assert error.value.code == 1008


async def test_workspace_filter_matches_the_actual_primary_directory(
    client: TestClient, tmp_path: Path
) -> None:
    app = client.app
    assert isinstance(app, Octomate)
    async with async_session() as session:
        owner = await session.one(User, expressions=[User["username"] == "alice"])
    root = tmp_path / "other"
    root.mkdir()
    project = a_project(root, name="other", owner_id=owner.id)
    await a_registry(project)
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        first = new_session(socket)
        second = new_session(socket)
        other = rpc(socket, "session/new", {"cwd": str(root), "mcpServers": []})[-1][
            "result"
        ]
        assert isinstance(other, dict)
        listing = rpc(socket, "session/list", {"cwd": workspace_cwd(socket)})
        assert first in str(listing)
        assert second in str(listing)
        assert str(other["sessionId"]) not in str(listing)
        subdirectory = root / "src"
        subdirectory.mkdir()
        alias = tmp_path / "project-alias"
        alias.symlink_to(root, target_is_directory=True)
        for cwd in (alias, subdirectory):
            assert '"sessions": []' in json.dumps(
                rpc(socket, "session/list", {"cwd": str(cwd)})
            )


async def test_listing_sessions_does_not_create_or_touch_volumes(
    client: TestClient,
) -> None:
    app = client.app
    assert isinstance(app, Octomate)
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        opened = new_session(socket)
        second = new_session(socket)
        async with async_session() as session:
            before = {
                volume.id: volume.last_used_at for volume in await session.list(Volume)
            }
        listing = rpc(socket, "session/list", {})[-1]["result"]
        assert isinstance(listing, dict)
        sessions = listing["sessions"]
        assert isinstance(sessions, list)
        assert [item["sessionId"] for item in sessions if isinstance(item, dict)] == [
            second,
            opened,
        ]
        remaining = rpc(socket, "session/list", {"cursor": "1"})[-1]["result"]
        assert isinstance(remaining, dict)
        assert remaining["sessions"] == sessions[1:]
        assert remaining.get("nextCursor") is None
    async with async_session() as session:
        assert {
            volume.id: volume.last_used_at for volume in await session.list(Volume)
        } == before
    assert not list(app.volumes.host_storage.volumes_dir.glob("*/tree/*"))


class ApprovingClaudeClient(FakeClaudeClient):
    async def receive_response(self) -> AsyncIterator[ClaudeMessage]:
        options = self.last_options
        assert isinstance(options, ClaudeAgentOptions)
        assert options.can_use_tool is not None
        await options.can_use_tool(
            "Bash",
            {"command": "echo fixture"},
            ToolPermissionContext(tool_use_id="t1", description="Run fixture command"),
        )
        async for event in super().receive_response():
            yield event


@pytest.mark.parametrize("decision", ["allow", "deny"])
async def test_native_live_approval_returns_to_existing_run(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    app = client.app
    assert isinstance(app, Octomate)
    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", ApprovingClaudeClient)
    agent = app.connect(
        ClaudeTentacle(app, config=ClaudeCodeConfig(gateway=False), deps=app.managers)
    )
    agent.deps.providers.register_models(
        agent.id,
        ModelCatalog(
            {"anthropic:sonnet": ModelMeta()}, default_model="anthropic:sonnet"
        ),
    )
    assert client.portal is not None
    with (
        client.portal.wrap_async_context_manager(listening(app)),
        client.websocket_connect("/api/acp") as socket,
    ):
        initialize(socket)
        session_id = new_session(socket)
        rpc(
            socket,
            "session/set_config_option",
            {
                "sessionId": session_id,
                "configId": "model",
                "value": "claude:anthropic:sonnet",
            },
        )
        socket.send_json(
            {
                "jsonrpc": "2.0",
                "id": "prompt",
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": "hello"}],
                },
            }
        )
        while True:
            frame = socket.receive_json()
            assert frame.get("id") != "prompt", frame
            if frame.get("method") == "session/request_permission":
                assert frame["params"]["toolCall"]["status"] == "pending"
                break
        socket.send_json(
            {
                "jsonrpc": "2.0",
                "id": frame["id"],
                "result": {"outcome": {"outcome": "selected", "optionId": decision}},
            }
        )
        while True:
            frame = socket.receive_json()
            if frame.get("id") == "prompt":
                break
        assert frame["result"] == {"stopReason": "end_turn"}
    async with async_session() as session:
        assert len(await session.list(AgentRun)) == 1
    assert not app.active_reflexes
    assert not agent.pendings


@pytest.mark.parametrize("method", ["session/load", "session/resume"])
@pytest.mark.parametrize("additional", [None, [], "replacement"])
async def test_session_workspaces_keep_cwd_and_replace_additional_roots(
    client: TestClient,
    extra_workspaces: list[Volume],
    method: str,
    additional: list[str] | str | None,
) -> None:
    app = client.app
    assert isinstance(app, Octomate)
    assert client.portal is not None
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        cwd = workspace_cwd(socket)
        result = rpc(
            socket,
            "session/new",
            {
                "cwd": cwd,
                "additionalDirectories": [str(extra_workspaces[0].path)],
                "mcpServers": [],
            },
        )[-1]["result"]
        assert isinstance(result, dict)
        session_id = result["sessionId"]
        assert isinstance(session_id, str)
        thread = await app.threads.get(UUID(session_id), with_messages=False)
        assert thread is not None
        assert thread.owner_id is not None
        project = await app.projects.get(thread.owner_id, thread=thread)
        assert project is not None
        primary = project.volume.value
        assert str(primary.path) == cwd
        assert [item.volume_id for item in await thread.additional_projects] == [
            extra_workspaces[0].id
        ]

        async def use_workspace() -> None:
            async with app.invocations.invoke(
                app.agents["first"],
                preferences={
                    "habitat": HabitatPreferences(name="native", mode="native")
                },
                owner_id=thread.owner_id,
                thread=thread,
                conversation=Conversation(
                    thread_id=thread.id, agent_tentacle_id="first"
                ),
            ) as invocation:
                assert str(invocation.cwd) == cwd
                assert invocation.additional_dirs == [extra_workspaces[0].path]
                (Path(invocation.cwd) / "relative.txt").write_text("primary")
                (Path(invocation.additional_dirs[0]) / "extra.txt").write_text(
                    "additional"
                )

        client.portal.call(use_workspace)
        assert (Path(cwd) / "relative.txt").read_text() == "primary"
        assert (extra_workspaces[0].path / "extra.txt").read_text() == "additional"
        assert (
            await app.volumes.get(thread.owner_id, thread_id=thread.id, usage="tree")
            is None
        )
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        wrong = rpc(
            socket,
            method,
            {
                "sessionId": session_id,
                "cwd": str(extra_workspaces[1].path),
                "mcpServers": [],
            },
        )
        assert "does not belong to its project" in str(wrong)
        assert "not attached" in str(prompt(socket, session_id))
        params: dict[str, JsonValue] = {
            "sessionId": session_id,
            "cwd": cwd,
            "mcpServers": [],
        }
        expected = [extra_workspaces[1]] if additional == "replacement" else []
        if additional is not None:
            params["additionalDirectories"] = [str(volume.path) for volume in expected]
        assert "result" in rpc(socket, method, params)[-1]
    reopened = await app.threads.get(UUID(session_id), with_messages=False)
    assert reopened is not None
    assert [item.volume_id for item in await reopened.additional_projects] == [
        volume.id for volume in expected
    ]

    async def use_reopened_workspace() -> None:
        async with app.invocations.invoke(
            app.agents["first"],
            preferences={"habitat": HabitatPreferences(name="native", mode="native")},
            owner_id=reopened.owner_id,
            thread=reopened,
            conversation=Conversation(thread_id=reopened.id, agent_tentacle_id="first"),
        ) as invocation:
            assert str(invocation.cwd) == cwd
            assert invocation.workspace.storage.volume.id == primary.id
            assert invocation.additional_dirs == [volume.path for volume in expected]

    client.portal.call(use_reopened_workspace)


@pytest.mark.parametrize("provider", ["srt", "sbx"])
async def test_session_paths_use_the_selected_habitat(
    client: TestClient, provider: str
) -> None:
    app = client.app
    assert isinstance(app, Octomate)
    app.habitats.pools["selected"] = replace(
        app.habitats.pool("native"),
        name="selected",
        config=SrtHabitatConfig(reh_dir=Path("/runtime"))
        if provider == "srt"
        else SbxHabitatConfig(image="sandbox@sha256:" + "a" * 64),
    )
    async with async_session() as session:
        owner = await session.one(User, expressions=[User["username"] == "alice"])
    selected = HabitatPreferences(name="selected", mode="workspace")
    await app.users.update_preferences(
        owner.id, {"agents": {"first": {"habitat": selected}}}
    )
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        host = workspace_cwd(socket)
        cwd = f"/volumes/projects/{Path(host).name}" if provider == "sbx" else host
        result = rpc(socket, "session/new", {"cwd": cwd, "mcpServers": []})[-1][
            "result"
        ]
        assert isinstance(result, dict)
        listing = rpc(socket, "session/list", {"cwd": cwd})
        assert cwd in str(listing)
        changed = rpc(
            socket,
            "session/set_config_option",
            {
                "sessionId": result["sessionId"],
                "configId": "model",
                "value": "second:test",
            },
        )
        if provider == "sbx":
            assert "different workspace paths" in str(changed)
        else:
            assert "result" in changed[-1]


@pytest.mark.parametrize(
    "directory", ["relative", "/unregistered", "duplicate", "subdirectory"]
)
def test_additional_roots_must_be_owned_workspace_roots(
    client: TestClient, directory: str
) -> None:
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        cwd = workspace_cwd(socket)
        match directory:
            case "duplicate":
                extra = cwd
            case "subdirectory":
                extra = f"{cwd}/src"
            case _:
                extra = directory
        frames = rpc(
            socket,
            "session/new",
            {
                "cwd": cwd,
                "additionalDirectories": [extra],
                "mcpServers": [],
            },
        )
        assert "error" in frames[-1]
        assert '"sessions": []' in json.dumps(rpc(socket, "session/list", {}))


async def test_additional_roots_cannot_use_another_owners_workspace(
    client: TestClient, tmp_path: Path
) -> None:
    app = client.app
    assert isinstance(app, Octomate)
    assert client.portal is not None
    owner = await a_user("bob")
    root = tmp_path / "foreign"
    root.mkdir()
    project = a_project(root, name="foreign", owner_id=owner.id)
    await a_registry(project)
    source = await app.threads.ensure(
        ThreadKey(channel_tentacle_id="test", chat_type="thread", chat_id="foreign"),
        project=project,
        owner_id=owner.id,
    )
    workspace = client.portal.call(app.workspaces.resolve, source.id, project, owner.id)
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        frames = rpc(
            socket,
            "session/new",
            {
                "cwd": workspace_cwd(socket),
                "additionalDirectories": [str(workspace.path)],
                "mcpServers": [],
            },
        )
        assert "owned project workspace" in str(frames)
        assert '"sessions": []' in json.dumps(rpc(socket, "session/list", {}))


@pytest.mark.parametrize("method", ["session/load", "session/resume"])
@pytest.mark.parametrize("switch_model", [False, True])
async def test_reopen_preserves_cwd_when_project_storage_moves(
    client: TestClient, method: str, switch_model: bool
) -> None:
    app = client.app
    assert isinstance(app, Octomate)
    assert client.portal is not None
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        session_id = new_session(socket)
        cwd = workspace_cwd(socket)
        assert "result" in prompt(socket, session_id)[-1]
        if switch_model:
            assert (
                "result"
                in rpc(
                    socket,
                    "session/set_config_option",
                    {
                        "sessionId": session_id,
                        "configId": "model",
                        "value": "second:test",
                    },
                )[-1]
            )
    thread = await app.threads.get(UUID(session_id), with_messages=False)
    assert thread is not None
    assert thread.owner_id is not None
    project = await app.projects.get(thread.owner_id, thread=thread)
    assert project is not None
    original = project.volume.value
    relocated = Path(cwd).with_name("relocated")
    async with async_session() as session:
        volume = await session.get(Volume, original.id)
        assert volume is not None
        volume.storage = app.volumes.host_storage.get(relocated)
        await session.commit()
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        wrong = rpc(
            socket,
            method,
            {
                "sessionId": session_id,
                "cwd": str(relocated),
                "mcpServers": [],
            },
        )
        assert "cwd does not match" in str(wrong)
        async with async_session() as session:
            volume = await session.get(Volume, original.id)
            assert volume is not None
            volume.storage = app.volumes.host_storage.get(Path(cwd))
            await session.commit()
        response = rpc(
            socket,
            method,
            {
                "sessionId": session_id,
                "cwd": cwd,
                "mcpServers": [],
            },
        )
        assert "result" in response[-1]
        workspace = client.portal.call(
            app.workspaces.resolve, thread.id, project, thread.owner_id
        )
        assert workspace.volume.id == original.id
        assert str(workspace.path) == cwd
        assert thread.project_id == project.id


async def test_session_can_select_a_project_beyond_the_first_page(
    client: TestClient, tmp_path: Path
) -> None:
    app = client.app
    assert isinstance(app, Octomate)
    async with async_session() as session:
        owner = await session.one(User, expressions=[User["username"] == "alice"])
    projects = [
        a_project(tmp_path / f"project-{index}", owner_id=owner.id)
        for index in range(101)
    ]
    await a_registry(*projects)
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        result = rpc(
            socket,
            "session/new",
            {"cwd": str(projects[-1].root), "mcpServers": []},
        )[-1]["result"]
        assert isinstance(result, dict)
        assert isinstance(result["sessionId"], str)
        thread = await app.threads.get(UUID(result["sessionId"]), with_messages=False)
        assert thread is not None
        assert thread.project_id == projects[-1].id


@pytest.mark.parametrize("change", ["archive", "move"])
async def test_session_resolves_current_additional_projects_before_each_run(
    client: TestClient, extra_workspaces: list[Volume], change: str
) -> None:
    app = client.app
    assert isinstance(app, Octomate)
    assert client.portal is not None
    with client.websocket_connect("/api/acp") as socket:
        initialize(socket)
        result = rpc(
            socket,
            "session/new",
            {
                "cwd": workspace_cwd(socket),
                "additionalDirectories": [str(extra_workspaces[0].path)],
                "mcpServers": [],
            },
        )[-1]["result"]
        assert isinstance(result, dict)
        assert isinstance(result["sessionId"], str)
        thread = await app.threads.get(UUID(result["sessionId"]), with_messages=False)
        assert thread is not None
        assert thread.owner_id is not None
        async with async_session() as session:
            project = await session.one(
                Project,
                expressions=[Project["volume_id"] == extra_workspaces[0].id],
            )
            match change:
                case "archive":
                    project.enabled = False
                case "move":
                    volume = await project.volume
                    volume.storage = app.volumes.host_storage.get(
                        volume.path.with_name("moved")
                    )
            await session.commit()

        async def use_current_workspace() -> None:
            async with app.invocations.invoke(
                app.agents["first"],
                preferences={
                    "habitat": HabitatPreferences(name="native", mode="native")
                },
                owner_id=thread.owner_id,
                thread=thread,
                conversation=Conversation(
                    thread_id=thread.id, agent_tentacle_id="first"
                ),
            ) as invocation:
                expected = (
                    []
                    if change == "archive"
                    else [extra_workspaces[0].path.with_name("moved")]
                )
                assert invocation.additional_dirs == expected

        client.portal.call(use_current_workspace)
