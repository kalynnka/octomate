"""Authenticated thread actions share gateway policy and execute the real graph."""

import asyncio
from collections.abc import AsyncGenerator
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest
from pydantic import SecretStr, ValidationError
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.tools import DeferredToolRequests
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.auth import current_user
from octomate.config import ChannelConfig, DiscordChannelConfig
from octomate.config.channels import FastapiChannelConfig
from octomate.database import async_session
from octomate.events import RunActivityChangedEvent
from octomate.managers.gateway import OctomateSession
from octomate.nerve import Impulse, Nerves, ThreadTopic
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.events import MessageEvent
from octomate.schemas.segments import TextSegment
from octomate.schemas.thread import Thread, ThreadKey
from octomate.schemas.user import User, UserProfile
from octomate.tentacles.acp.ink import AcpInk
from octomate.tentacles.fastapi import FastapiTentacle
from octomate.tentacles.fastapi.base import FastapiDirective
from octomate.types.deferred import DeferredResponseMode
from tentacles.discord.base import DiscordTentacle
from tentacles.discord.schema import DiscordAddress
from tests.channels.trunkline.test_web_app import ConsoleSocket
from tests.support.agents import FakeAgent
from tests.support.channels import FakeChannelTentacle
from tests.support.managers import a_conversation_manager, a_project
from tests.support.nerve import listening, settled
from tests.support.users import a_linked_profile, a_user, an_owned_profile


@dataclass
class Case:
    app: Octomate
    thread: Thread
    owner: User
    agent: FakeAgent
    receiver: FakeAgent
    far: FakeChannelTentacle
    channel: FastapiTentacle


@pytest.fixture
async def case(in_memory_engine: AsyncEngine, tmp_path: Path) -> Case:
    app = Octomate()
    app.volumes.host_storage.root = (tmp_path / "workspaces").resolve()
    owner = await a_user(profiles={"far": "alice"})
    app.dependency_overrides[current_user] = partial(app.users.get, owner.id)
    agent = app.connect(FakeAgent(id="first"))
    receiver = app.connect(FakeAgent(id="second"))
    channel = app.connect(
        FastapiTentacle(
            "trunkline", app, config=FastapiChannelConfig(agents=[agent.id])
        )
    )
    far = app.connect(
        FakeChannelTentacle(
            "far",
            app,
            config=ChannelConfig(type="fake", agents=[agent.id, receiver.id]),
        )
    )
    await channel.probe()
    await far.probe()
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id="trunkline",
            chat_type="thread",
            chat_id=str(owner.id),
            channel_thread_id=uuid7().hex,
        ),
        owner_id=owner.id,
    )
    await app.conversations.ensure(thread.id, agent_tentacle_id=agent.id)
    await app.threads.record_outbound(
        thread,
        agent_tentacle_id=agent.id,
        segments=[TextSegment(data={"text": "Original history"})],
        sender=await app.users.link_verified_profile(channel.id, str(owner.id), owner),
    )
    return Case(app, thread, owner, agent, receiver, far, channel)


@pytest.fixture
async def client(case: Case) -> AsyncGenerator[httpx2.AsyncClient]:
    async with (
        listening(case.app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=case.app),
            base_url="http://test",
            headers={"X-Octomate-Request": "1"},
        ) as client,
    ):
        yield client


@pytest.mark.parametrize("mode", ["live", "resume"])
async def test_participant_can_read_but_cannot_control_the_task(
    case: Case,
    client: httpx2.AsyncClient,
    mode: DeferredResponseMode,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bob = await a_user("bob", profiles={case.channel.id: "bob"})
    await case.app.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id=case.thread.channel_tentacle_id,
                chat_type=case.thread.chat_type,
                chat_id=case.thread.chat_id,
                channel_thread_id=case.thread.channel_thread_id,
                user_id="bob",
                sender=UserProfile(channel_user_id="bob", user_id=bob.id),
                segments=[TextSegment(data={"text": "A participant's message"})],
            )
        ]
    )
    [conversation] = await case.app.conversations.for_thread(case.thread.id)
    batch = await case.app.deferred_actions.create_batch(
        conversation=conversation,
        agent_tentacle_id=case.agent.id,
        run_name="react",
        source_address=case.thread.key.address(str(case.owner.id)),
        target_address=case.thread.key.address(str(case.owner.id)),
        target_mode="main",
        decision=None,
        requests=DeferredToolRequests(
            approvals=[ToolCallPart(tool_name="shell", args={}, tool_call_id="work")]
        ),
        response_mode=mode,
    )
    dispatch = Mock()
    monkeypatch.setattr(case.app.nerves.signals, "dispatch", dispatch)
    case.app.dependency_overrides[current_user] = lambda: bob
    path = f"/api/trunkline/threads/{case.thread.id}"
    assert (await client.get(f"{path}/messages")).status_code == 200
    refused = [
        await client.get(f"{path}/operations"),
        await client.post(
            f"{path}/teleport",
            json={
                "destination": {
                    "channel_tentacle_id": "trunkline",
                    "chat_type": "thread",
                    "chat_id": str(bob.id),
                    "user_id": str(bob.id),
                },
                "hint": "export",
            },
        ),
        await client.post(
            f"{path}/summon",
            json={
                "agent_id": "second",
                "model": "test",
                "brief": "take over",
                "hint": "change",
            },
        ),
        await client.patch(
            f"/api/trunkline/conversations/{conversation.id}/permission-mode",
            json={"permission_mode": "default"},
        ),
        await client.patch(
            f"/api/trunkline/conversations/{conversation.id}/effort",
            json={"effort": "high"},
        ),
        await client.post(
            f"/api/trunkline/batches/{batch.id}/resolve",
            json={"approvals": {str(batch.approvals[0].id): True}},
        ),
    ]
    assert [response.status_code for response in refused] == [403] * len(refused)
    dispatch.assert_not_called()
    stored = await case.app.conversations.get(conversation.id)
    assert stored.permission_mode == conversation.permission_mode
    assert stored.effort == conversation.effort
    assert (await case.app.deferred_actions.get_batch(batch.id)).status == "pending"
    assert not case.app.gateway.sessions


async def test_options_and_summon_here(case: Case, client: httpx2.AsyncClient) -> None:
    path = f"/api/trunkline/threads/{case.thread.id}"
    options = await client.get(f"{path}/operations")
    assert options.status_code == 200, options.text
    data = options.json()
    assert [one["channel_tentacle_id"] for one in data["teleport"]["destinations"]] == [
        "trunkline",
        "far",
    ]
    assert data["summon"]["here"]["channel_thread_id"] == case.thread.channel_thread_id
    assert all(
        route["agent_id"] == "second"
        for routes in data["summon"]["routes"].values()
        for route in routes
    )
    async with case.app.nerves.events.subscribe(ThreadTopic(case.thread.key)) as live:
        response = await client.post(
            f"{path}/summon",
            json={
                "agent_id": "second",
                "model": "test",
                "brief": "Investigate the existing work",
                "hint": "Changing agent",
            },
        )
        assert response.status_code == 202, response.text
        kinds = [event["event_kind"] for event in await settled(live)]
    assert "gateway" in kinds
    assert "run_error" not in kinds
    assert case.receiver.turns[-1].prompt == "Investigate the existing work"
    updated = await case.app.threads.get(case.thread.id)
    assert updated is not None
    assert updated.active_agent_tentacle_id == "second"
    assert updated.latest_handoff is not None
    assert updated.latest_handoff.brief == "Investigate the existing work"
    assert updated.latest_handoff.source_conversation_id is not None


async def test_inherited_chat_does_not_grant_access_to_a_private_fork(
    case: Case, client: httpx2.AsyncClient
) -> None:
    visitor = await a_user("bob", profiles={"trunkline": "bob", "lark": "ou_bob"})
    [inherited] = await case.app.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id="trunkline",
                chat_type=case.thread.chat_type,
                chat_id=case.thread.chat_id,
                channel_thread_id=case.thread.channel_thread_id,
                message_id="inherited",
                user_id="bob",
                sender=UserProfile(
                    channel_user_id="bob", user_id=visitor.id, name="Bob"
                ),
                segments=[TextSegment(data={"text": "inherited context"})],
            )
        ]
    )
    source = (await case.app.conversations.for_thread(case.thread.id))[0]
    destination = await case.app.threads.ensure(
        ThreadKey(
            channel_tentacle_id="trunkline",
            chat_type="thread",
            chat_id=str(case.owner.id),
            channel_thread_id=uuid7().hex,
        ),
        owner_id=case.owner.id,
    )
    target = await case.app.conversations.ensure(
        destination.id, agent_tentacle_id=case.agent.id
    )
    await case.app.conversations.fork(source, target)
    owner = await case.app.users.profile("trunkline", str(case.owner.id))
    assert owner is not None
    await case.app.threads.record_fork(
        source, destination, sender=owner, title="Private continuation"
    )
    [private] = await case.app.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id="trunkline",
                chat_type=destination.chat_type,
                chat_id=destination.chat_id,
                channel_thread_id=destination.channel_thread_id,
                message_id="private",
                user_id=str(case.owner.id),
                sender=owner,
                segments=[TextSegment(data={"text": "confidential continuation"})],
            )
        ]
    )
    path = f"/api/trunkline/threads/{destination.id}"
    for suffix in ("", "/messages", "/conversations", "/operations"):
        assert (await client.get(f"{path}{suffix}")).status_code == 200
    assert str(destination.id) in {
        thread["id"]
        for thread in (await client.get("/api/trunkline/threads")).json()["items"]
    }
    messages = (await client.get(f"{path}/messages")).json()["items"]
    assert inherited.message_text in {message["message_text"] for message in messages}
    assert (
        await case.app.threads.chat_message(owner, str(inherited.id))
    ).id == inherited.id
    assert [
        message.id
        for message in await case.app.threads.search_chat_messages(
            owner, "confidential"
        )
    ] == [private.id]

    case.app.dependency_overrides[current_user] = lambda: visitor
    assert (
        await client.get(f"/api/trunkline/threads/{case.thread.id}")
    ).status_code == 200
    for suffix in ("", "/messages", "/conversations", "/operations"):
        assert (await client.get(f"{path}{suffix}")).status_code == 404
    assert str(destination.id) not in {
        thread["id"]
        for thread in (await client.get("/api/trunkline/threads")).json()["items"]
    }
    linked = await case.app.users.profile("lark", "ou_bob")
    assert linked is not None
    assert (
        await case.app.threads.chat_message(linked, str(inherited.id))
    ).id == inherited.id
    assert await case.app.threads.search_chat_messages(linked, "confidential") == []
    for handle in (str(private.id), "#msg:private"):
        with pytest.raises(ValueError, match="no message"):
            await case.app.threads.chat_message(linked, handle)


@pytest.mark.parametrize("destination_kind", ["dm", "group", "trunkline"])
async def test_teleport_creates_independent_owned_destination(
    case: Case,
    client: httpx2.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    destination_kind: str,
) -> None:
    destination = asdict(ChannelAddress("far", "dm", "", "alice"))
    if destination_kind == "group":
        destination.update(chat_type="group", chat_id="another-room", shared=True)
    elif destination_kind == "trunkline":
        destination = asdict(
            ChannelAddress(
                "trunkline", "thread", str(case.owner.id), str(case.owner.id)
            )
        )
    await case.app.threads.rename(case.thread, "Radio check")
    await case.app.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id="trunkline",
                chat_type=case.thread.chat_type,
                chat_id=case.thread.chat_id,
                channel_thread_id=case.thread.channel_thread_id,
                message_id="radio-check",
                user_id=str(case.owner.id),
                sender=UserProfile(
                    channel_user_id=str(case.owner.id),
                    user_id=case.owner.id,
                    name=case.owner.name,
                ),
                segments=[TextSegment(data={"text": "radio check"})],
            )
        ]
    )
    source = (await case.app.conversations.for_thread(case.thread.id))[0]
    case.agent.models["opus"] = "picked-model"
    await case.app.conversations.record_agent_run(
        source,
        str(uuid7()),
        [
            ModelRequest(parts=[UserPromptPart("Keep this history")]),
            ModelResponse(parts=[TextPart("Understood")], model_name="opus"),
        ],
        model_name="opus",
        permission_mode="default",
    )
    await case.app.conversations.set_permission_mode(source, "default")
    async with case.app.nerves.events.subscribe(ThreadTopic(case.thread.key)) as live:
        response = await client.post(
            f"/api/trunkline/threads/{case.thread.id}/teleport",
            json={"destination": destination, "hint": "Work here"},
        )
        assert response.status_code == 202
        frames = await settled(live)
    assert "run_error" not in [frame["event_kind"] for frame in frames]
    event = next(frame for frame in frames if frame["event_kind"] == "gateway")
    landed_at = event["destination"]
    assert isinstance(landed_at, dict)
    assert landed_at["channel_tentacle_id"] == destination["channel_tentacle_id"]
    if destination_kind == "group":
        assert landed_at["chat_id"] == "another-room"
        assert landed_at["shared"]
        assert case.far.opened_dms == []
    # You asked for the move, so nothing runs there until you write.
    assert case.agent.turns == []
    threads = await case.app.threads.list_thread(user_id=case.owner.id)
    landed = next(thread for thread in threads if thread.id != case.thread.id)
    assert landed.id != case.thread.id
    assert landed.title == "Radio check"
    original = await case.app.threads.get(case.thread.id)
    assert original is not None
    assert original.title == "Radio check"
    source_messages = await client.get(
        f"/api/trunkline/threads/{case.thread.id}/messages"
    )
    assert source_messages.status_code == 200
    assert [
        message["message_text"] for message in reversed(source_messages.json()["items"])
    ] == [
        "Original history",
        "radio check",
        # The move's own line, left in the thread it left.
        "Work here",
    ]
    destination_messages = await client.get(
        f"/api/trunkline/threads/{landed.id}/messages"
    )
    assert destination_messages.status_code == 200
    question = next(
        message
        for message in destination_messages.json()["items"]
        if message["actor_kind"] == "human"
    )
    assert question["message_text"] == "radio check"
    assert question["sender"]["name"] == case.owner.name
    copied = (await case.app.conversations.for_thread(landed.id))[0]
    assert copied.id != source.id
    assert copied.permission_mode == "default"
    assert copied.runs[-1].model_name == "opus"
    assert (
        len(
            await a_conversation_manager().history(
                (await case.app.conversations.get(copied.id)).id
            )
        )
        == 2
    )
    # The landing is still recorded, on the model the conversation ran.
    stored = await case.app.threads.get(landed.id)
    assert stored is not None
    # The history up to the move, and the destination's own opener: the line the
    # move left in the thread it left is that thread's, and stays there.
    assert [
        (message.actor_kind, message.message_text) for message in stored.messages
    ] == [
        ("agent", "Original history"),
        ("human", "radio check"),
        ("system", "Work here"),
    ]
    assert stored.latest_handoff is not None
    assert stored.latest_handoff.to_agent_tentacle_id == "first"
    assert stored.latest_handoff.to_model == "opus"
    assert stored.latest_handoff.source_conversation_id == source.id
    assert (await case.app.conversations.get(source.id)).thread_id == case.thread.id


@pytest.mark.parametrize("moves", [True, False])
async def test_a_turn_the_agent_moved_ends_where_it_landed(
    case: Case, client: httpx2.AsyncClient, moves: bool
) -> None:
    """An agent's own teleport mid-turn ends the stream the way the console's
    operation does, naming the spell, so the console can follow it; a turn that
    stays says nothing."""
    if moves:
        case.agent.reception_teleport = "carrying on over there"
        case.agent.reception_teleport_destination = "far"
        # The far account the fake's crossing names.
        await a_linked_profile(case.app.users, "far", "ou_alice", case.owner.id)

    async with case.app.nerves.events.subscribe(ThreadTopic(case.thread.key)) as live:
        response = await client.post(
            f"/api/trunkline/threads/{case.thread.channel_thread_id}/messages",
            json={"text": "take this elsewhere"},
        )
        assert response.status_code == 202, response.text
        frames = await settled(live)

    assert "run_error" not in [frame["event_kind"] for frame in frames]
    landings = [frame for frame in frames if frame["event_kind"] == "gateway"]
    if not moves:
        assert landings == []
        return
    [landing] = landings
    assert landing["action"] == "teleport"
    landed_at = landing["destination"]
    assert isinstance(landed_at, dict)
    assert landed_at["channel_tentacle_id"] == "far"


async def test_a_teleport_with_a_prompt_sends_it_where_it_lands(
    case: Case, client: httpx2.AsyncClient
) -> None:
    """The console's shortcut for a teleport and the message after it: the prompt
    is the user's next message in the thread the move landed in."""
    path = f"/api/trunkline/threads/{case.thread.id}"
    options = (await client.get(f"{path}/operations")).json()
    [address] = [
        one
        for one in options["teleport"]["destinations"]
        if one["channel_tentacle_id"] == "trunkline"
    ]

    async with case.app.nerves.events.subscribe(ThreadTopic(case.thread.key)) as live:
        response = await client.post(
            f"{path}/teleport",
            json={
                "destination": address,
                "hint": "Continuing this conversation here.",
                "prompt": "Pick up the review",
            },
        )
        assert response.status_code == 202
        events = await settled(live)

    assert "run_error" not in [event["event_kind"] for event in events]
    [run] = case.agent.turns
    assert "Pick up the review" in str(run.prompt)
    threads = await case.app.threads.list_thread(user_id=case.owner.id)
    [landed] = [thread for thread in threads if thread.id != case.thread.id]
    assert run.thread_id == landed.id
    stored = await case.app.threads.get(landed.id)
    assert stored is not None
    [asked] = [one for one in stored.messages if one.direction == "inbound"]
    assert asked.message_text == "Pick up the review"
    # The move, then the run where it landed, shown on the thread that asked so
    # the console can follow it there.
    assert [event["event_kind"] for event in events] == [
        "reflex_awake",
        "reflex_phase_changed",
        "reflex_phase_changed",
        "gateway",
        "run_started",
        "run_activity_changed",
        "habitat_preparation",
        "habitat_preparation",
        "run_result",
        "run_ended",
        "reflex_phase_changed",
    ]
    assert [
        event["phase"]
        for event in events
        if event["event_kind"] == "reflex_phase_changed"
    ] == ["preparing", "moving", "finalizing"]
    assert [
        event["phase"]
        for event in events
        if event["event_kind"] == "habitat_preparation"
    ] == ["preparing", "ready"]
    moved, started = events[3], events[4]
    assert moved["action"] == "teleport"
    assert moved["announcement"] == "Continuing this conversation here."
    landed_at, started_at = moved["destination"], started["address"]
    assert isinstance(landed_at, dict)
    assert isinstance(started_at, dict)
    assert landed_at["channel_thread_id"] == landed.channel_thread_id
    assert started_at["channel_thread_id"] == landed.channel_thread_id


async def test_a_prompt_follows_a_teleport_only_into_trunkline(
    case: Case, client: httpx2.AsyncClient
) -> None:
    response = await client.post(
        f"/api/trunkline/threads/{case.thread.id}/teleport",
        json={
            "destination": asdict(ChannelAddress("far", "dm", "", "alice")),
            "hint": "Work here",
            "prompt": "Pick up the review",
        },
    )

    assert response.status_code == 409
    assert "only into a Trunkline thread" in response.json()["detail"]
    assert case.far.opened_dms == []


@pytest.mark.parametrize("operation", ["teleport", "summon"])
async def test_actions_require_thread_ownership(
    case: Case, client: httpx2.AsyncClient, operation: str
) -> None:
    other = await a_user("other")
    case.app.dependency_overrides[current_user] = lambda: other
    path = f"/api/trunkline/threads/{case.thread.id}"
    assert (await client.get(f"{path}/operations")).status_code == 404
    body = (
        {"agent_id": "second", "model": "test", "brief": "Take over", "hint": "go"}
        if operation == "summon"
        else {
            "destination": {
                "channel_tentacle_id": "far",
                "chat_type": "dm",
                "chat_id": "",
                "user_id": "alice",
            },
            "hint": "go",
        }
    )
    assert (await client.post(f"{path}/{operation}", json=body)).status_code == 404
    assert not case.far.opened_dms


async def test_validation_precedes_side_effects(
    case: Case, client: httpx2.AsyncClient
) -> None:
    path = f"/api/trunkline/threads/{case.thread.id}"
    invalid = await client.post(
        f"{path}/summon",
        json={
            "agent_id": "first",
            "model": "test",
            "brief": "Take over",
            "hint": "go",
        },
    )
    assert invalid.status_code == 409
    invalid = await client.post(
        f"{path}/teleport",
        json={
            "destination": {
                "channel_tentacle_id": "unlinked",
                "chat_type": "dm",
                "chat_id": "",
                "user_id": "alice",
            },
            "hint": "go",
        },
    )
    assert invalid.status_code == 409
    assert not case.far.opened_dms
    assert not case.receiver.turns


async def test_busy_thread_is_refused(case: Case, client: httpx2.AsyncClient) -> None:
    conversation = (await case.app.conversations.for_thread(case.thread.id))[0]
    session = OctomateSession(
        user_profile=an_owned_profile("far", "alice", user=case.owner),
        nerves=Nerves(),
        channel_routes={},
        current_agent_id="first",
        conversation_id=conversation.id,
        users=case.app.users,
        threads=case.app.threads,
        workspaces=case.app.workspaces,
    )
    async with case.app.gateway.driving(session):
        response = await client.post(
            f"/api/trunkline/threads/{case.thread.id}/teleport",
            json={
                "destination": {
                    "channel_tentacle_id": "far",
                    "chat_type": "dm",
                    "chat_id": "",
                    "user_id": "alice",
                },
                "hint": "go",
            },
        )
    assert response.status_code == 409
    assert not case.far.opened_dms


async def test_failed_open_reports_stream_error(
    case: Case, client: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(case.far.ink, "open_dm", AsyncMock(return_value=None))
    async with case.app.nerves.events.subscribe(ThreadTopic(case.thread.key)) as live:
        response = await client.post(
            f"/api/trunkline/threads/{case.thread.id}/teleport",
            json={
                "destination": {
                    "channel_tentacle_id": "far",
                    "chat_type": "dm",
                    "chat_id": "",
                    "user_id": "alice",
                },
                "hint": "go",
            },
        )
        assert response.status_code == 202
        kinds = [event["event_kind"] for event in await settled(live)]
    assert "run_error" in kinds
    assert "gateway" not in kinds
    assert not case.agent.turns


async def test_trunkline_has_no_dm_or_sub_thread_surface(case: Case) -> None:
    assert not case.channel.surfaces.direct_message
    assert not case.channel.surfaces.sub_thread
    assert await case.channel.open_dm(str(case.owner.id)) is None
    assert not case.channel.accepts_sub_thread(
        ChannelAddress(
            channel_tentacle_id=case.channel.id,
            chat_type="dm",
            chat_id=str(case.owner.id),
            user_id=str(case.owner.id),
        )
    )


async def test_trunkline_directives_require_a_thread(case: Case) -> None:
    with pytest.raises(ValidationError):
        FastapiDirective(thread_id="", user=case.owner, text="hello")
    directive = FastapiDirective(thread_id=uuid7().hex, user=case.owner, text="hello")
    event = await case.channel.chromo.sip(directive)
    assert event is not None
    assert event.chat_type == "thread"
    assert event.channel_thread_id == directive.thread_id


async def test_unsupported_fork_harness_is_not_offered(
    case: Case, client: httpx2.AsyncClient
) -> None:
    case.agent.ink = AcpInk()
    path = f"/api/trunkline/threads/{case.thread.id}"
    options = (await client.get(f"{path}/operations")).json()
    assert options["teleport"]["destinations"] == []
    assert "forking" in options["teleport"]["reason"]
    refused = await client.post(
        f"{path}/teleport",
        json={
            "destination": {
                "channel_tentacle_id": "far",
                "chat_type": "dm",
                "chat_id": "",
                "user_id": "alice",
            },
            "hint": "go",
        },
    )
    assert refused.status_code == 409
    assert not case.far.opened_dms


async def test_external_thread_unknown_privacy_does_not_export_history(
    case: Case, client: httpx2.AsyncClient
) -> None:
    thread = await case.app.threads.ensure(
        ThreadKey(
            channel_tentacle_id="far",
            chat_type="thread",
            chat_id="room",
            channel_thread_id=uuid7().hex,
        ),
        owner_id=case.owner.id,
    )
    await case.app.conversations.ensure(thread.id, agent_tentacle_id="first")
    profile = await case.app.users.profile("far", "alice")
    assert profile is not None
    await case.app.threads.record_outbound(
        thread,
        agent_tentacle_id="first",
        sender=profile,
        segments=[TextSegment(data={"text": "shared"})],
    )
    path = f"/api/trunkline/threads/{thread.id}"
    options = (await client.get(f"{path}/operations")).json()
    assert options["source"]["user_id"] == profile.channel_user_id
    assert options["source"]["shared"] is True
    assert options["teleport"]["destinations"] == []
    assert "Shared history" in options["teleport"]["reason"]
    # Another agent can still take it over where it is.
    assert options["summon"]["here"]["channel_thread_id"] == thread.channel_thread_id
    response = await client.post(
        f"{path}/teleport",
        json={
            "destination": {
                "channel_tentacle_id": "trunkline",
                "chat_type": "thread",
                "chat_id": str(case.owner.id),
                "user_id": str(case.owner.id),
            },
            "hint": "export",
        },
    )
    assert response.status_code == 409


async def test_external_thread_its_channel_calls_private_exports_history(
    case: Case, client: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(case.far, "is_shared", lambda address: False)
    thread = await case.app.threads.ensure(
        ThreadKey(
            channel_tentacle_id="far",
            chat_type="thread",
            chat_id="alice",
            channel_thread_id=uuid7().hex,
        ),
        owner_id=case.owner.id,
    )
    await case.app.conversations.ensure(thread.id, agent_tentacle_id="first")
    profile = await case.app.users.profile("far", "alice")
    assert profile is not None
    await case.app.threads.record_outbound(
        thread,
        agent_tentacle_id="first",
        sender=profile,
        segments=[TextSegment(data={"text": "private"})],
    )
    path = f"/api/trunkline/threads/{thread.id}"
    options = (await client.get(f"{path}/operations")).json()
    assert options["source"]["shared"] is False
    assert options["teleport"]["reason"] is None
    assert any(
        one["channel_tentacle_id"] == "trunkline"
        for one in options["teleport"]["destinations"]
    )
    # Teleport lists, per channel, the routes that keep this conversation's agent.
    assert {
        channel: {route["agent_id"] for route in routes}
        for channel, routes in options["teleport"]["routes"].items()
    } == {"trunkline": {"first"}, "far": {"first"}}
    async with case.app.nerves.events.subscribe(ThreadTopic(thread.key)) as live:
        response = await client.post(
            f"{path}/teleport",
            json={
                "destination": {
                    "channel_tentacle_id": "trunkline",
                    "chat_type": "thread",
                    "chat_id": str(case.owner.id),
                    "user_id": str(case.owner.id),
                },
                "hint": "Work in the browser",
            },
        )
        assert response.status_code == 202, response.text
        kinds = [event["event_kind"] for event in await settled(live)]
    assert "run_error" not in kinds


async def test_trunkline_offers_a_new_thread_without_a_dm(case: Case) -> None:
    profile = await case.app.users.profile("far", "alice")
    assert profile is not None
    gateway = OctomateSession(
        nerves=Nerves(),
        channel_routes=case.app.gateway.available_routes(
            case.app.channels, case.app.agents
        ),
        current_agent_id="first",
        channels=case.app.channels,
        agents=case.app.agents,
        users=case.app.users,
        user_profile=profile,
        conversation_address=ChannelAddress(
            channel_tentacle_id="far", chat_type="dm", chat_id="alice", user_id="alice"
        ),
        threads=case.app.threads,
        workspaces=case.app.workspaces,
    )
    destinations = await gateway.destinations()
    destination = ChannelAddress(
        "trunkline", "thread", str(case.owner.id), str(case.owner.id)
    )
    assert destination in destinations
    assert not any(
        one.channel_tentacle_id == "trunkline" and one.chat_type == "dm"
        for one in destinations
    )
    assert await gateway.prepare_address(destination) == destination
    await gateway.teleport(destination=destination, hint="Work in browser")
    assert gateway.decision is not None


async def test_native_teleport_requires_a_transcript_fork_agent(
    case: Case, client: httpx2.AsyncClient
) -> None:
    thread = await case.app.threads.ensure(
        ThreadKey(
            channel_tentacle_id="codex",
            chat_type="thread",
            chat_id=str(case.owner.id),
            channel_thread_id=uuid7().hex,
        ),
        native=True,
        owner_id=case.owner.id,
    )
    await case.app.conversations.ensure(
        thread.id, agent_tentacle_id="codex", native=True
    )
    await case.app.threads.record_outbound(
        thread,
        agent_tentacle_id="codex",
        sender=await case.app.users.link_verified_profile(
            "codex", case.owner.username, case.owner
        ),
        segments=[TextSegment(data={"text": "native"})],
    )
    path = f"/api/trunkline/threads/{thread.id}"
    options = (await client.get(f"{path}/operations")).json()
    assert options["teleport"]["destinations"] == []
    assert "import this native history" in options["teleport"]["reason"]
    assert "teleport it into a thread first" in options["summon"]["reason"]
    response = await client.post(
        f"{path}/teleport",
        json={
            "destination": {
                "channel_tentacle_id": "far",
                "chat_type": "dm",
                "chat_id": "",
                "user_id": "alice",
            },
            "hint": "go",
        },
    )
    assert response.status_code == 409
    assert not case.far.opened_dms


@pytest.mark.parametrize(
    ("shared", "agent_id", "refusal"),
    [
        # Nothing suggested, yet browsing can still find a place to teleport to.
        (False, "first", None),
        (True, "first", "Shared history"),
        (False, "absent", "runs this conversation's agent"),
    ],
)
async def test_an_empty_offer_is_closed_only_by_what_rules_it_out(
    case: Case, shared: bool, agent_id: str, refusal: str | None
) -> None:
    gateway = OctomateSession(
        user_profile=an_owned_profile("far", "alice", user=case.owner),
        nerves=Nerves(),
        channel_routes=case.app.gateway.available_routes(
            case.app.channels, case.app.agents
        ),
        current_agent_id=agent_id,
        channels=case.app.channels,
        conversation_address=ChannelAddress(
            "far", "thread", "room", "alice", "topic", shared=shared
        ),
        users=case.app.users,
        threads=case.app.threads,
        workspaces=case.app.workspaces,
    )
    gateway.destination_cache = []

    operations = await gateway.operations

    assert operations.teleport.destinations == []
    if refusal is None:
        assert operations.teleport.reason is None
    else:
        assert refusal in (operations.teleport.reason or "")
    # Another agent runs on this channel, so Summon stays open as well.
    assert operations.summon.reason is None


async def test_thread_capability_requires_own_channel_address(case: Case) -> None:
    channel = case.far
    address = ChannelAddress(
        channel_tentacle_id=channel.id,
        chat_type="dm",
        chat_id="account",
        user_id="account",
    )
    assert channel.accepts_sub_thread(address)
    assert not channel.accepts_sub_thread(
        replace(address, channel_tentacle_id="another-channel")
    )


async def test_discord_dm_threads_are_not_offered(case: Case) -> None:
    discord = case.app.connect(
        DiscordTentacle(
            "discord",
            case.app,
            config=DiscordChannelConfig(
                bot_token=SecretStr("test-only"), agents=["first", "second"]
            ),
        )
    )
    discord.self_profile = UserProfile(channel_user_id="bot", name="Discord")
    profile = await a_linked_profile(
        case.app.users, "discord", "discord-user", case.owner.id
    )
    session = OctomateSession(
        nerves=Nerves(),
        channel_routes=case.app.gateway.available_routes(
            case.app.channels, case.app.agents
        ),
        current_agent_id="first",
        channels=case.app.channels,
        agents=case.app.agents,
        users=case.app.users,
        user_profile=an_owned_profile("trunkline", str(case.owner.id), user=case.owner),
        conversation_address=ChannelAddress(
            channel_tentacle_id="trunkline",
            chat_type="thread",
            chat_id=str(case.owner.id),
            channel_thread_id=uuid7().hex,
            user_id=str(case.owner.id),
        ),
        threads=case.app.threads,
        workspaces=case.app.workspaces,
    )
    options = await session.operations
    assert all(
        destination.channel_tentacle_id != "discord"
        for destination in options.teleport.destinations + options.summon.destinations
    )
    dm = ChannelAddress(
        channel_tentacle_id="discord",
        chat_type="dm",
        chat_id="dm",
        user_id=profile.channel_user_id,
    )
    assert not discord.accepts_sub_thread(dm)
    group = ChannelAddress(
        channel_tentacle_id="discord",
        chat_type="group",
        chat_id="room",
        user_id=profile.channel_user_id,
        shared=True,
    )
    assert discord.accepts_sub_thread(group)
    assert not discord.accepts_sub_thread(
        replace(group, channel_tentacle_id="another-discord")
    )


async def test_new_trunkline_destination_is_owned_and_independent(
    case: Case, client: httpx2.AsyncClient
) -> None:
    body = {
        "destination": {
            "channel_tentacle_id": "trunkline",
            "chat_type": "thread",
            "chat_id": str(case.owner.id),
            "user_id": str(case.owner.id),
        },
        "hint": "New workspace",
    }
    async with case.app.nerves.events.subscribe(ThreadTopic(case.thread.key)) as live:
        response = await client.post(
            f"/api/trunkline/threads/{case.thread.id}/teleport", json=body
        )
        assert response.status_code == 202
        kinds = [event["event_kind"] for event in await settled(live)]
    assert "run_error" not in kinds
    assert "gateway" in kinds
    listed = await case.app.threads.list_thread(user_id=case.owner.id)
    [landed] = [thread for thread in listed if thread.id != case.thread.id]
    assert landed.channel_tentacle_id == "trunkline"
    assert landed.chat_type == "thread"
    assert landed.channel_thread_id != case.thread.channel_thread_id
    assert landed.active_agent_tentacle_id == "first"
    original = await case.app.threads.get(case.thread.id)
    assert original is not None
    assert original.active_agent_tentacle_id == "first"


async def test_address_listing_opens_one_level_and_authorizes_nothing(
    case: Case, client: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = DiscordAddress(
        "far", "group", "", "alice", metadata={"name": "Development", "inside": "200"}
    )
    room = DiscordAddress(
        "far",
        "group",
        "room",
        "alice",
        shared=True,
        metadata={"name": "planning", "server": "Development"},
    )
    listing = AsyncMock(side_effect=[[server], [room]])
    monkeypatch.setattr(case.far.ink, "list_addresses", listing)
    path = f"/api/trunkline/threads/{case.thread.id}"

    top = await client.get(f"{path}/channels/far/addresses")
    opened = await client.get(
        f"{path}/channels/far/addresses",
        params={"inside": top.json()[0]["metadata"]["inside"]},
    )

    assert top.status_code == 200, top.text
    assert top.json() == [asdict(server)]
    assert opened.json() == [asdict(room)]
    assert opened.json()[0]["metadata"] == {
        "name": "planning",
        "server": "Development",
    }
    # Each level is asked for as the requester's linked identity.
    requester = ChannelAddress("far", "dm", "", "alice")
    assert [call.args for call in listing.await_args_list] == [
        (requester, None),
        (requester, "200"),
    ]
    # Access lost after the listing is refused at execution, before anything opens.
    monkeypatch.setattr(
        case.far.ink,
        "prepare_address",
        AsyncMock(side_effect=ValueError("The requester can no longer use it.")),
    )
    refused = await client.post(
        f"{path}/teleport",
        json={"destination": opened.json()[0], "hint": "go"},
    )
    assert refused.status_code == 409
    assert "no longer" in refused.json()["detail"]
    assert not case.far.sub_threads


async def test_address_listing_says_why_it_cannot_list(
    case: Case, client: httpx2.AsyncClient
) -> None:
    for channel_id in ("unlinked", "unserved"):
        channel = case.app.connect(
            FakeChannelTentacle(
                channel_id,
                case.app,
                config=ChannelConfig(
                    type="fake",
                    agents=["first" if channel_id == "unlinked" else "absent"],
                ),
            )
        )
        await channel.probe()
    path = f"/api/trunkline/threads/{case.thread.id}/channels"
    refusals = {
        "far": "cannot be browsed",
        "missing": "No connected channel",
        "unlinked": "Link your profile",
        "unserved": "No connected agent",
    }

    for channel_id, sentence in refusals.items():
        response = await client.get(f"{path}/{channel_id}/addresses")
        assert response.status_code == 409, response.text
        assert sentence in response.json()["detail"]

    other = await a_user("other")
    case.app.dependency_overrides[current_user] = lambda: other
    assert (await client.get(f"{path}/far/addresses")).status_code == 404


@pytest.mark.parametrize("viewer", ["owner", "participant", "stranger", "unowned"])
async def test_execution_details_require_the_owner(
    case: Case,
    client: httpx2.AsyncClient,
    tmp_path: Path,
    viewer: Literal["owner", "participant", "stranger", "unowned"],
) -> None:
    participant = await a_user("participant", profiles={case.channel.id: "participant"})
    await case.app.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id=case.thread.channel_tentacle_id,
                chat_type=case.thread.chat_type,
                chat_id=case.thread.chat_id,
                channel_thread_id=case.thread.channel_thread_id,
                user_id="participant",
                sender=UserProfile(
                    channel_user_id="participant", user_id=participant.id
                ),
                segments=[TextSegment(data={"text": "Public participant message"})],
            )
        ]
    )
    [conversation] = await case.app.conversations.for_thread(case.thread.id)
    await case.app.conversations.record_external_run(
        conversation,
        run_id=str(uuid7()),
        native_session_id="private-session",
        messages=[ModelRequest(parts=[UserPromptPart("private-transcript-canary")])],
        cwd=tmp_path / "private-workspace-canary",
    )
    project = a_project(tmp_path / "private-project-canary", owner_id=case.owner.id)
    additional = [
        a_project(tmp_path / name, owner_id=case.owner.id) for name in ("one", "two")
    ]
    async with async_session() as session:
        session.add(project)
        session.add_all(additional)
        await session.commit()
    await case.app.threads.bind(case.thread.id, project, additional_projects=additional)
    await case.app.deferred_actions.create_batch(
        conversation=conversation,
        agent_tentacle_id=case.agent.id,
        run_name="react",
        source_address=case.thread.key.address(str(case.owner.id)),
        target_address=case.thread.key.address(str(case.owner.id)),
        target_mode="main",
        decision=None,
        requests=DeferredToolRequests(
            approvals=[
                ToolCallPart(
                    tool_name="private-approval-canary", args={}, tool_call_id="work"
                )
            ]
        ),
        response_mode="resume",
    )
    match viewer:
        case "owner":
            user = case.owner
            expected = 200
        case "participant":
            user = participant
            expected = 403
        case "stranger":
            user = await a_user("stranger")
            expected = 404
        case "unowned":
            user = case.owner
            expected = 403
            async with async_session() as session:
                stored = await session.get(Thread, case.thread.id)
                assert stored is not None
                stored.owner_id = None
                await session.commit()
    case.app.dependency_overrides[current_user] = lambda: user
    path = f"/api/trunkline/threads/{case.thread.id}"
    for suffix, canary in (
        ("detail", "private-transcript-canary"),
        ("conversations/messages", "private-transcript-canary"),
        (f"conversations/{conversation.id}/messages", "private-transcript-canary"),
        ("conversations", "private-workspace-canary"),
        ("batches", "private-approval-canary"),
        ("projects", "private-project-canary"),
        ("usage", "input_tokens"),
        (f"conversations/{conversation.id}/usage", "input_tokens"),
    ):
        response = await client.get(f"{path}/{suffix}")
        assert response.status_code == expected, (suffix, response.text)
        assert (canary in response.text) is (viewer == "owner")
        if suffix == "detail" and viewer == "owner":
            assert (
                response.json()["projects"]
                == (await client.get(f"{path}/projects")).json()
            )
            [batch] = response.json()["batches"]
            assert "requests" not in batch
    ledger = await client.get(f"{path}/messages")
    assert ledger.status_code == (404 if viewer == "stranger" else 200)
    if viewer != "stranger":
        assert "Public participant message" in ledger.text
        assert "Original history" in ledger.text
        assert "private-transcript-canary" not in ledger.text


@pytest.mark.parametrize("replay", [False, True])
@pytest.mark.parametrize("by_key", [False, True])
@pytest.mark.parametrize("ownership", ["owner", "participant", "unowned"])
async def test_raw_socket_checks_ownership_before_subscribing_or_replaying(
    case: Case,
    replay: bool,
    by_key: bool,
    ownership: Literal["owner", "participant", "unowned"],
) -> None:
    if ownership != "owner":
        other = await a_user("other-owner")
        async with async_session() as session:
            stored = await session.get(Thread, case.thread.id)
            assert stored is not None
            stored.owner_id = other.id if ownership == "participant" else None
            await session.commit()
    topic = ThreadTopic(case.thread.key)
    event = RunActivityChangedEvent(
        activity="using_tools", display_text="private-live-canary"
    )
    case.app.nerves.events.retained[topic] = [Impulse(event)]
    query = (
        f"thread_key={case.thread.channel_thread_id}"
        if by_key
        else f"thread_id={case.thread.id}"
    )
    socket = ConsoleSocket(case.app, f"{query}&replay={str(replay).lower()}")
    try:
        response = await asyncio.wait_for(socket.outbound.get(), 5)
        if ownership != "owner":
            assert response["type"] == "websocket.close"
            assert response["code"] == 1008
            assert topic not in case.app.nerves.events.subscribers
            assert socket.outbound.empty()
            return
        assert response["type"] == "websocket.accept"
        if not replay:
            assert socket.outbound.empty()
            case.app.nerves.events.deliver(topic, Impulse(event))
        received = await asyncio.wait_for(socket.outbound.get(), 5)
        assert "private-live-canary" in received["text"]
    finally:
        await socket.leave()
    assert topic not in case.app.nerves.events.subscribers
