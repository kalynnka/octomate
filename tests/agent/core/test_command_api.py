"""Command inspection and explicit execution through the authenticated HTTP API."""

import asyncio
import uuid
from collections.abc import AsyncGenerator
from dataclasses import asdict, replace
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest
from anyio.abc import ObjectReceiveStream
from fastapi import HTTPException
from jsonschema import Draft202012Validator, ValidationError
from pydantic import JsonValue, SecretStr
from pydantic_ai import AgentRunResult, AgentRunResultEvent
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    ToolCallPart,
    UnknownCustomEvent,
    UserPromptPart,
)
from pydantic_ai.result import FinalResult
from pydantic_ai.tools import DeferredToolRequests
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.auth import current_user
from octomate.commands import command_context, discover_commands
from octomate.config.auth import AuthConfig
from octomate.config.channels import FastapiChannelConfig
from octomate.database import async_session
from octomate.dependencies import nerves as nervous_system
from octomate.dependencies import volume_manager
from octomate.events import (
    ActionBatchEvent,
    MessageSentEvent,
    ReflexAsleepEvent,
    ReflexAwakeEvent,
    ReflexPhaseChangedEvent,
    RunActivityChangedEvent,
    RunEndedEvent,
    RunResultEvent,
    RunStartedEvent,
    WireEvent,
)
from octomate.fibers import MemoryFiber
from octomate.managers.auth import AuthManager
from octomate.nerve import AgentTopic, Impulse, Nerves, ThreadTopic
from octomate.reflex.suspender import ReflexSuspender
from octomate.schemas.commands import (
    CommandCatalog,
    CommandDescriptor,
    CommandError,
    CommandIntent,
    CommandOutcomeEvent,
    CommandResult,
)
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.events import MessageEvent
from octomate.schemas.runs import AgentRun
from octomate.schemas.segments import MessageSegment, TextSegment
from octomate.schemas.thread import Thread, ThreadCommand, ThreadKey
from octomate.schemas.user import User, UserProfile
from octomate.schemas.volumes import Volume
from octomate.signals import CommandSignal, Signal
from octomate.tentacles.channel import ChannelOutput
from octomate.tentacles.fastapi import FastapiTentacle
from octomate.tentacles.stream import ReactStreamEvent
from octomate.types.permissions import PermissionMode
from tests.agent.core.test_command_execution import ExecutingAgent
from tests.agent.core.test_command_manager import DiscoveringAgent
from tests.support.agents import override_model
from tests.support.channels import FakeChannelTentacle
from tests.support.managers import a_project, a_registry, a_workspace_manager
from tests.support.nerve import drawing, held, listening
from tests.support.users import a_linked_profile, a_user


def command_outcome(response: httpx2.Response) -> CommandOutcomeEvent:
    """Decode the endpoint's answer through the public outcome contract."""
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    return CommandOutcomeEvent.model_validate_json(response.text)


def published(live: ObjectReceiveStream[Impulse]) -> list[WireEvent]:
    """What the thread's live subscribers have been sent so far."""
    return [
        impulse.event.model_copy(update={"request_id": None})
        if isinstance(
            impulse.event, CommandOutcomeEvent | ReflexAwakeEvent | ReflexAsleepEvent
        )
        else impulse.event
        for impulse in held(live)
    ]


async def discover(
    *,
    app: Octomate,
    user: User,
    agent_id: str,
    address: ChannelAddress,
    conversation_id: uuid.UUID | None = None,
    model: str | None = None,
    permission_mode: str | None = None,
    refresh: bool = False,
    prefix: str = "",
) -> CommandCatalog:
    """Resolve the endpoint's dependency before directly exercising its async body."""
    context = await command_context(
        agents=app.agents,
        channels=app.channels,
        conversations=app.conversations,
        invocations=app.invocations,
        threads=app.threads,
        users=app.users,
        volumes=app.volumes,
        user=user,
        agent_id=agent_id,
        address=address,
        conversation_id=conversation_id,
        model=model,
        permission_mode=permission_mode,
    )
    return await discover_commands(
        context=context,
        agents=app.agents,
        refresh=refresh,
        prefix=prefix,
    )


@pytest.fixture
async def user(in_memory_engine: AsyncEngine) -> User:
    user = User(username="alice")
    async with async_session() as session:
        session.add(user)
        await session.commit()
    return user


@pytest.fixture
def address(request: pytest.FixtureRequest, user: User) -> ChannelAddress:
    if getattr(request, "param", "im") == "trunkline":
        return ChannelAddress(
            "trunkline", "thread", str(user.id), str(user.id), "topic"
        )
    return ChannelAddress("im", "thread", "group", "alice", "topic", shared=True)


@pytest.fixture
def agent() -> ExecutingAgent:
    return ExecutingAgent()


@pytest.fixture
async def app(
    user: User, agent: DiscoveringAgent, address: ChannelAddress
) -> AsyncGenerator[Octomate]:
    app = Octomate()
    app.connect(agent)
    app.connect(FakeChannelTentacle(octomate=app))
    if address.channel_tentacle_id == "trunkline":
        trunkline = app.connect(
            FastapiTentacle(
                "trunkline",
                app,
                config=FastapiChannelConfig(agents=[agent.id]),
                managers=app.managers,
            )
        )
        trunkline.self_profile = await trunkline.ink.inspect()
    app.dependency_overrides[current_user] = lambda: user
    async with listening(app):
        yield app


@pytest.fixture
async def conversation(
    app: Octomate, user: User, agent: DiscoveringAgent, address: ChannelAddress
) -> Conversation:
    thread = await app.threads.ensure(address, owner_id=user.id)
    await app.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id=address.channel_tentacle_id,
                chat_id=address.chat_id,
                chat_type=address.chat_type,
                channel_thread_id=address.channel_thread_id,
                user_id=address.user_id,
                sender=await a_linked_profile(
                    app.users, address.channel_tentacle_id, address.user_id, user.id
                ),
            )
        ]
    )
    conversation = await app.conversations.ensure(thread.id, agent_tentacle_id=agent.id)
    await app.threads.record_handoff(
        thread, to_agent_tentacle_id=agent.id, to_model="test"
    )
    return conversation


async def test_composer_discovery_and_completion_create_no_rows_or_workspace(
    app: Octomate, user: User, agent: DiscoveringAgent, address: ChannelAddress
) -> None:
    agent.descriptors.add(CommandDescriptor(id="help", name="help", description="Help"))
    catalog = await discover(
        app=app,
        user=user,
        agent_id=agent.id,
        address=address,
        prefix="REV",
    )
    assert {item.name for item in catalog.descriptors} == {"review"}
    assert catalog.context.cwd is None
    assert catalog.context.conversation is None
    full = await discover(
        app=app,
        user=user,
        agent_id=agent.id,
        address=address,
    )
    assert len(full.descriptors) == 2
    assert len(agent.calls) == 1
    assert not agent.turns
    assert not app.volumes.host_storage.volumes_dir.exists()
    async with async_session() as session:
        assert await session.list(Thread, limit=None) == []
        assert await session.list(Conversation, limit=None) == []


@pytest.mark.parametrize("endpoint", ["catalog", "execute"])
async def test_participant_cannot_control_another_owners_conversation(
    app: Octomate,
    agent: ExecutingAgent,
    address: ChannelAddress,
    conversation: Conversation,
    endpoint: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bob = await a_user("bob", profiles={address.channel_tentacle_id: "bob"})
    await app.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id=address.channel_tentacle_id,
                chat_type=address.chat_type,
                chat_id=address.chat_id,
                channel_thread_id=address.channel_thread_id,
                user_id="bob",
                sender=UserProfile(channel_user_id="bob", user_id=bob.id),
            )
        ]
    )
    assert await app.threads.get(conversation.thread_id, user_id=bob.id) is not None
    app.dependency_overrides[current_user] = lambda: bob
    find_volume = AsyncMock()
    monkeypatch.setattr(app.volumes, "get", find_volume)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/api/commands/{endpoint}",
            headers={"X-Octomate-Request": "1"},
            json={
                "agent_id": agent.id,
                "address": asdict(replace(address, user_id="bob")),
                "conversation_id": str(conversation.id),
                "command_id": "review",
                "delivery_id": "foreign-command",
            },
        )
    assert response.status_code == 403
    assert "Only the thread owner" in response.json()["detail"]
    find_volume.assert_not_awaited()
    assert not agent.calls
    assert not agent.intents
    assert not app.gateway.sessions


@pytest.mark.parametrize("address", ["im", "trunkline"], indirect=True)
@pytest.mark.parametrize("behavior", ["direct", "raise", "stream_complete"])
async def test_http_direct_command_before_conversation_creates_no_runtime_records(
    app: Octomate,
    agent: ExecutingAgent,
    address: ChannelAddress,
    user: User,
    behavior: Literal["direct", "raise", "stream_complete"],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent.descriptors = {
        CommandDescriptor(
            id="status",
            name="status",
            description="Status",
            requires_conversation=False,
        )
    }
    agent.behavior = behavior
    user_capabilities = AsyncMock(return_value=[])
    monkeypatch.setattr(agent, "user_capabilities", user_capabilities)
    address = replace(address, channel_thread_id=None)
    if address.channel_tentacle_id == "im":
        await a_linked_profile(app.users, "im", address.user_id, user.id)
    async with async_session() as session:
        profiles_before = await session.count(UserProfile)
    async with app.nerves.events.subscribe(
        ThreadTopic(ThreadKey.model_validate(address))
    ) as live:
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/commands/execute",
                headers={"X-Octomate-Request": "1"},
                json={
                    "agent_id": agent.id,
                    "address": asdict(address),
                    "command_id": "status",
                    "delivery_id": "command-1",
                    "arguments": "  --raw=value  ",
                },
            )
        carried = published(live)
    outcome = command_outcome(response)
    if behavior == "direct":
        assert outcome.outcome == CommandResult(
            segments=[TextSegment(data={"text": "Done"})]
        )
    else:
        assert isinstance(outcome.outcome, CommandError)
        assert outcome.outcome.status == "failed"
    if behavior == "stream_complete":
        assert isinstance(outcome.outcome, CommandError)
        assert "without a conversation" in outcome.outcome.message
    assert not any(isinstance(event, RunStartedEvent) for event in carried)
    assert agent.intents == [
        CommandIntent(command_id="status", arguments="  --raw=value  ")
    ]
    user_capabilities.assert_awaited_once()
    profile = user_capabilities.call_args.args[0]
    assert isinstance(profile, UserProfile)
    assert profile.user_id == user.id
    assert profile.channel_tentacle_id == address.channel_tentacle_id
    assert profile.channel_user_id == address.user_id
    assert not agent.receipts
    assert not agent.turns
    assert not app.gateway.sessions
    assert not app.commands.catalogs
    assert not app.volumes.host_storage.volumes_dir.exists()
    if behavior != "raise":
        assert agent.stream_closed
    async with async_session() as session:
        assert await session.count(Thread) == 0
        assert await session.count(Conversation) == 0
        assert await session.count(AgentRun) == 0
        assert await session.count(ThreadCommand) == 0
        assert await session.count(UserProfile) == profiles_before


@pytest.mark.parametrize(
    ("address", "refusal"),
    [
        ("trunkline", "requires_conversation"),
        ("trunkline", "unknown"),
        ("trunkline", "foreign_user"),
        ("trunkline", "foreign_chat"),
        ("im", "unlinked"),
    ],
    indirect=["address"],
)
async def test_http_composer_execution_checks_scope_membership_and_identity(
    app: Octomate,
    agent: ExecutingAgent,
    address: ChannelAddress,
    refusal: str,
) -> None:
    agent.descriptors = {
        CommandDescriptor(
            id="status",
            name="status",
            description="Status",
            requires_conversation=refusal == "requires_conversation",
        )
    }
    address = replace(address, channel_thread_id=None)
    if refusal == "foreign_user":
        address = replace(address, user_id=str(uuid7()))
    elif refusal == "foreign_chat":
        address = replace(address, chat_id=str(uuid7()))
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/commands/execute",
            headers={"X-Octomate-Request": "1"},
            json={
                "agent_id": agent.id,
                "address": asdict(address),
                "command_id": "missing" if refusal == "unknown" else "status",
                "delivery_id": "command-1",
            },
        )
    outcome = command_outcome(response)
    assert isinstance(outcome.outcome, CommandError)
    assert outcome.outcome.status == (
        "unknown" if refusal == "unknown" else "unavailable"
    )
    assert not agent.intents
    assert not app.gateway.sessions
    async with async_session() as session:
        assert await session.count(Thread) == 0
        assert await session.count(Conversation) == 0
        assert await session.count(ThreadCommand) == 0


async def test_http_catalog_preserves_extensions_and_omits_runtime_history(
    app: Octomate,
    agent: DiscoveringAgent,
    address: ChannelAddress,
    conversation: Conversation,
) -> None:
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/commands/catalog",
            headers={"X-Octomate-Request": "1"},
            json={
                "agent_id": agent.id,
                "address": asdict(address),
                "conversation_id": str(conversation.id),
            },
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["descriptors"][0]["path"] == "skill"
        assert data["context"]["conversation"]["id"] == str(conversation.id)
        assert (
            not {"runs", "messages", "all_messages", "external_id", "allowed_tools"}
            & data["context"]["conversation"].keys()
        )
        schema = (await client.get("/openapi.json")).json()
        operation = schema["paths"]["/api/commands/catalog"]["post"]
        body_schema = operation["requestBody"]["content"]["application/json"]["schema"]
        fields = schema["components"]["schemas"][body_schema["$ref"].rsplit("/", 1)[-1]]
        assert set(fields["required"]) == {"agent_id", "address"}
        assert set(fields["properties"]) == {
            "agent_id",
            "address",
            "conversation_id",
            "model",
            "permission_mode",
            "refresh",
            "prefix",
        }
        assert response.headers["cache-control"] == "no-store"


async def test_http_uses_injected_managers(
    app: Octomate,
    user: User,
    address: ChannelAddress,
    conversation: Conversation,
    tmp_path: Path,
) -> None:
    workspaces = a_workspace_manager(root=tmp_path / "injected")
    workspace = await workspaces.resolve(conversation.thread_id, None, user.id)
    app.dependency_overrides[volume_manager] = lambda: workspaces.volumes
    body = {
        "agent_id": "inkling",
        "address": asdict(address),
        "conversation_id": str(conversation.id),
    }
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/commands/catalog", headers={"X-Octomate-Request": "1"}, json=body
        )
        assert response.status_code == 200
        assert response.json()["context"]["cwd"] == str(workspace.path)


@pytest.mark.parametrize(
    ("authenticated", "header", "status"), [(False, True, 401), (True, False, 403)]
)
@pytest.mark.parametrize("endpoint", ["catalog", "execute"])
async def test_http_requires_login_and_browser_header(
    app: Octomate,
    address: ChannelAddress,
    authenticated: bool,
    header: bool,
    status: int,
    endpoint: str,
) -> None:
    if not authenticated:
        app.dependency_overrides.clear()
        app.auth = AuthManager(
            AuthConfig(
                access_token_salt=SecretStr("test-access-salt-only"),
                refresh_token_salt=SecretStr("test-refresh-salt-only"),
                api_key_salt=SecretStr("test-api-key-salt-only"),
            )
        )
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/api/commands/{endpoint}",
            headers={"X-Octomate-Request": "1"} if header else {},
            json={
                "agent_id": "inkling",
                "address": asdict(address),
                "command_id": "skill",
                "delivery_id": "command-1",
            },
        )
    assert response.status_code == status
    assert response.headers["content-type"] == "application/json"


@pytest.mark.parametrize("field", ["cwd", "external_id", "user_id"])
async def test_http_ignores_runtime_context_overrides(
    app: Octomate,
    user: User,
    agent: DiscoveringAgent,
    address: ChannelAddress,
    field: str,
) -> None:
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/commands/catalog",
            headers={"X-Octomate-Request": "1"},
            json={"agent_id": "inkling", "address": asdict(address), field: "injected"},
        )
    assert response.status_code == 200
    assert agent.calls[0].user_id == user.id
    assert agent.calls[0].cwd is None
    assert agent.calls[0].conversation is None


async def test_cache_hit_rechecks_channel_agent_configuration(
    app: Octomate, user: User, agent: DiscoveringAgent, address: ChannelAddress
) -> None:
    result = await discover(
        app=app,
        user=user,
        agent_id=agent.id,
        address=address,
    )
    assert result.context.user_id == user.id
    assert await app.users.profile("im", address.user_id) is None
    app.channels["im"].config.agents = ["other"]
    with pytest.raises(HTTPException, match="agent"):
        await discover(
            app=app,
            user=user,
            agent_id=agent.id,
            address=address,
        )
    assert len(agent.calls) == 1


async def test_inspection_refuses_another_owners_conversation(
    app: Octomate,
    agent: DiscoveringAgent,
    address: ChannelAddress,
    conversation: Conversation,
) -> None:
    other = User(username="bob")
    async with async_session() as session:
        session.add(other)
        await session.commit()
    with pytest.raises(HTTPException, match="Only the thread owner") as error:
        await discover(
            app=app,
            user=other,
            agent_id=agent.id,
            address=replace(address, user_id="bob"),
            conversation_id=conversation.id,
        )
    assert error.value.status_code == 403
    assert not agent.calls
    assert await app.users.profile("im", "bob") is None


@pytest.mark.parametrize(
    "change", ["route", "address", "missing", "subagent", "native", "unbound", "agent"]
)
async def test_inspection_only_requires_available_channel_agent_and_context(
    app: Octomate,
    user: User,
    agent: DiscoveringAgent,
    address: ChannelAddress,
    conversation: Conversation,
    change: str,
) -> None:
    conversation_id = conversation.id
    agent_id = agent.id
    if change == "route":
        await app.threads.record_handoff(address, to_agent_tentacle_id="other")
    elif change == "address":
        address = replace(address, channel_thread_id="elsewhere")
    elif change == "missing":
        conversation_id = uuid7()
    elif change == "subagent":
        child = await app.conversations.ensure(
            conversation.thread_id,
            agent_tentacle_id=agent.id,
            subagent_id="child",
            parent_conversation_id=conversation.id,
        )
        conversation_id = child.id
    elif change == "native":
        address = replace(address, channel_tentacle_id="codex")
    elif change == "unbound":
        app.channels["im"].config.agents = ["other"]
    elif change == "agent":
        agent_id = "missing"
    if change in {"route", "address", "subagent"}:
        result = await discover(
            app=app,
            user=user,
            agent_id=agent_id,
            address=address,
            conversation_id=conversation_id,
        )
        assert result.status == "ready"
        return
    with pytest.raises(HTTPException):
        await discover(
            app=app,
            user=user,
            agent_id=agent_id,
            address=address,
            conversation_id=conversation_id,
        )
    assert not agent.calls


async def test_workspace_and_session_are_resolved_again_before_cache_lookup(
    app: Octomate,
    user: User,
    agent: DiscoveringAgent,
    address: ChannelAddress,
    conversation: Conversation,
    tmp_path: Path,
) -> None:
    chat = await app.workspaces.resolve(conversation.thread_id, None, user.id)
    first = await discover(
        app=app,
        user=user,
        agent_id=agent.id,
        address=address,
        conversation_id=conversation.id,
    )
    assert first.context.cwd == chat.path
    project = a_project(tmp_path / "project", owner_id=user.id)
    app.workspaces.projects = await a_registry(project)
    await app.threads.bind(conversation.thread_id, project)
    workspace = await app.workspaces.resolve(conversation.thread_id, project, user.id)
    async with async_session() as session:
        loaded = await session.get(Conversation, conversation.id)
        assert loaded is not None
        loaded.external_id = "new-runtime-session"
        await session.commit()
    second = await discover(
        app=app,
        user=user,
        agent_id=agent.id,
        address=address,
        conversation_id=conversation.id,
    )
    assert second.context.cwd == workspace.path
    assert second.context.conversation is not None
    assert second.context.conversation.external_id == "new-runtime-session"
    assert len(agent.calls) == 2
    assert not app.volumes.host_storage.volumes_dir.exists()


@pytest.mark.parametrize("existing", [False, True])
async def test_inspection_reads_only_the_requesting_owners_volume(
    app: Octomate,
    user: User,
    agent: DiscoveringAgent,
    address: ChannelAddress,
    conversation: Conversation,
    existing: bool,
) -> None:
    other = await a_user("bob")
    await app.workspaces.resolve(conversation.thread_id, None, other.id)
    workspace = (
        await app.workspaces.resolve(conversation.thread_id, None, user.id)
        if existing
        else None
    )
    async with async_session() as session:
        before = {
            volume.id: volume.last_used_at for volume in await session.list(Volume)
        }
    result = await discover(
        app=app,
        user=user,
        agent_id=agent.id,
        address=address,
        conversation_id=conversation.id,
    )
    assert result.context.cwd == (workspace.path if workspace is not None else None)
    async with async_session() as session:
        assert {
            volume.id: volume.last_used_at for volume in await session.list(Volume)
        } == before
    assert not app.volumes.host_storage.volumes_dir.exists()


async def test_trunkline_composer_needs_no_existing_profile(
    app: Octomate, user: User
) -> None:
    app.connect(
        FastapiTentacle(
            "web",
            app,
            config=FastapiChannelConfig(agents=["inkling"]),
            managers=app.managers,
        )
    )
    address = ChannelAddress("web", "thread", str(user.id), str(user.id), "draft")
    result = await discover(
        app=app,
        user=user,
        agent_id="inkling",
        address=address,
    )
    assert result.status == "ready"
    assert await app.users.profile("web", str(user.id)) is None


async def test_refresh_and_no_match_preserve_catalog_state(
    app: Octomate, user: User, agent: DiscoveringAgent, address: ChannelAddress
) -> None:
    await discover(
        app=app,
        user=user,
        agent_id=agent.id,
        address=address,
    )
    agent.descriptors = {
        CommandDescriptor(
            id="new", name="new", description="New", argument_hint="<text>"
        )
    }
    result = await discover(
        app=app,
        user=user,
        agent_id=agent.id,
        address=address,
        refresh=True,
        prefix="absent",
    )
    assert result.status == "ready"
    assert not result.descriptors
    full = await discover(
        app=app,
        user=user,
        agent_id=agent.id,
        address=address,
    )
    assert full.descriptors == agent.descriptors
    assert len(agent.calls) == 2


async def test_session_changes_are_resolved_on_next_lookup(
    app: Octomate,
    user: User,
    agent: DiscoveringAgent,
    address: ChannelAddress,
    conversation: Conversation,
) -> None:
    agent.release = asyncio.Event()
    task = asyncio.create_task(
        discover(
            app=app,
            user=user,
            agent_id=agent.id,
            address=address,
            conversation_id=conversation.id,
        )
    )
    await agent.entered.wait()
    async with async_session() as session:
        loaded = await session.get(Conversation, conversation.id)
        assert loaded is not None
        loaded.external_id = "replacement-session"
        await session.commit()
    agent.release.set()
    result = await task
    assert result.status == "ready"
    assert result.context.conversation is not None
    assert result.context.conversation.external_id is None
    refreshed = await discover(
        app=app,
        user=user,
        agent_id=agent.id,
        address=address,
        conversation_id=conversation.id,
    )
    assert refreshed.status == "ready"
    assert refreshed.context.conversation is not None
    assert refreshed.context.conversation.external_id == "replacement-session"
    assert len(agent.calls) == 2


@pytest.mark.parametrize(
    "address", [ChannelAddress("im", "group", "group", "alice", shared=True)]
)
async def test_subthread_uses_its_own_model_and_workspace(
    app: Octomate,
    user: User,
    agent: DiscoveringAgent,
    address: ChannelAddress,
    conversation: Conversation,
) -> None:
    parent = await app.threads.get(conversation.thread_id)
    assert parent is not None
    child = await app.threads.open_sub_thread(parent, owner_id=user.id)
    override_model(agent, "child", runtime="child-runtime")
    child_conversation = await app.conversations.ensure(
        child.id, agent_tentacle_id=agent.id, model="child"
    )
    workspace = await app.workspaces.resolve(child.id, None, user.id)
    result = await discover(
        app=app,
        user=user,
        agent_id=agent.id,
        address=address,
        conversation_id=child_conversation.id,
    )
    assert result.status == "ready"
    assert result.context.cwd == workspace.path
    assert result.context.conversation is not None
    assert result.context.conversation.id == child_conversation.id
    assert result.context.model == "child"

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/commands/execute",
            headers={"X-Octomate-Request": "1"},
            json={
                "agent_id": agent.id,
                "address": asdict(address),
                "conversation_id": str(child_conversation.id),
                "command_id": "skill",
                "delivery_id": "subthread-command",
            },
        )
    outcome = command_outcome(response)
    assert isinstance(outcome.outcome, CommandResult)
    receipt = await app.threads.find_message(parent.id, "subthread-command", "inbound")
    assert isinstance(receipt, ThreadCommand)
    assert receipt.conversation_id == child_conversation.id


async def test_command_discovery_uses_personal_defaults_for_omitted_choices(
    app: Octomate, user: User, agent: DiscoveringAgent, address: ChannelAddress
) -> None:
    agent.permission_modes = (PermissionMode(value="plan", name="Plan"),)
    await app.users.update_preferences(
        user.id, {"agents": {agent.id: {"model": "test", "permission_mode": "plan"}}}
    )
    result = await discover(app=app, user=user, agent_id=agent.id, address=address)
    assert result.context.model == "test"
    assert result.context.permission_mode == "plan"


async def test_existing_conversations_use_stored_model_and_permissions(
    app: Octomate,
    user: User,
    agent: DiscoveringAgent,
    address: ChannelAddress,
    conversation: Conversation,
) -> None:
    agent.permission_modes = (PermissionMode(value="plan", name="Plan"),)
    await discover(
        app=app,
        user=user,
        agent_id=agent.id,
        address=address,
        conversation_id=conversation.id,
    )
    await app.conversations.set_permission_mode(conversation, "plan")
    result = await discover(
        app=app,
        user=user,
        agent_id=agent.id,
        address=address,
        conversation_id=conversation.id,
    )
    assert result.context.permission_mode == "plan"
    assert len(agent.calls) == 2
    stored = await discover(
        app=app,
        user=user,
        agent_id=agent.id,
        address=address,
        conversation_id=conversation.id,
        model="invented",
        permission_mode="invented",
    )
    assert stored.context.model == "test"
    assert stored.context.permission_mode == "plan"
    assert len(agent.calls) == 2
    with pytest.raises(HTTPException, match="modes"):
        await discover(
            app=app,
            user=user,
            agent_id=agent.id,
            address=address,
            permission_mode="invented",
        )


@pytest.fixture
def command_body(
    agent: ExecutingAgent, address: ChannelAddress, conversation: Conversation
) -> dict[str, JsonValue]:
    return {
        "agent_id": agent.id,
        "address": asdict(address),
        "conversation_id": str(conversation.id),
        "command_id": "skill",
        "delivery_id": "command-1",
        "arguments": '  "raw argument"\n--flag=✓  ',
    }


@pytest.mark.parametrize("address", ["im", "trunkline"], indirect=True)
async def test_http_execution_preserves_arguments_and_replays_saved_outcome(
    app: Octomate,
    agent: ExecutingAgent,
    command_body: dict[str, JsonValue],
    address: ChannelAddress,
) -> None:
    async with app.nerves.events.subscribe(
        ThreadTopic(ThreadKey.model_validate(address))
    ) as live:
        async with (
            drawing(*app.channels.values()),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            response = await client.post(
                "/api/commands/execute",
                headers={"X-Octomate-Request": "1"},
                json=command_body,
            )
            replay = await client.post(
                "/api/commands/execute",
                headers={"X-Octomate-Request": "1"},
                json=command_body,
            )
        carried = published(live)
    assert response.headers["cache-control"] == "no-store"
    segments: list[MessageSegment] = [TextSegment(data={"text": "Done"})]
    outcome = CommandOutcomeEvent(outcome=CommandResult(segments=segments))
    # The replay presents the saved feedback again.
    assert (
        carried
        == [
            ReflexAwakeEvent(),
            ReflexPhaseChangedEvent(phase="preparing"),
            MessageSentEvent(segments=segments),
            ReflexPhaseChangedEvent(phase="finalizing"),
            outcome,
            ReflexAsleepEvent(outcome="completed"),
        ]
        * 2
    )
    if address.channel_tentacle_id == "im":
        channel = app.channels[address.channel_tentacle_id]
        assert isinstance(channel, FakeChannelTentacle)
        assert [
            message.get("text", "")
            for _, _, messages, *_ in channel.sent
            for message in messages
        ] == ["Done", "Done"]
    assert command_outcome(response) == outcome
    assert command_outcome(replay) == outcome
    assert agent.intents == [
        CommandIntent(command_id="skill", arguments='  "raw argument"\n--flag=✓  ')
    ]
    assert not app.gateway.sessions
    assert not agent.turns


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("command_id", ""),
        ("delivery_id", ""),
        ("attachments", [{"type": "file", "data": {"file": "/private/input"}}]),
    ],
)
async def test_http_execution_rejects_invalid_intent_before_dispatch(
    app: Octomate,
    agent: ExecutingAgent,
    command_body: dict[str, JsonValue],
    field: str,
    value: JsonValue,
) -> None:
    command_body[field] = value
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/commands/execute",
            headers={"X-Octomate-Request": "1"},
            json=command_body,
        )
    assert response.status_code == 422
    assert response.headers["content-type"] == "application/json"
    assert not agent.intents


@pytest.mark.parametrize("refusal", ["unknown", "busy", "composer", "other_user"])
@pytest.mark.parametrize("address", ["im", "trunkline"], indirect=True)
async def test_http_execution_uses_manager_refusals(
    app: Octomate,
    agent: ExecutingAgent,
    conversation: Conversation,
    command_body: dict[str, JsonValue],
    refusal: str,
    address: ChannelAddress,
) -> None:
    if refusal == "unknown":
        command_body["command_id"] = "removed"
    elif refusal == "busy":
        app.gateway.sessions[conversation.id] = None
    elif refusal == "composer":
        command_body.pop("conversation_id")
    else:
        app.dependency_overrides[current_user] = lambda: User(username="other")
    async with app.nerves.events.subscribe(
        ThreadTopic(ThreadKey.model_validate(address))
    ) as live:
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/commands/execute",
                headers={"X-Octomate-Request": "1"},
                json=command_body,
            )
        carried = published(live)
    if refusal == "other_user":
        assert response.status_code == 403
        assert "Only the thread owner" in response.text
        assert not carried
        assert not agent.calls
        assert not agent.intents
        return
    outcome = command_outcome(response)
    assert isinstance(outcome.outcome, CommandError)
    assert outcome.outcome.status == {
        "composer": "unavailable",
    }.get(refusal, refusal)
    assert carried == [
        ReflexAwakeEvent(),
        ReflexPhaseChangedEvent(phase="preparing"),
        MessageSentEvent(
            segments=[TextSegment(data={"text": outcome.outcome.message})]
        ),
        ReflexPhaseChangedEvent(phase="finalizing"),
        outcome,
        ReflexAsleepEvent(outcome="failed"),
    ]
    assert not agent.intents
    async with async_session() as session:
        assert await session.count(ThreadCommand) == 0


@pytest.mark.parametrize("address", ["im", "trunkline"], indirect=True)
async def test_http_stream_uses_native_wire_events_and_replays_only_completion(
    app: Octomate,
    agent: ExecutingAgent,
    conversation: Conversation,
    command_body: dict[str, JsonValue],
    monkeypatch: pytest.MonkeyPatch,
    address: ChannelAddress,
    user: User,
) -> None:
    result = AgentRunResult[ChannelOutput]("Done")

    async def events() -> AsyncGenerator[ReactStreamEvent[ChannelOutput]]:
        await app.conversations.record_agent_run(
            conversation,
            result.run_id,
            [
                ModelRequest(parts=[UserPromptPart(content="/review")]),
                ModelResponse(parts=[TextPart(content="Done")]),
            ],
        )
        yield MessageSentEvent(segments=[TextSegment(data={"text": "Running"})])
        yield FinalResult("Done", None, None)
        yield AgentRunResultEvent(result)
        assert conversation.id in app.gateway.sessions

    agent.behavior = "stream_complete"
    monkeypatch.setattr(agent, "events", events)
    user_capabilities = AsyncMock(return_value=[])
    monkeypatch.setattr(agent, "user_capabilities", user_capabilities)
    async with app.nerves.events.subscribe(
        ThreadTopic(ThreadKey.model_validate(address))
    ) as live:
        async with (
            drawing(*app.channels.values()),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            response = await client.post(
                "/api/commands/execute",
                headers={"X-Octomate-Request": "1"},
                json=command_body,
            )
            replay = await client.post(
                "/api/commands/execute",
                headers={"X-Octomate-Request": "1"},
                json=command_body,
            )
        carried = published(live)
    assert response.headers["cache-control"] == "no-store"
    outcome = CommandOutcomeEvent(outcome=CommandResult())
    assert command_outcome(response) == outcome
    assert command_outcome(replay) == outcome
    # The replay presents no run: the reflex wakes and falls asleep.
    awake, preparing, started, working, sent, answered, ended, *rest = carried
    assert awake == ReflexAwakeEvent()
    assert preparing == ReflexPhaseChangedEvent(phase="preparing")
    assert working == RunActivityChangedEvent(activity="working")
    sender = await app.users.profile(address.channel_tentacle_id, address.user_id)
    assert sender is not None
    assert isinstance(started, RunStartedEvent)
    assert started.address == address
    assert started.sender is not None
    assert started.sender.id == sender.id
    assert isinstance(sent, MessageSentEvent)
    assert isinstance(answered, RunResultEvent)
    assert answered.output == "Done"
    assert isinstance(ended, RunEndedEvent)
    assert ended.outcome == "completed"
    assert rest == [
        ReflexPhaseChangedEvent(phase="finalizing"),
        outcome,
        ReflexAsleepEvent(outcome="completed"),
        ReflexAwakeEvent(),
        ReflexPhaseChangedEvent(phase="preparing"),
        ReflexPhaseChangedEvent(phase="finalizing"),
        outcome,
        ReflexAsleepEvent(outcome="completed"),
    ]
    if address.channel_tentacle_id == "im":
        channel = app.channels[address.channel_tentacle_id]
        assert isinstance(channel, FakeChannelTentacle)
        shown = [
            message.get("text", "")
            for _, _, messages, *_ in channel.sent
            for message in messages
        ]
        assert "Running" in shown
        assert "Done" in shown
    assert len(agent.intents) == 1
    assert not app.gateway.sessions
    user_capabilities.assert_awaited_once()
    assert isinstance(agent.suspender, ReflexSuspender)
    gateway = agent.session
    assert gateway is not None
    assert gateway.user_profile is not None
    assert gateway.user_profile.user_id == user.id
    thread = await app.threads.get(conversation.thread_id)
    assert thread is not None
    replies = [
        message for message in thread.messages if message.direction == "outbound"
    ]
    assert len(replies) == 1
    assert replies[0].message_text == "Done"
    bound = await app.threads.related_model_messages(replies[0].id)
    assert len(bound) == 1
    assert bound[0].run_id == result.run_id


@pytest.mark.parametrize("address", ["im", "trunkline"], indirect=True)
async def test_command_presents_a_persisted_reflex_approval(
    app: Octomate,
    agent: ExecutingAgent,
    conversation: Conversation,
    address: ChannelAddress,
    command_body: dict[str, JsonValue],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = DeferredToolRequests(
        approvals=[ToolCallPart("write_file", {"path": "draft.txt"}, "write")]
    )

    async def events() -> AsyncGenerator[ReactStreamEvent[ChannelOutput]]:
        assert isinstance(agent.suspender, ReflexSuspender)
        approval = await agent.suspender.suspend(requests)
        if approval is not None:
            yield approval
        yield AgentRunResultEvent(AgentRunResult[ChannelOutput](requests))

    agent.behavior = "stream_complete"
    monkeypatch.setattr(agent, "events", events)
    async with app.nerves.events.subscribe(
        ThreadTopic(ThreadKey.model_validate(address))
    ) as live:
        async with (
            drawing(*app.channels.values()),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            response = await client.post(
                "/api/commands/execute",
                headers={"X-Octomate-Request": "1"},
                json=command_body,
            )
        carried = published(live)
    assert command_outcome(response) == CommandOutcomeEvent(outcome=CommandResult())
    _, preparing, started, working, asked, *_ = carried
    assert preparing == ReflexPhaseChangedEvent(phase="preparing")
    assert working == RunActivityChangedEvent(activity="working")
    sender = await app.users.profile(address.channel_tentacle_id, address.user_id)
    assert sender is not None
    assert isinstance(started, RunStartedEvent)
    assert started.address == address
    assert started.sender is not None
    assert started.sender.id == sender.id
    assert isinstance(asked, ActionBatchEvent)
    assert len(asked.approvals) == 1
    assert asked.blocks_run is True
    assert carried[-1] == ReflexAsleepEvent(outcome="deferred")
    batch = await app.deferred_actions.get_batch(uuid.UUID(asked.batch_id))
    if address.channel_tentacle_id == "im":
        [approval] = await batch.approvals
        assert approval.platform_message_id is not None
    assert batch.conversation_id == conversation.id
    assert batch.run_name == "command"
    assert batch.decision is not None
    assert batch.decision.agent_id == agent.id
    assert batch.decision.model == "test"
    assert len(agent.intents) == 1
    assert not agent.turns
    assert not app.gateway.sessions


@pytest.mark.parametrize("address", ["im", "trunkline"], indirect=True)
async def test_http_stream_failure_does_not_report_completion(
    app: Octomate,
    agent: ExecutingAgent,
    conversation: Conversation,
    command_body: dict[str, JsonValue],
) -> None:
    agent.behavior = "stream_raise"
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/commands/execute",
            headers={"X-Octomate-Request": "1"},
            json=command_body,
        )
        assert response.status_code == 500
    assert agent.stream_closed
    assert not app.gateway.sessions
    receipt = await app.threads.find_message(
        conversation.thread_id, "command-1", "inbound"
    )
    assert isinstance(receipt, ThreadCommand)
    assert isinstance(receipt.outcome, CommandError)
    assert receipt.outcome.status == "failed"


@pytest.mark.parametrize("address", ["im", "trunkline"], indirect=True)
async def test_http_execution_openapi_describes_intent_and_response_types(
    app: Octomate,
    agent: ExecutingAgent,
    command_body: dict[str, JsonValue],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def events() -> AsyncGenerator[ReactStreamEvent[ChannelOutput]]:
        yield PartStartEvent(index=0, part=TextPart("Running"))
        yield PartDeltaEvent(index=0, delta=TextPartDelta(" command"))
        yield UnknownCustomEvent(name="command_progress", data={"progress": 1})
        yield AgentRunResultEvent(AgentRunResult("Done"))

    monkeypatch.setattr(agent, "events", events)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    ) as client:
        schema = (await client.get("/openapi.json")).json()
        agent.behavior = "stream_complete"
        streamed = await client.post(
            "/api/commands/execute",
            headers={"X-Octomate-Request": "1"},
            json=command_body,
        )
        replayed = await client.post(
            "/api/commands/execute",
            headers={"X-Octomate-Request": "1"},
            json=command_body,
        )
        refused = await client.post(
            "/api/commands/execute",
            headers={"X-Octomate-Request": "1"},
            json={**command_body, "delivery_id": "command-2", "command_id": "removed"},
        )
    operation = schema["paths"]["/api/commands/execute"]["post"]
    body_schema = operation["requestBody"]["content"]["application/json"]["schema"]
    fields = schema["components"]["schemas"][body_schema["$ref"].rsplit("/", 1)[-1]]
    assert set(fields["required"]) == {
        "agent_id",
        "address",
        "command_id",
        "delivery_id",
    }
    assert fields["properties"]["arguments"]["default"] == ""
    answers = operation["responses"]["200"]["content"]
    assert set(answers) == {"application/json"}
    answer_schema = answers["application/json"]["schema"]
    assert answer_schema == {"$ref": "#/components/schemas/CommandOutcomeEvent"}
    payload_schema = {**answer_schema, "components": schema["components"]}
    Draft202012Validator.check_schema(payload_schema)
    validator = Draft202012Validator(payload_schema)
    for response in (streamed, replayed, refused):
        validator.validate(response.json())
    with pytest.raises(ValidationError):
        validator.validate(
            {"event_kind": "command_outcome", "outcome": {"status": "invented"}}
        )


@pytest.mark.parametrize("address", ["im", "trunkline"], indirect=True)
@pytest.mark.parametrize("endpoint", ["catalog", "execute"])
async def test_foreign_agent_conversation_is_rejected_before_discovery_or_execution(
    app: Octomate,
    agent: ExecutingAgent,
    address: ChannelAddress,
    conversation: Conversation,
    command_body: dict[str, JsonValue],
    endpoint: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = ExecutingAgent(id="other")
    app.connect(other)
    app.channels[address.channel_tentacle_id].config.agents.append(other.id)
    kick = Mock()
    monkeypatch.setattr(app.nerves.signals, "dispatch", kick)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/api/commands/{endpoint}",
            headers={"X-Octomate-Request": "1"},
            json={**command_body, "agent_id": other.id},
        )
    assert response.status_code == 422
    assert response.json() == {
        "detail": "Command conversation belongs to another agent"
    }
    kick.assert_not_called()
    assert not other.calls
    assert not agent.calls
    assert not other.intents
    assert not agent.intents
    assert not app.volumes.host_storage.volumes_dir.exists()
    async with async_session() as session:
        assert await session.count(Volume) == 0
        assert await session.count(ThreadCommand) == 0


async def test_command_completion_waits_for_ledger_commit(
    app: Octomate,
    conversation: Conversation,
    command_body: dict[str, JsonValue],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        app.threads,
        "record_kick",
        AsyncMock(side_effect=RuntimeError("ledger unavailable")),
    )
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/commands/execute",
            headers={"X-Octomate-Request": "1"},
            json=command_body,
        )
    assert response.status_code == 500
    assert not app.active_reflexes


async def test_execution_uses_injected_nerves(
    app: Octomate,
    agent: ExecutingAgent,
    conversation: Conversation,
    command_body: dict[str, JsonValue],
) -> None:
    supplied = Nerves()
    app.dependency_overrides[nervous_system] = lambda: supplied
    receiver = MemoryFiber[Signal]()

    async def refuse() -> CommandSignal:
        signal = await receiver.receive()
        assert isinstance(signal, CommandSignal)
        async with supplied.events.publish(signal.context.address) as events:
            await events.send(
                Impulse(
                    CommandOutcomeEvent(
                        request_id=signal.request_id,
                        outcome=CommandError(status="busy", message="Receiver is busy"),
                    ),
                    signal.context.address,
                )
            )
        return signal

    with supplied.signals.accept(AgentTopic(agent.id), receiver):
        async with receiver, asyncio.TaskGroup() as tasks:
            received = tasks.create_task(refuse())
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.post(
                    "/api/commands/execute",
                    headers={"X-Octomate-Request": "1"},
                    json=command_body,
                )
    assert response.status_code == 409
    assert response.json() == {"detail": "Receiver is busy"}
    assert received.result().context.agent_id == agent.id
    assert received.result().delivery_id == command_body["delivery_id"]
    assert not agent.intents


async def test_concurrent_commands_keep_their_own_outcomes(
    app: Octomate,
    agent: ExecutingAgent,
    conversation: Conversation,
    command_body: dict[str, JsonValue],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    agent.behavior = "stream_complete"

    async def waiting() -> AsyncGenerator[ReactStreamEvent[ChannelOutput]]:
        entered.set()
        await release.wait()
        yield AgentRunResultEvent(AgentRunResult("Completed"))

    monkeypatch.setattr(agent, "events", waiting)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    ) as client:
        async with asyncio.TaskGroup() as tasks:
            first = tasks.create_task(
                client.post(
                    "/api/commands/execute",
                    headers={"X-Octomate-Request": "1"},
                    json=command_body,
                )
            )
            await entered.wait()
            try:
                second = await client.post(
                    "/api/commands/execute",
                    headers={"X-Octomate-Request": "1"},
                    json=command_body,
                )
                assert second.status_code == 409
                assert not first.done()
            finally:
                release.set()
    assert command_outcome(first.result()).outcome == CommandResult()
    assert len(agent.intents) == 1
    assert not app.active_reflexes
