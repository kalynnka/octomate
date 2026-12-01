"""Outbound ACP runs use ordinary threads, reflex dispatch, and deferred actions."""

import asyncio
import json
import sys
from collections.abc import AsyncGenerator
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import acp
import pytest
from anyio import Path as AsyncPath
from fastapi.testclient import TestClient
from pydantic_ai.tools import DeferredToolResults
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import AcpAgentConfig, OctomateConfig
from octomate.database import async_session
from octomate.events import (
    ActionBatchEvent,
    ReflexAsleepEvent,
    RunEndedEvent,
    RunResultEvent,
    RunStartedEvent,
)
from octomate.mcp.gateway import CONVERSATION_HEADER
from octomate.nerve import ThreadTopic
from octomate.schemas.auth import RuntimeApiKey
from octomate.schemas.conversation import Conversation
from octomate.schemas.deferred import DeferredActionBatch
from octomate.schemas.events import MessageEvent
from octomate.schemas.messages import ModelResponse
from octomate.schemas.runs import AgentRun
from octomate.schemas.segments import TextSegment
from octomate.schemas.thread import MessageBinding, Thread, ThreadKey, ThreadMessage
from octomate.schemas.user import UserProfile
from octomate.signals import (
    AsleepSignal,
    DeferredActionBatchResponse,
    UserMessageSignal,
)
from octomate.tentacles.acp.base import AcpAgentTentacle
from octomate.tentacles.acp.channel import AcpChannelTentacle
from octomate.tentacles.acp.client import AcpProvider
from tests.agent.acp.test_client import adapter_environment as adapter_environment
from tests.agent.acp.test_routes import initialize, new_session, rpc
from tests.support.invocations import invocation_for
from tests.support.managers import a_project, a_registry
from tests.support.nerve import listening, publish_signal, settled
from tests.support.users import a_user, auth_config


@pytest.fixture
def custom_provider(tmp_path: Path) -> AcpProvider:
    return AcpProvider.model_validate(
        {
            "command": sys.executable,
            "args": [str(Path(__file__).with_name("fixtures") / "acp_agent.py")],
            "env": {
                "ACP_TEST_LOG": str(tmp_path / "custom-requests.jsonl"),
                "ACP_TEST_MODELS": "grouped",
                "ACP_TEST_TEXT": "custom harness answer",
            },
        }
    )


@pytest.mark.parametrize("supports_close", [False, True])
@pytest.mark.parametrize("habitat", ["native", "srt"])
async def test_catalog_discovery_closes_its_temporary_session_when_supported(
    custom_provider: AcpProvider,
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    supports_close: bool,
    habitat: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = AcpProvider.model_validate(
        {
            **custom_provider.model_dump(),
            "env": {
                **custom_provider.env,
                "ACP_TEST_CLOSE": "1" if supports_close else "0",
            },
        }
    )
    host = Octomate(
        config=OctomateConfig.model_validate(
            {"habitats": {"selected": {"provider": habitat}}}
        )
    )
    agent = AcpAgentTentacle(
        "custom",
        host,
        auth=host.auth,
        habitats=host.habitats["selected"],
        config=AcpAgentConfig(provider=provider),
    )
    async with agent:
        assert ("ACP cannot verify delegation" in caplog.text) == (habitat == "srt")
        assert set(agent.models) == {"fast", "careful"}
        messages = [
            json.loads(line)["message"]
            for line in (tmp_path / "custom-requests.jsonl").read_text().splitlines()
        ]
        closing = [one for one in messages if one["method"] == "session/close"]
        assert len(closing) == int(supports_close)
        if supports_close:
            assert messages[-1] == closing[0]
            assert closing[0]["params"] == {"sessionId": "native-1"}


@pytest.mark.parametrize("catalog", ["grouped", "flat", "none"])
@pytest.mark.parametrize("reopen", ["load", "resume"])
async def test_custom_harness_discovers_selects_and_reopens(
    custom_provider: AcpProvider,
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    catalog: str,
    reopen: str,
) -> None:
    provider = AcpProvider.model_validate(
        {
            **custom_provider.model_dump(),
            "env": {
                **custom_provider.env,
                "ACP_TEST_MODELS": "" if catalog == "none" else catalog,
                "ACP_TEST_USAGE": "1",
                "ACP_TEST_LOAD": "1" if reopen == "load" else "0",
            },
        }
    )
    app = Octomate(config=OctomateConfig(auth=auth_config()))
    agent = app.connect(
        AcpAgentTentacle(
            "custom",
            app,
            auth=app.auth,
            habitats=app.habitats["native"],
            config=AcpAgentConfig(provider=provider),
        )
    )
    user = await a_user("alice")
    sender = await app.users.native_profile(agent.id, user.username)
    assert sender is not None
    sender = await app.users.ensure_profile(agent.id, sender)
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id=agent.id,
            chat_type="thread",
            chat_id=str(user.id),
            channel_thread_id=uuid7().hex,
        )
    )
    async with agent:
        assert set(agent.models) == (
            {"default"} if catalog == "none" else {"fast", "careful"}
        )
        assert agent.default_model == (None if catalog == "none" else "fast")
        assert not agent.hook_router.routes
        async with async_session() as session:
            assert not await session.list(Conversation)
            assert not await session.list(AgentRun)
        for model in ["default", None] if catalog == "none" else ["careful", "fast"]:
            async with invocation_for(
                agent,
                conversation_address=thread.key.address(sender.channel_user_id),
                thread_id=thread.id,
                owner_id=sender.user_id,
            ) as invocation:
                result = await agent.run(
                    "hello",
                    conversation_address=thread.key.address(sender.channel_user_id),
                    invocation=invocation,
                    model=model,
                    interactive=False,
                )
            assert result.output == "custom harness answer"
        with pytest.raises(ValueError, match="does not serve model"):
            agent.resolve_model("unknown")
    async with async_session() as session:
        [conversation] = await session.list(Conversation)
        runs = await session.list(AgentRun)
        assert len(runs) == 2
        assert {run.conversation_id for run in runs} == {conversation.id}
        assert [run.model_name for run in runs] == (
            [None, None] if catalog == "none" else ["careful", "fast"]
        )
        assert conversation.agent_tentacle_id == agent.id
        for run in runs:
            assert run.context_used == 32000
            assert run.context_window == 128000
            await run.messages
            response = run.messages[-1]
            assert isinstance(response, ModelResponse)
            assert response.usage.input_tokens == 9999
            assert response.usage.output_tokens == 1
            assert response.metadata is not None
            assert response.metadata["usage"] == {
                "inputTokens": 9999,
                "outputTokens": 1,
                "totalTokens": 10000,
            }
        [key] = await session.list(RuntimeApiKey)
        assert key.revoked_at is None
        assert key.scopes == ["mcp"]
    messages = [
        json.loads(line)["message"]
        for line in (tmp_path / "custom-requests.jsonl").read_text().splitlines()
    ]
    assert messages[1]["method"] == f"session/{reopen}"
    assert result.output is not None
    assert "replayed history" not in result.output
    assert not agent.routes


@pytest.mark.parametrize("catalog", ["grouped", "flat"])
async def test_harness_efforts_follow_model_and_reach_new_and_loaded_sessions(
    custom_provider: AcpProvider,
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    catalog: str,
) -> None:
    provider = AcpProvider.model_validate(
        {
            **custom_provider.model_dump(),
            "env": {**custom_provider.env, "ACP_TEST_EFFORTS": catalog},
        }
    )
    app = Octomate(config=OctomateConfig(auth=auth_config()))
    agent = app.connect(
        AcpAgentTentacle(
            "custom",
            app,
            auth=app.auth,
            habitats=app.habitats["native"],
            config=AcpAgentConfig(provider=provider),
        )
    )
    user = await a_user("alice")
    sender = await app.users.native_profile(agent.id, user.username)
    assert sender is not None
    sender = await app.users.ensure_profile(agent.id, sender)
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id=agent.id,
            chat_type="thread",
            chat_id=str(user.id),
            channel_thread_id=uuid7().hex,
        )
    )
    conversation = await agent.resolve_conversation(
        thread.id, conversation_address=thread.key.address(sender.channel_user_id)
    )
    async with agent:
        assert {route.model: route.meta.efforts for route in agent.info.routes} == {
            "fast": ("low", "medium", "high"),
            "careful": ("high", "max"),
        }
        assert agent.default_model == "fast"
        for model, explicit, stored, expected in [
            ("careful", "max", "high", "max"),
            ("fast", None, "low", "low"),
            (None, "medium", "low", None),
            ("fast", None, None, None),
        ]:
            await app.conversations.set_effort(conversation, stored)
            async with invocation_for(
                agent,
                conversation_address=thread.key.address(sender.channel_user_id),
                thread_id=thread.id,
                owner_id=sender.user_id,
            ) as invocation:
                result = await agent.run(
                    "hello",
                    conversation_address=thread.key.address(sender.channel_user_id),
                    invocation=invocation,
                    model=model,
                    effort=explicit,
                    interactive=False,
                )
            assert result.output == "custom harness answer"
            requests = [
                json.loads(line)["message"]
                for line in (tmp_path / "custom-requests.jsonl")
                .read_text()
                .splitlines()
            ]
            settings = [
                item["params"]
                for item in requests
                if item.get("method") == "session/set_config_option"
            ]
            assert [
                item["value"] for item in settings if item["configId"] == "deliberation"
            ] == ([] if expected is None else [expected])
            if model == "careful":
                assert [item["configId"] for item in settings] == [
                    "engine",
                    "deliberation",
                ]
            assert requests[1]["method"] == (
                "session/new" if model == "careful" else "session/load"
            )
        with pytest.raises(ValueError, match="does not take effort"):
            async with invocation_for(
                agent,
                conversation_address=thread.key.address(sender.channel_user_id),
                thread_id=thread.id,
                owner_id=sender.user_id,
            ) as invocation:
                await agent.run(
                    "hello",
                    conversation_address=thread.key.address(sender.channel_user_id),
                    invocation=invocation,
                    model="fast",
                    effort="max",
                    interactive=False,
                )


async def test_public_endpoint_drives_custom_harness(
    custom_provider: AcpProvider,
    in_memory_engine: AsyncEngine,
) -> None:
    app = Octomate(config=OctomateConfig(auth=auth_config()))
    agent = app.connect(
        AcpAgentTentacle(
            "custom",
            app,
            auth=app.auth,
            habitats=app.habitats["native"],
            config=AcpAgentConfig(provider=custom_provider),
        )
    )
    app.connect(AcpChannelTentacle("entry", app))
    user = await a_user("alice")
    assert app.auth is not None
    key = await app.auth.create_api_key(user.id, name="test", scopes=["acp"])
    assert key.bearer is not None
    client = TestClient(
        app, headers={"Authorization": f"Bearer {key.bearer.get_secret_value()}"}
    )
    with client:
        assert client.portal is not None
        with (
            client.portal.wrap_async_context_manager(agent),
            client.websocket_connect("/api/acp") as socket,
        ):
            initialize(socket)
            session_id = new_session(socket)
            frames = rpc(
                socket,
                "session/set_config_option",
                {
                    "sessionId": session_id,
                    "configId": "model",
                    "value": "custom:careful",
                },
            )
            assert "result" in frames[-1]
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
            while (frame := socket.receive_json()).get(
                "method"
            ) != "session/request_permission":
                assert frame.get("id") != "prompt", frame
            socket.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": frame["id"],
                    "result": {"outcome": {"outcome": "selected", "optionId": "allow"}},
                }
            )
            while (frame := socket.receive_json()).get("id") != "prompt":
                pass
            assert frame["result"] == {"stopReason": "end_turn"}
    async with async_session() as session:
        [conversation] = await session.list(Conversation)
        [run] = await session.list(AgentRun)
        assert str(conversation.thread_id) == session_id
        assert conversation.agent_tentacle_id == "custom"
        assert run.model_name == "careful"
        assert len(await session.list(ThreadMessage)) == 2
    assert not app.awake_since
    assert not agent.pendings


@pytest.mark.parametrize("gateway", [True, False])
async def test_harness_without_http_mcp(
    custom_provider: AcpProvider,
    in_memory_engine: AsyncEngine,
    gateway: bool,
) -> None:
    provider = AcpProvider.model_validate(
        {
            **custom_provider.model_dump(),
            "env": {**custom_provider.env, "ACP_TEST_HTTP": "0"},
        }
    )
    app = Octomate(config=OctomateConfig(auth=auth_config()))
    agent = app.connect(
        AcpAgentTentacle(
            "custom",
            app,
            auth=app.auth,
            habitats=app.habitats["native"],
            config=AcpAgentConfig(provider=provider, gateway=gateway),
        )
    )
    user = await a_user("alice")
    sender = await app.users.native_profile(agent.id, user.username)
    assert sender is not None
    sender = await app.users.ensure_profile(agent.id, sender)
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id=agent.id,
            chat_type="thread",
            chat_id=str(user.id),
            channel_thread_id=uuid7().hex,
        )
    )
    async with agent:
        if gateway:
            with pytest.raises(ValueError, match="must support HTTP MCP"):
                async with invocation_for(
                    agent,
                    conversation_address=thread.key.address(sender.channel_user_id),
                    thread_id=thread.id,
                    owner_id=sender.user_id,
                ) as invocation:
                    await agent.run(
                        "hello",
                        invocation=invocation,
                        conversation_address=thread.key.address(sender.channel_user_id),
                    )
            return
        async with invocation_for(
            agent,
            conversation_address=thread.key.address(sender.channel_user_id),
            thread_id=thread.id,
            owner_id=sender.user_id,
        ) as invocation:
            result = await agent.run(
                "hello",
                invocation=invocation,
                conversation_address=thread.key.address(sender.channel_user_id),
                interactive=False,
            )
        assert result.output == "custom harness answer"
    async with async_session() as session:
        assert not await session.list(RuntimeApiKey)


@pytest.fixture(params=["claude-agent-acp", "codex-acp"])
async def agent(
    request: pytest.FixtureRequest,
    adapter_environment: dict[str, str],
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> AsyncGenerator[tuple[AcpAgentTentacle, UserProfile, Thread]]:
    provider = AcpProvider(command=request.param)
    executable = tmp_path / provider.command
    source = executable.read_text()
    executable.write_text(
        source.replace(
            'os.environ["ACP_TEST_LOG"]', repr(adapter_environment["ACP_TEST_LOG"])
        )
    )
    root = tmp_path / "project"
    root.mkdir()
    (root / "README.md").write_text("ACP test workspace\n")
    app = Octomate(config=OctomateConfig(auth=auth_config()))
    user = await a_user("alice")
    app.workspaces.projects = await a_registry(
        a_project(root, name="project", owner_id=user.id)
    )
    tentacle = app.connect(
        AcpAgentTentacle(
            auth=app.auth,
            habitats=app.habitats["native"],
            id="acp",
            octomate=app,
            config=AcpAgentConfig(provider=provider),
        )
    )
    sender = await app.users.native_profile(tentacle.id, user.username)
    assert sender is not None
    sender = await app.users.ensure_profile(tentacle.id, sender)
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id=tentacle.id,
            chat_type="thread",
            chat_id=str(user.id),
            channel_thread_id=uuid7().hex,
        ),
        project=await app.projects.get(user.id, name="project"),
    )
    async with listening(app):
        yield tentacle, sender, thread


@pytest.mark.parametrize("allowed", [True, False])
async def test_reflex_owns_dispatch_and_history(
    agent: tuple[AcpAgentTentacle, UserProfile, Thread],
    adapter_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    allowed: bool,
) -> None:
    tentacle, sender, thread = agent
    app = tentacle.octomate
    kick = Mock(wraps=app.nerves.signals.dispatch)
    monkeypatch.setattr(app.nerves.signals, "dispatch", kick)
    message = MessageEvent(
        tentacle_id=tentacle.id,
        chat_type="thread",
        chat_id=thread.chat_id,
        channel_thread_id=thread.channel_thread_id,
        user_id=sender.channel_user_id,
        sender=sender,
        message_id=uuid7().hex,
        segments=[TextSegment(data={"text": "hello from the reflex"})],
    )
    inbound = await app.threads.record_inbound(message)
    async with app.nerves.events.subscribe(ThreadTopic(thread.key)) as stream:
        await publish_signal(
            app,
            UserMessageSignal(
                [message], agent_id=tentacle.id, trigger_thread_message_id=inbound.id
            ),
        )
        seen = []
        async for impulse in stream:
            seen.append(impulse.event)
            if isinstance(impulse.event, ActionBatchEvent):
                batch = impulse.event
                response = DeferredActionBatchResponse(
                    batch_id=UUID(batch.batch_id),
                    responder_id=sender.channel_user_id,
                    approvals={batch.approvals[0].id: allowed},
                )
                assert await publish_signal(app, response) is None
            if isinstance(impulse.event, ReflexAsleepEvent):
                break
    results = [event for event in seen if isinstance(event, RunResultEvent)]
    assert results[-1].output == "x" * 100_000
    assert kick.call_count == 2  # The prompt and its live approval; no broker kick.
    assert sum(isinstance(event, RunStartedEvent) for event in seen) == 1
    assert sum(isinstance(event, RunEndedEvent) for event in seen) == 1
    assert not app.awake_since
    assert not tentacle.pendings
    assert not tentacle.driven_sessions
    async with async_session() as session:
        [stored_thread] = await session.list(Thread)
        [conversation] = await session.list(Conversation)
        [run] = await session.list(AgentRun)
        assert stored_thread.id == thread.id
        assert conversation.thread_id == thread.id
        assert conversation.agent_tentacle_id == tentacle.id
        assert conversation.external_id == "native-1"
        assert run.conversation_id == conversation.id
        assert len(run.messages) == 2
        assert len(await session.list(ThreadMessage)) == 2
        bindings = await session.list(MessageBinding)
        assert {binding.kind for binding in bindings} == {
            "request_source",
            "assistant_reply",
        }
        assert all(binding.run_id == run.id for binding in bindings)
        [key] = await session.list(RuntimeApiKey)
        assert key.revoked_at is None
    log = await AsyncPath(adapter_environment["ACP_TEST_LOG"]).read_text()
    messages = [json.loads(line)["message"] for line in log.splitlines()]
    initialize = messages[0]["params"]
    assert not initialize.get("clientCapabilities", {}).get("terminal", False)
    new = next(
        item["params"] for item in messages if item.get("method") == "session/new"
    )
    assert sender.user_id is not None
    volume = await app.volumes.find(sender.user_id, thread.id, thread.project_id)
    assert volume is not None
    assert new["cwd"] == str(volume.path)
    [mcp] = new["mcpServers"]
    headers = {item["name"]: item["value"] for item in mcp["headers"]}
    assert headers[CONVERSATION_HEADER] == str(conversation.id)
    token = headers["Authorization"].removeprefix("Bearer ")
    assert await app.bearers.owner(token, scope="mcp") is not None
    prompt = next(
        item["params"] for item in messages if item.get("method") == "session/prompt"
    )
    assert "hello from the reflex" in prompt["prompt"][0]["text"]
    reply = next(item for item in messages if item.get("id") == "permission")
    assert reply["result"]["outcome"] == (
        {"outcome": "selected", "optionId": "yes"}
        if allowed
        else {"outcome": "cancelled"}
    )


async def test_direct_runs_reopen_the_conversation_without_dispatch(
    agent: tuple[AcpAgentTentacle, UserProfile, Thread],
    adapter_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tentacle, sender, thread = agent
    app = tentacle.octomate
    kick = Mock()
    monkeypatch.setattr(app.nerves.signals, "dispatch", kick)
    for prompt in ("first", "second"):
        async with invocation_for(
            tentacle,
            conversation_address=thread.key.address(sender.channel_user_id),
            thread_id=thread.id,
            owner_id=sender.user_id,
        ) as invocation:
            result = await tentacle.run(
                prompt,
                invocation=invocation,
                conversation_address=thread.key.address(sender.channel_user_id),
                interactive=False,
            )
        assert result.output == "x" * 100_000
    kick.assert_not_called()
    async with async_session() as session:
        assert len(await session.list(Thread)) == 1
        [conversation] = await session.list(Conversation)
        assert conversation.external_id == "native-1"
        assert len(await session.list(AgentRun)) == 2
        assert not await session.list(ThreadMessage)
        [key] = await session.list(RuntimeApiKey)
        assert key.revoked_at is None
        assert key.scopes == ["mcp"]
    log = await AsyncPath(adapter_environment["ACP_TEST_LOG"]).read_text()
    messages = [json.loads(line)["message"] for line in log.splitlines()]
    assert [item.get("method") for item in messages[:3]] == [
        "initialize",
        "session/load",
        "session/prompt",
    ]
    assert messages[1]["params"]["sessionId"] == "native-1"


@pytest.mark.parametrize("target", ["thread", "invocation"])
async def test_cancel_settles_provider_and_keeps_partial_history(
    agent: tuple[AcpAgentTentacle, UserProfile, Thread],
    adapter_environment: dict[str, str],
    target: str,
) -> None:
    tentacle, sender, thread = agent
    app = tentacle.octomate
    message = MessageEvent(
        tentacle_id=tentacle.id,
        chat_type="thread",
        chat_id=thread.chat_id,
        channel_thread_id=thread.channel_thread_id,
        user_id=sender.channel_user_id,
        sender=sender,
        message_id=uuid7().hex,
        segments=[TextSegment(data={"text": "wait for approval"})],
    )
    inbound = await app.threads.record_inbound(message)
    async with app.nerves.events.subscribe(ThreadTopic(thread.key)) as stream:
        await publish_signal(
            app,
            UserMessageSignal(
                [message], agent_id=tentacle.id, trigger_thread_message_id=inbound.id
            ),
        )
        async for impulse in stream:
            if isinstance(impulse.event, ActionBatchEvent):
                break
        await publish_signal(
            app,
            AsleepSignal(thread=thread.key)
            if target == "thread"
            else AsleepSignal(invocation_id=next(iter(tentacle.invocations))),
        )
        await settled(stream)
    assert not app.awake_since
    assert not tentacle.pendings
    assert not tentacle.driven_sessions
    async with async_session() as session:
        [run] = await session.list(AgentRun)
        assert run.messages[0].metadata is not None
        assert run.messages[0].metadata["stop_reason"] == "cancelled"
        [batch] = await session.list(DeferredActionBatch)
        assert batch.status == "expired"
        assert len(run.messages) == 2
        assert len(await session.list(ThreadMessage)) == 2
        [key] = await session.list(RuntimeApiKey)
        assert key.revoked_at is None
        assert key.scopes == ["mcp"]
    log = await AsyncPath(adapter_environment["ACP_TEST_LOG"]).read_text()
    assert any(
        json.loads(line)["message"].get("method") == "session/cancel"
        for line in log.splitlines()
    )

    continued = message.model_copy(
        update={
            "message_id": uuid7().hex,
            "segments": [TextSegment(data={"text": "Continue"})],
        }
    )
    inbound = await app.threads.record_inbound(continued)
    async with app.nerves.events.subscribe(ThreadTopic(thread.key)) as stream:
        await publish_signal(
            app,
            UserMessageSignal(
                [continued], agent_id=tentacle.id, trigger_thread_message_id=inbound.id
            ),
        )
        async for impulse in stream:
            event = impulse.event
            if isinstance(event, ActionBatchEvent):
                await publish_signal(
                    app,
                    DeferredActionBatchResponse(
                        batch_id=UUID(event.batch_id),
                        responder_id=sender.channel_user_id,
                        approvals={event.approvals[0].id: True},
                    ),
                )
            if isinstance(event, ReflexAsleepEvent):
                assert event.outcome == "completed"
                break
    async with async_session() as session:
        [conversation] = await session.list(Conversation)
        assert conversation.external_id == "native-1"
        assert len(await session.list(AgentRun)) == 2
    log = await AsyncPath(adapter_environment["ACP_TEST_LOG"]).read_text()
    assert any(
        json.loads(line)["message"].get("method") == "session/load"
        for line in log.splitlines()
    )


async def test_conversation_cannot_cross_threads(
    agent: tuple[AcpAgentTentacle, UserProfile, Thread],
    adapter_environment: dict[str, str],
) -> None:
    tentacle, sender, thread = agent
    other = await tentacle.threads.ensure(
        ThreadKey(
            channel_tentacle_id=tentacle.id,
            chat_type="thread",
            chat_id="other",
            channel_thread_id=uuid7().hex,
        )
    )
    conversation = await tentacle.conversations.ensure(
        other.id, agent_tentacle_id=tentacle.id
    )
    with pytest.raises(ValueError, match="does not belong"):
        async with invocation_for(
            tentacle,
            conversation_address=thread.key.address(sender.channel_user_id),
            thread_id=thread.id,
            conversation_id=conversation.id,
            owner_id=sender.user_id,
        ) as invocation:
            await tentacle.run(
                "wrong thread",
                invocation=invocation,
                conversation_address=thread.key.address(sender.channel_user_id),
            )
    assert not await AsyncPath(adapter_environment["ACP_TEST_LOG"]).exists()


async def test_provider_failure_preserves_partial_run_and_reusable_key(
    agent: tuple[AcpAgentTentacle, UserProfile, Thread],
    tmp_path: Path,
) -> None:
    tentacle, sender, thread = agent
    executable = AsyncPath(tmp_path / tentacle.config.provider.command)
    source = await executable.read_text()
    await executable.write_text(
        source.replace(
            'send({"id": pending, "result": result})',
            'send({"id": pending, "error": {"code": -32603, "message": "provider failed"}})',
        )
    )
    with pytest.raises(acp.RequestError, match="provider failed"):
        async with invocation_for(
            tentacle,
            conversation_address=thread.key.address(sender.channel_user_id),
            thread_id=thread.id,
            owner_id=sender.user_id,
        ) as invocation:
            await tentacle.run(
                "fail after a partial answer",
                invocation=invocation,
                conversation_address=thread.key.address(sender.channel_user_id),
                interactive=False,
            )
    assert not tentacle.driven_sessions
    assert not tentacle.pendings
    async with async_session() as session:
        [run] = await session.list(AgentRun)
        assert run.messages[0].metadata is not None
        error = run.messages[0].metadata["error"]
        assert isinstance(error, str)
        assert "provider failed" in error
        assert len(run.messages) == 2
        [partial] = await session.list(ThreadMessage)
        assert partial.direction == "outbound"
        [binding] = await session.list(MessageBinding)
        assert binding.kind == "assistant_reply"
        assert binding.run_id == run.id
        [key] = await session.list(RuntimeApiKey)
        assert key.revoked_at is None
        assert key.scopes == ["mcp"]


async def test_parallel_turns_reload_the_persisted_session(
    agent: tuple[AcpAgentTentacle, UserProfile, Thread],
    adapter_environment: dict[str, str],
) -> None:
    tentacle, sender, thread = agent
    address = thread.key.address(sender.channel_user_id)
    async with invocation_for(
        tentacle,
        conversation_address=address,
        thread_id=thread.id,
        owner_id=sender.user_id,
    ) as invocation:
        results = await asyncio.gather(
            *(
                tentacle.run(
                    prompt,
                    invocation=invocation,
                    conversation_address=address,
                    interactive=False,
                )
                for prompt in ("first", "second")
            )
        )
        assert all(result.output for result in results)
        assert not tentacle.run_tasks
    async with async_session() as session:
        runs = await session.list(AgentRun)
        assert len(runs) == 2
        assert len({run.conversation_id for run in runs}) == 1
        [conversation] = await session.list(Conversation)
        assert conversation.external_id == "native-1"
    messages = [
        json.loads(line)["message"]
        for line in (
            await AsyncPath(adapter_environment["ACP_TEST_LOG"]).read_text()
        ).splitlines()
    ]
    assert any(message.get("method") == "session/load" for message in messages)
    assert not any(message.get("method") == "session/new" for message in messages)


async def test_observer_close_drains_and_records_the_run(
    agent: tuple[AcpAgentTentacle, UserProfile, Thread],
    adapter_environment: dict[str, str],
) -> None:
    tentacle, sender, thread = agent
    address = thread.key.address(sender.channel_user_id)
    async with invocation_for(
        tentacle,
        conversation_address=address,
        thread_id=thread.id,
        owner_id=sender.user_id,
    ) as invocation:
        async with tentacle.run_stream_events(
            "complete after observation stops",
            invocation=invocation,
            conversation_address=address,
            interactive=False,
        ) as events:
            await anext(events)
        assert not tentacle.run_tasks
        assert not tentacle.driven_sessions
    async with async_session() as session:
        [run] = await session.list(AgentRun)
        assert run.messages[0].metadata is not None
        assert run.messages[0].metadata["stop_reason"] == "end_turn"
    messages = [
        json.loads(line)["message"]
        for line in (
            await AsyncPath(adapter_environment["ACP_TEST_LOG"]).read_text()
        ).splitlines()
    ]
    assert not any(message.get("method") == "session/cancel" for message in messages)


async def test_text_instructions_and_deferred_results_reach_provider(
    agent: tuple[AcpAgentTentacle, UserProfile, Thread],
    adapter_environment: dict[str, str],
) -> None:
    tentacle, sender, thread = agent
    address = thread.key.address(sender.channel_user_id)
    async with invocation_for(
        tentacle,
        conversation_address=address,
        thread_id=thread.id,
        owner_id=sender.user_id,
    ) as invocation:
        await tentacle.run(
            "continue",
            invocation=invocation,
            conversation_address=address,
            instructions="check the workspace",
            deferred_tool_results=DeferredToolResults(approvals={"edit": True}),
            interactive=False,
        )
    messages = [
        json.loads(line)["message"]
        for line in (
            await AsyncPath(adapter_environment["ACP_TEST_LOG"]).read_text()
        ).splitlines()
    ]
    [prompt] = [
        message["params"]["prompt"]
        for message in messages
        if message.get("method") == "session/prompt"
    ]
    assert prompt == [
        {
            "type": "text",
            "text": "<instructions>\ncheck the workspace\n</instructions>\ncontinue\nApproved.",
        }
    ]


async def test_sender_cannot_borrow_another_users_invocation(
    agent: tuple[AcpAgentTentacle, UserProfile, Thread],
    adapter_environment: dict[str, str],
) -> None:
    tentacle, sender, thread = agent
    other = await a_user("bob")
    profile = await tentacle.octomate.users.native_profile(tentacle.id, other.username)
    assert profile is not None
    profile = await tentacle.octomate.users.ensure_profile(tentacle.id, profile)
    async with invocation_for(
        tentacle,
        conversation_address=thread.key.address(sender.channel_user_id),
        thread_id=thread.id,
        owner_id=sender.user_id,
    ) as invocation:
        with pytest.raises(ValueError, match="owners do not match"):
            await tentacle.run(
                "steal",
                invocation=invocation,
                conversation_address=thread.key.address(profile.channel_user_id),
                interactive=False,
            )
    assert not await AsyncPath(adapter_environment["ACP_TEST_LOG"]).exists()


async def test_shutdown_keeps_active_provider_until_its_run_is_recorded(
    agent: tuple[AcpAgentTentacle, UserProfile, Thread],
    tmp_path: Path,
) -> None:
    tentacle, sender, thread = agent
    executable = AsyncPath(tmp_path / tentacle.config.provider.command)
    gate = tmp_path / "finish-provider"
    source = await executable.read_text()
    source = source.replace("import sys", "import sys\nimport time")
    source = source.replace(
        'send({"id": pending, "result": result})',
        f'while not os.path.exists({str(gate)!r}):\n                        time.sleep(0.01)\n                    send({{"id": pending, "result": result}})',
    )
    await executable.write_text(source)
    address = thread.key.address(sender.channel_user_id)
    observed = asyncio.Event()
    async with invocation_for(
        tentacle,
        conversation_address=address,
        thread_id=thread.id,
        owner_id=sender.user_id,
    ) as invocation:

        async def consume() -> None:
            async with tentacle.run_stream_events(
                "wait until shutdown begins",
                invocation=invocation,
                conversation_address=address,
                interactive=False,
            ) as events:
                async for _ in events:
                    observed.set()

        running = asyncio.create_task(consume())
        await asyncio.wait_for(observed.wait(), timeout=10)
        stopping = asyncio.create_task(tentacle.__aexit__())
        try:
            await asyncio.sleep(0.05)
            assert not running.done()
            assert not stopping.done()
            assert tentacle.run_tasks
        finally:
            await AsyncPath(gate).touch()
            await asyncio.wait_for(asyncio.gather(running, stopping), timeout=10)
    assert not tentacle.run_tasks
    async with async_session() as session:
        [run] = await session.list(AgentRun)
        assert run.messages[0].metadata is not None
        assert run.messages[0].metadata["stop_reason"] == "end_turn"
