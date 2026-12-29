"""The console requests interruption through the existing agent signal path."""

import asyncio
from pathlib import Path
from unittest.mock import Mock, call

import httpx2
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.auth import current_user
from octomate.config import OctomateConfig
from octomate.config.channels import FastapiChannelConfig
from octomate.events import ReflexAsleepEvent
from octomate.nerve import AgentTopic, ThreadTopic
from octomate.schemas.segments import TextSegment
from octomate.schemas.thread import Thread, ThreadKey
from octomate.schemas.triage import SummonDecision
from octomate.schemas.user import User
from octomate.signals import AsleepSignal
from octomate.tentacles.fastapi.base import FastapiDirective, FastapiTentacle
from tests.agent.core.test_inbound_run import WaitingAgent
from tests.support.agents import FakeAgent
from tests.support.managers import a_project, a_registry
from tests.support.nerve import listening
from tests.support.users import a_user, auth_config


@pytest.fixture
async def case(
    in_memory_engine: AsyncEngine,
) -> tuple[Octomate, FastapiTentacle, User, Thread, WaitingAgent]:
    app = Octomate(config=OctomateConfig(auth=auth_config()))
    owner = await a_user()
    app.dependency_overrides[current_user] = lambda: owner
    app.connect(
        FakeAgent(
            id="first",
            reception_summon=SummonDecision(
                agent_id="second",
                model="test",
                reason="Handoff",
                hint="Continue",
                brief="Finish the work",
            ),
        )
    )
    agent = app.connect(WaitingAgent(id="second"))
    channel = app.connect(
        FastapiTentacle(
            "trunkline",
            app,
            config=FastapiChannelConfig(agents=["first", "second"]),
            managers=app.managers,
        )
    )
    await channel.probe()
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id=channel.id,
            chat_type="thread",
            chat_id=str(owner.id),
            channel_thread_id=uuid7().hex,
        ),
        owner_id=owner.id,
    )
    return app, channel, owner, thread, agent


@pytest.mark.parametrize("route", ["first:", "second:"])
@pytest.mark.parametrize("multiple", [False, True])
async def test_interrupt_settles_the_receiving_agent_after_handoff(
    case: tuple[Octomate, FastapiTentacle, User, Thread, WaitingAgent],
    route: str,
    multiple: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, channel, owner, thread, agent = case
    if multiple:
        projects = [
            a_project(tmp_path / name, owner_id=owner.id)
            for name in ("primary", "additional")
        ]
        for project in projects:
            project.root.mkdir()
        await a_registry(*projects)
        thread = await app.threads.bind(
            thread.id, projects[0], additional_projects=projects[1:]
        )
    async with (
        listening(app),
        app.nerves.events.subscribe(ThreadTopic(thread.key)) as events,
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url="http://test",
            headers={"X-Octomate-Request": "1"},
        ) as client,
        asyncio.timeout(5),
    ):
        await channel.handle_directive(
            FastapiDirective(
                user=owner,
                thread_id=thread.channel_thread_id or "",
                text="Work",
                model=route,
            )
        )
        await agent.entered.wait()
        workspace = agent.turns[-1].invocation.workspace
        if multiple:
            assert len(workspace.storage.projects) == 2
            for project, tree in zip(
                workspace.storage.projects,
                [workspace.storage.volume, *workspace.storage.additional_volumes],
                strict=True,
            ):
                (tree.path / "pending.txt").write_text(project.name)
        dispatched = Mock(wraps=app.nerves.signals.dispatch)
        delivered = Mock(wraps=app.nerves.signals.deliver)
        monkeypatch.setattr(app.nerves.signals, "dispatch", dispatched)
        monkeypatch.setattr(app.nerves.signals, "deliver", delivered)
        response = await client.post(f"/api/threads/{thread.id}/interrupt")
        assert response.status_code == 202, response.text
        assert dispatched.call_args_list == [
            call(AgentTopic(agent.id), AsleepSignal(thread=thread.key))
        ]
        delivered.assert_not_called()
        async for impulse in events:
            if isinstance(impulse.event, ReflexAsleepEvent):
                assert impulse.event.outcome == "cancelled"
                break
    assert agent.closed.is_set()
    assert thread.key not in app.active_reflexes
    if multiple:
        for project, tree in zip(
            workspace.storage.projects,
            [workspace.storage.volume, *workspace.storage.additional_volumes],
            strict=True,
        ):
            assert (tree.path / "pending.txt").read_text() == project.name
            assert tree.storage.uses == 0


@pytest.mark.parametrize(
    ("reason", "status"),
    [
        ("idle", 409),
        ("unknown", 404),
        ("other-owner", 404),
        ("native", 409),
        ("signed-out", 401),
    ],
)
async def test_interrupt_preserves_thread_authorization_and_read_only_boundaries(
    case: tuple[Octomate, FastapiTentacle, User, Thread, WaitingAgent],
    reason: str,
    status: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _, owner, thread, _ = case
    if reason == "native":
        thread = await app.threads.ensure(
            thread.key.model_copy(update={"channel_thread_id": uuid7().hex}),
            native=True,
            owner_id=owner.id,
        )
    await app.threads.record_outbound(
        thread,
        agent_tentacle_id="second",
        segments=[TextSegment(data={"text": "Existing conversation"})],
        sender=await app.users.link_verified_profile("trunkline", str(owner.id), owner),
    )
    if reason == "other-owner":
        visitor = await a_user("visitor")
        app.dependency_overrides[current_user] = lambda: visitor
    if reason == "signed-out":
        del app.dependency_overrides[current_user]
    identifier = uuid7() if reason == "unknown" else thread.id
    dispatched = Mock(wraps=app.nerves.signals.dispatch)
    monkeypatch.setattr(app.nerves.signals, "dispatch", dispatched)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Octomate-Request": "1"},
    ) as client:
        response = await client.post(f"/api/threads/{identifier}/interrupt")
    assert response.status_code == status, response.text
    dispatched.assert_not_called()
