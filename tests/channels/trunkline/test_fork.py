"""Teleporting native Codex history through the authenticated console API: the
import into a thread a driven agent carries on in."""

import asyncio
from collections.abc import AsyncGenerator
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest
from fastapi import UploadFile
from fastmcp import Client
from fastmcp.exceptions import ToolError
from pydantic_ai import DeferredToolRequests
from pydantic_ai.messages import ToolCallPart

from octomate.auth import current_user
from octomate.config.channels import ChannelConfig, FastapiChannelConfig
from octomate.database import async_session
from octomate.events import RunEndedEvent
from octomate.managers.invocation import Interruption
from octomate.mcp.dependencies import native_session
from octomate.mcp.gateway import NATIVE_TELEPORT_STARTED, gateway_mcp
from octomate.nerve import ChannelTopic, ThreadTopic
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.runs import ExternalAgentRun
from octomate.schemas.segments import TextSegment
from octomate.schemas.thread import Thread, ThreadKey
from octomate.schemas.triage import TeleportDecision
from octomate.schemas.user import User
from octomate.signals import NativeAwakeSignal, NativeGatewaySignal
from octomate.tentacles.fastapi import FastapiTentacle
from octomate.types.model import ModelCatalog, ModelMeta
from tests.agent.codex.test_transcript_fork import ForkCase
from tests.agent.codex.test_transcript_fork import case as case
from tests.support.agents import FakeAgent
from tests.support.channels import FakeChannelTentacle
from tests.support.managers import a_project, fixed_session
from tests.support.nerve import kick_and_wait, listening, settled
from tests.support.users import a_linked_profile, a_user


@pytest.fixture
async def client(case: ForkCase) -> AsyncGenerator[httpx2.AsyncClient]:
    app = case.tentacle.octomate
    async with async_session() as session:
        owner = await session.get(User, case.owner_id)
    assert owner is not None
    app.dependency_overrides[current_user] = lambda: owner
    channel = app.connect(
        FastapiTentacle(
            "trunkline",
            app,
            config=FastapiChannelConfig(agents=[case.tentacle.id]),
            managers=app.managers,
        )
    )
    await channel.probe()
    thread = await app.threads.get(case.source.thread_id)
    assert thread is not None
    await app.threads.record_outbound(
        thread,
        agent_tentacle_id=case.tentacle.id,
        segments=[TextSegment(data={"text": "Native source history"})],
        sender=await app.users.link_verified_profile(
            case.tentacle.id, owner.username, owner
        ),
    )
    async with (
        listening(app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url="http://test",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        yield client


async def source_key(case: ForkCase) -> ThreadKey:
    """The native thread's key, under which an operation on it shows."""
    thread = await case.tentacle.octomate.threads.get(case.source.thread_id)
    assert thread is not None
    return thread.key


async def teleport_to_trunkline(case: ForkCase, client: httpx2.AsyncClient) -> Thread:
    """The console's teleport of the native thread into a new Trunkline thread, and
    the thread it landed in."""
    app = case.tentacle.octomate
    path = f"/api/threads/{case.source.thread_id}"
    options = (await client.get(f"{path}/operations")).json()
    [address] = [
        one
        for one in options["teleport"]["destinations"]
        if one["channel_tentacle_id"] == "trunkline"
    ]
    async with app.nerves.events.subscribe(ThreadTopic(await source_key(case))) as live:
        response = await client.post(
            f"{path}/teleport", json={"destination": address, "hint": "Continue here"}
        )
        assert response.status_code == 202, response.text
        kinds = [event["event_kind"] for event in await settled(live)]
    assert "run_error" not in kinds
    listed = await app.threads.list_thread(user_id=case.owner_id)
    [landed] = [one for one in listed if one.channel_tentacle_id == "trunkline"]
    stored = await app.threads.get(landed.id)
    assert stored is not None
    assert stored.owner_id == case.owner_id
    return stored


@pytest.mark.parametrize(
    ("operation", "clear"),
    [
        ("permission-mode", False),
        ("permission-mode", True),
        ("effort", False),
        ("effort", True),
        ("catalog", False),
        ("execute", False),
    ],
)
async def test_native_session_rejects_direct_operations(
    case: ForkCase,
    client: httpx2.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    clear: bool,
) -> None:
    app = case.tentacle.octomate
    kick = Mock()
    monkeypatch.setattr(app.nerves.signals, "dispatch", kick)
    await app.conversations.set_permission_mode(case.source, "auto_review")
    await app.conversations.set_effort(case.source, "high")
    if operation in {"catalog", "execute"}:
        response = await client.post(
            f"/api/commands/{operation}",
            json={
                "agent_id": case.tentacle.id,
                "conversation_id": str(case.source.id),
                "address": {
                    "channel_tentacle_id": "trunkline",
                    "chat_type": "thread",
                    "chat_id": str(case.owner_id),
                    "user_id": str(case.owner_id),
                },
                "command_id": "skill",
                "delivery_id": "native-command",
            },
        )
    else:
        response = await client.patch(
            f"/api/threads/conversations/{case.source.id}/{operation}",
            json={operation.replace("-", "_"): None if clear else "unsupported"},
        )
    assert response.status_code == 409
    assert response.json()["detail"] == "Synced native sessions are read-only."
    stored = await app.conversations.get(case.source.id)
    assert stored.permission_mode == "auto_review"
    assert stored.effort == "high"
    assert [run.id for run in stored.runs] == [run.id for run in case.source.runs]
    assert (
        await app.threads.find_message(
            case.source.thread_id, "native-command", "inbound"
        )
        is None
    )
    kick.assert_not_called()
    case.fork.assert_not_awaited()


async def test_native_session_cannot_resolve_a_deferred_batch(
    case: ForkCase, client: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = case.tentacle.octomate
    kick = Mock()
    monkeypatch.setattr(app.nerves.signals, "dispatch", kick)
    thread = await app.threads.get(case.source.thread_id)
    assert thread is not None
    address = thread.key.address(str(case.owner_id))
    batch = await app.deferred_actions.create_batch(
        conversation=case.source,
        agent_tentacle_id=case.source.agent_tentacle_id,
        run_name="native",
        source_address=address,
        target_address=address,
        target_mode="main",
        decision=None,
        requests=DeferredToolRequests(
            approvals=[ToolCallPart(tool_name="test", args={}, tool_call_id="call")]
        ),
        response_mode="resume",
    )
    response = await client.post(
        f"/api/threads/batches/{batch.id}/resolve",
        json={"approvals": {str(next(iter(batch.approvals)).id): True}},
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "Synced native sessions are read-only."
    assert (await app.deferred_actions.get_batch(batch.id)).status == "pending"
    kick.assert_not_called()


async def test_a_native_session_lands_in_an_owned_thread_its_agent_carries_on(
    case: ForkCase, client: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = case.tentacle.octomate
    source = await app.threads.get(case.source.thread_id)
    assert source is not None
    await app.threads.rename(source, "Native work")
    stored = await teleport_to_trunkline(case, client)

    assert stored.title == "Native work"
    original = await app.threads.get(source.id)
    assert original is not None
    assert original.title == "Native work"
    assert stored.chat_id == str(case.owner_id)
    assert stored.handoffs == []
    assert stored.active_agent_tentacle_id == case.tentacle.id
    notice = stored.messages[-1]
    assert notice.actor_kind == "system"
    assert notice.direction == "inbound"
    assert notice.platform_message_id is None
    assert notice.message_text == (
        'Forked from "Native work".\n\n'
        "This fork has no server project. The source working directory "
        "and its files were not transferred.\n\n"
        f"Current channel address:\n{stored.key}/{case.owner_id}."
    )
    pending = await app.threads.pending_prompt_messages(
        stored, case.tentacle.id, trigger_message_id=notice.id
    )
    assert [message.id for message in pending] == [notice.id]

    kick = Mock()
    monkeypatch.setattr(app.nerves.signals, "dispatch", kick)
    sent = await client.post(
        f"/api/threads/{stored.channel_thread_id}/messages",
        json={"text": "continue the work"},
    )
    assert sent.status_code == 202
    kick.assert_called_once()
    after = await app.threads.get(stored.id)
    assert after is not None
    assert after.handoffs == []
    pending = await app.threads.pending_prompt_messages(
        after, case.tentacle.id, trigger_message_id=after.messages[-1].id
    )
    assert [message.id for message in pending] == [notice.id, after.messages[-1].id]
    assert pending[-1].message_text == "continue the work"

    refused = await client.post(
        f"/api/threads/{stored.channel_thread_id}/messages",
        json={"text": "switch agent", "model": "another-agent:"},
    )
    assert refused.status_code == 409
    assert kick.call_count == 1

    other = await a_user("other-reader")
    app.dependency_overrides[current_user] = lambda: other
    assert (await client.get(f"/api/threads/{stored.id}")).status_code == 404


@pytest.mark.parametrize("availability", ["available", "missing", "disabled"])
async def test_a_native_session_lands_on_its_project_only_where_it_is_served(
    case: ForkCase,
    client: httpx2.AsyncClient,
    tmp_path: Path,
    availability: str,
) -> None:
    app = case.tentacle.octomate
    root = tmp_path / "project"
    if availability != "missing":
        root.mkdir()
    project = a_project(
        root,
        name="native-project",
        owner_id=case.owner_id,
        enabled=availability != "disabled",
    )
    async with async_session() as session:
        session.add(project)
        await session.flush()
        source = await session.get(Thread, case.source.thread_id)
        assert source is not None
        source.project_id = project.id
        await session.commit()

    stored = await teleport_to_trunkline(case, client)

    available = availability == "available"
    assert stored.project_id == (project.id if available else None)
    if available:
        volume = await app.volumes.get(case.owner_id, project.volume_id)
    else:
        volume = await app.volumes.get(case.owner_id, thread_id=stored.id, usage="tree")
    assert volume is not None
    assert case.fork.call_args.kwargs["cwd"] == volume.path
    stored_source = await app.threads.get(case.source.thread_id)
    assert stored_source is not None
    assert stored_source.project_id == project.id


async def test_thread_access_does_not_grant_transcript_ownership(
    case: ForkCase, client: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = case.tentacle.octomate
    other = await a_user("participant")
    source = await app.threads.get(case.source.thread_id)
    assert source is not None
    await app.threads.record_outbound(
        source,
        agent_tentacle_id=case.tentacle.id,
        segments=[TextSegment(data={"text": "Shared thread access"})],
        sender=await app.users.link_verified_profile(
            case.tentacle.id, other.username, other
        ),
    )
    app.dependency_overrides[current_user] = lambda: other
    visible = await client.get(f"/api/threads/{case.source.thread_id}")
    assert visible.status_code == 200
    kick = Mock()
    monkeypatch.setattr(app.nerves.signals, "dispatch", kick)
    response = await client.post(
        f"/api/threads/{case.source.thread_id}/teleport",
        json={
            "destination": {
                "channel_tentacle_id": "trunkline",
                "chat_type": "thread",
                "chat_id": str(other.id),
                "user_id": str(other.id),
            },
            "hint": "Continue here",
        },
    )
    assert response.status_code == 403
    assert "Only the thread owner" in response.text
    kick.assert_not_called()
    case.fork.assert_not_awaited()
    listed = await app.threads.list_thread(user_id=other.id)
    assert [thread.id for thread in listed] == [case.source.thread_id]


@pytest.mark.parametrize("asked_by", ["console", "session"])
@pytest.mark.parametrize("destination", ["trunkline", "far"])
async def test_native_teleport_imports_completed_history_before_resuming(
    case: ForkCase,
    client: httpx2.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    destination: str,
    asked_by: str,
) -> None:
    """The console's teleport of a native thread and the native session's own
    enter at the same thread and carry the same history."""
    app = case.tentacle.octomate
    if destination == "far":
        far = app.connect(
            FakeChannelTentacle(
                "far", app, config=ChannelConfig(type="fake", agents=[case.tentacle.id])
            )
        )
        await far.probe()
        await a_linked_profile(app.users, "far", "alice", case.owner_id)
    case.tentacle.deps.providers.register_models(
        case.tentacle.id,
        ModelCatalog({"gpt-6-luna": ModelMeta()}, default_model="gpt-6-luna"),
    )
    runner = FakeAgent(id=case.tentacle.id)
    monkeypatch.setattr(case.tentacle, "run", runner.run)
    monkeypatch.setattr(case.tentacle, "run_stream_events", runner.run_stream_events)
    path = f"/api/threads/{case.source.thread_id}"
    options = (await client.get(f"{path}/operations")).json()
    assert options["teleport"]["reason"] is None
    [address] = [
        one
        for one in options["teleport"]["destinations"]
        if one["channel_tentacle_id"] == destination
    ]
    if asked_by == "console":
        async with app.nerves.events.subscribe(
            ThreadTopic(await source_key(case))
        ) as live:
            response = await client.post(
                f"{path}/teleport",
                json={"destination": address, "hint": "Continue here"},
            )
            assert response.status_code == 202, response.text
            kinds = [event["event_kind"] for event in await settled(live)]
        assert "run_error" not in kinds
        assert "gateway" in kinds
    else:
        async with async_session() as session:
            user = await session.get(User, case.owner_id)
        assert user is not None
        owner = await app.users.native_profile(case.tentacle.id, user.username)
        source = await app.threads.get(case.source.thread_id)
        assert owner is not None
        assert source is not None
        await kick_and_wait(
            app,
            NativeGatewaySignal(
                decision=TeleportDecision(
                    agent_id=case.tentacle.id,
                    hint="Continue here",
                    destination=ChannelAddress(**address),
                ),
                agent_id=case.tentacle.id,
                user_profile=owner,
                owner_id=case.owner_id,
                source=source.key.address(owner.channel_user_id),
            ),
        )
    listed = await app.threads.list_thread(user_id=case.owner_id)
    [landed] = [
        thread for thread in listed if thread.channel_tentacle_id == destination
    ]
    [copied] = await app.conversations.for_thread(landed.id)
    copied = await app.conversations.get(copied.id)
    assert copied.agent_tentacle_id == case.tentacle.id
    assert copied.permission_mode == "auto_review"
    assert copied.runs[-1].model_name == "gpt-6-luna"
    assert copied.external_id == case.fork.return_value
    assert copied.transcript_file_id is not None
    assert (
        await app.files.read(copied.transcript_file_id, owner_id=case.owner_id)
        == case.prefix
    )
    assert not landed.handoffs
    # Nothing runs there until someone writes: neither the console nor the session
    # asked to carry on.
    assert runner.turns == []
    assert (
        await app.conversations.get(case.source.id)
    ).external_id == case.source.external_id


async def test_a_native_session_that_asks_to_carry_on_runs_where_it_lands(
    case: ForkCase, client: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = case.tentacle.octomate
    case.tentacle.deps.providers.register_models(
        case.tentacle.id,
        ModelCatalog(
            {"openai:gpt-6-luna": ModelMeta()}, default_model="openai:gpt-6-luna"
        ),
    )
    runner = FakeAgent(id=case.tentacle.id)
    monkeypatch.setattr(case.tentacle, "run", runner.run)
    monkeypatch.setattr(case.tentacle, "run_stream_events", runner.run_stream_events)
    options = (
        await client.get(f"/api/threads/{case.source.thread_id}/operations")
    ).json()
    [address] = [
        one
        for one in options["teleport"]["destinations"]
        if one["channel_tentacle_id"] == "trunkline"
    ]
    async with async_session() as session:
        user = await session.get(User, case.owner_id)
    assert user is not None
    owner = await app.users.native_profile(case.tentacle.id, user.username)
    source = await app.threads.get(case.source.thread_id)
    assert owner is not None
    assert source is not None

    await kick_and_wait(
        app,
        NativeGatewaySignal(
            decision=TeleportDecision(
                agent_id=case.tentacle.id,
                hint="Continue here",
                destination=ChannelAddress(**address),
                resume=True,
            ),
            agent_id=case.tentacle.id,
            user_profile=owner,
            owner_id=case.owner_id,
            source=source.key.address(owner.channel_user_id),
        ),
    )

    [run] = runner.turns
    assert run.model == "gpt-6-luna"
    assert "Continuing the conversation here." in str(run.prompt)


@pytest.mark.parametrize("by_hook", [False, True])
async def test_observed_teleport_resumes_at_destination_while_source_stays_live(
    case: ForkCase,
    client: httpx2.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    by_hook: bool,
) -> None:
    agent = case.tentacle
    app = agent.octomate
    agent.deps.providers.register_models(
        agent.id, ModelCatalog({"gpt-6-luna": ModelMeta()}, default_model="gpt-6-luna")
    )
    runner = FakeAgent(id=agent.id)
    monkeypatch.setattr(agent, "run_stream_events", runner.run_stream_events)
    options = await client.get(f"/api/threads/{case.source.thread_id}/operations")
    [destination] = options.json()["teleport"]["destinations"]
    user = await app.users.get(case.owner_id)
    assert user is not None
    owner = await app.users.native_profile(agent.id, user.username)
    assert owner is not None
    key = await source_key(case)
    address = key.address(owner.channel_user_id)

    async def source() -> AsyncGenerator[RunEndedEvent]:
        session = app.gateway.get(case.source.id)
        assert session is not None
        active = app.active_reflexes[key]
        caller = await native_session(
            app.tentacles,
            agent.id,
            user.username,
            files=app.files,
            invocations=app.invocations,
            projects=app.projects,
            threads=app.threads,
            users=app.users,
        )
        server = gateway_mcp(
            fixed_session(caller),
            app.threads,
            app.nerves,
            conversations=app.conversations,
        )
        arguments = {
            "hint": "Continue here",
            "destination": destination,
            "resume": True,
        }
        async with (
            Client(server) as tools,
            app.nerves.events.subscribe(ChannelTopic("trunkline")) as live,
        ):
            with pytest.raises(ToolError, match="does not match"):
                await tools.call_tool(
                    "gateway_teleport",
                    {**arguments, "session_id": "other"},
                    meta={"threadId": key.chat_id},
                )
            result = await tools.call_tool(
                "gateway_teleport",
                {**arguments, "session_id": key.chat_id} if by_hook else arguments,
                meta=None if by_hook else {"threadId": key.chat_id},
            )
            assert result.data == NATIVE_TELEPORT_STARTED
            await asyncio.wait_for(settled(live), timeout=5)
        assert app.active_reflexes[key] is active
        assert app.gateway.get(case.source.id) is session
        assert session.decision is None
        [run] = runner.turns
        assert run.address.channel_tentacle_id == "trunkline"
        assert run.thread_id != case.source.thread_id
        yield RunEndedEvent(external=True, outcome="completed")

    await agent.siphon.reflex(
        NativeAwakeSignal(agent.id, case.source.id, address, owner),
        origin=address,
        interruption=Interruption(),
        source=source(),
    )
    case.fork.assert_awaited_once()
    assert not app.active_reflexes
    assert not app.gateway.sessions


async def test_a_native_session_with_a_prompt_answers_it_where_it_lands(
    case: ForkCase, client: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prompt is the user's next message there, so the turn reads it with the
    import notice still waiting, as a message typed there would."""
    case.tentacle.deps.providers.register_models(
        case.tentacle.id,
        ModelCatalog(
            {"openai:gpt-6-luna": ModelMeta()}, default_model="openai:gpt-6-luna"
        ),
    )
    runner = FakeAgent(id=case.tentacle.id)
    monkeypatch.setattr(case.tentacle, "run", runner.run)
    monkeypatch.setattr(case.tentacle, "run_stream_events", runner.run_stream_events)
    path = f"/api/threads/{case.source.thread_id}"
    options = (await client.get(f"{path}/operations")).json()
    [address] = [
        one
        for one in options["teleport"]["destinations"]
        if one["channel_tentacle_id"] == "trunkline"
    ]

    async with case.tentacle.octomate.nerves.events.subscribe(
        ThreadTopic(await source_key(case))
    ) as live:
        response = await client.post(
            f"{path}/teleport",
            json={"destination": address, "hint": "Continue here", "prompt": "Ship it"},
        )
        assert response.status_code == 202, response.text
        kinds = [event["event_kind"] for event in await settled(live)]

    assert "run_error" not in kinds
    [run] = runner.turns
    assert run.model == "gpt-6-luna"
    assert "Ship it" in str(run.prompt)
    assert f"Forked from conversation {case.source.id}." in str(run.prompt)


@pytest.mark.parametrize(
    ("invalid", "message"),
    [
        ("upload", "has not been uploaded"),
        ("incomplete", "No completed Codex turn"),
        ("permissions", "no supported permission preset"),
        ("boundary", "line boundary"),
        ("identity", "source session"),
        ("ancestor", "ancestor files"),
        ("model", "'gpt-6-luna', which 'codex' does not offer"),
    ],
)
async def test_native_teleport_validates_history_before_opening_destination(
    case: ForkCase,
    client: httpx2.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    invalid: str,
    message: str,
) -> None:
    app = case.tentacle.octomate
    case.tentacle.deps.providers.register_models(
        case.tentacle.id,
        ModelCatalog(
            {"gpt-6-sol" if invalid == "model" else "gpt-6-luna": ModelMeta()}
        ),
    )
    far = app.connect(
        FakeChannelTentacle(
            "far", app, config=ChannelConfig(type="fake", agents=[case.tentacle.id])
        )
    )
    await far.probe()
    await a_linked_profile(app.users, "far", "alice", case.owner_id)
    start = AsyncMock(wraps=far.start_thread)
    monkeypatch.setattr(far, "start_thread", start)
    data = case.prefix
    if invalid == "identity":
        data = data.replace(str(case.source.external_id).encode(), b"wrong-session")
    elif invalid == "ancestor":
        data = data.replace(b'"payload": {', b'"payload": {"history_base": {},', 1)
    async with async_session() as session:
        if invalid in {"upload", "identity", "ancestor"}:
            source = await session.get(Conversation, case.source.id)
            assert source is not None
            source.transcript_file_id = None
        run = await session.one(
            ExternalAgentRun,
            expressions=[ExternalAgentRun["end_offset"] == len(case.prefix)],
        )
        if invalid == "incomplete":
            run.end_offset = None
        elif invalid == "permissions":
            run.permission_mode = None
        elif invalid == "boundary":
            run.end_offset = len(case.prefix) - 1
        elif invalid in {"identity", "ancestor"}:
            run.end_offset = len(data)
        await session.commit()
        thread_count = await session.count(Thread)
    if invalid in {"identity", "ancestor"}:
        await app.conversations.store_transcript(
            UploadFile(BytesIO(data), filename="rollout.jsonl"),
            0,
            conversation=case.source,
            owner_id=case.owner_id,
        )
    async with app.nerves.events.subscribe(ThreadTopic(await source_key(case))) as live:
        response = await client.post(
            f"/api/threads/{case.source.thread_id}/teleport",
            json={
                "destination": {
                    "channel_tentacle_id": "far",
                    "chat_type": "dm",
                    "chat_id": "",
                    "user_id": "alice",
                },
                "hint": "Continue here",
            },
        )
        assert response.status_code == 202
        events = await settled(live)
    [failed] = [event for event in events if event["event_kind"] == "run_error"]
    assert message in str(failed["message"])
    start.assert_not_awaited()
    case.fork.assert_not_awaited()
    assert not far.sent
    assert not case.home.exists()
    async with async_session() as session:
        assert await session.count(Thread) == thread_count
