"""Core lifecycle operations select the requesting user's volume."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pydantic_ai import AgentRunResult
from pydantic_ai.tools import DeferredToolRequests
from pydantic_graph import End, GraphRunContext
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.database import async_session
from octomate.reflex.nodes.awake import Awake
from octomate.reflex.nodes.react import React
from octomate.reflex.nodes.teleport import Teleport
from octomate.reflex.state import ReflexDeps, ReflexResult, ReflexState, ResponseTarget
from octomate.reflex.suspender import TeleportRequest
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.triage import (
    AgentRouteKey,
    SummonDecision,
)
from octomate.schemas.user import UserProfile
from octomate.schemas.volumes import GitVolume
from octomate.signals import SummonSignal
from octomate.tentacles.channel import ChannelOutput
from tests.support.agents import FakeAgent
from tests.support.channels import FakeChannelTentacle
from tests.support.managers import a_project, a_registry
from tests.support.users import a_user


@pytest.fixture
async def context(
    in_memory_engine: AsyncEngine, tmp_path: Path
) -> AsyncIterator[GraphRunContext[ReflexState, ReflexDeps]]:
    app = Octomate()
    app.connect(FakeAgent(workspaces=app.workspaces))
    app.connect(FakeChannelTentacle(octomate=app))
    owner = await a_user("alice")
    root = tmp_path / "project"
    root.mkdir()
    (root / "work.txt").write_text("Original")
    app.workspaces.projects = await a_registry(
        a_project(root, name="demo", owner_id=owner.id)
    )
    address = ChannelAddress("im", "thread", "shared", "alice", "topic", shared=True)
    target = ResponseTarget(channel_id="im", address=address)
    state = ReflexState(
        thread=await app.threads.ensure(address, owner_id=owner.id),
        user_profile=UserProfile(
            channel_tentacle_id="im", channel_user_id="alice", user_id=owner.id
        ),
        source_target=target,
        target=target,
        selection=AgentRouteKey("inkling", "test"),
        decision=SummonDecision(
            agent_id="inkling", model="test", reason="Work", hint="", brief=""
        ),
    )
    async with app.nerves.events.publish(address) as impulses:
        yield GraphRunContext(
            state=state,
            deps=ReflexDeps(
                channels=app.channels,
                agents=app.agents,
                thread_manager=app.threads,
                conversation_manager=app.conversations,
                action_manager=app.deferred_actions,
                gateway=app.gateway,
                workspaces=app.workspaces,
                impulses=impulses,
            ),
        )


@pytest.mark.parametrize("entry", ["summon", "teleport"])
async def test_project_preparation_uses_the_sender_and_starting_ref(
    context: GraphRunContext[ReflexState, ReflexDeps], entry: str
) -> None:
    state = context.state
    assert state.target is not None
    assert state.target.address is not None
    assert state.decision is not None
    assert state.thread is not None
    assert state.user_profile.user_id is not None
    if entry == "summon":
        node = Awake(
            SummonSignal(
                decision=state.decision,
                destination=state.target.address,
                agent_id="inkling",
                user_profile=state.user_profile,
                owner_id=state.user_profile.user_id,
                project="demo",
                ref="HEAD",
            )
        )
    else:
        state.owner_id = state.user_profile.user_id
        node = Teleport(
            request=TeleportRequest(
                hint="Move",
                tool_call_id=None,
                destination=state.target.address,
                new_thread=False,
                project="demo",
                ref="HEAD",
            ),
            origin=state.target,
            agent_id="inkling",
        )
    assert isinstance(await node.run(context), React)
    async with async_session() as session:
        [volume] = await session.list(
            GitVolume, expressions=[GitVolume["usage"] == "tree"]
        )
    assert volume.owner_id == state.user_profile.user_id
    assert volume.thread_id == state.thread.id
    assert volume.project_id == state.thread.project_id
    assert volume.base_ref == "HEAD"
    volume = await context.deps.workspaces.volumes.resolve(volume)
    mirror = await volume.mirror
    assert mirror is not None
    assert mirror.id == volume.mirror_id
    assert mirror.usage == "mirror"
    assert mirror.owner_id is None
    assert (volume.path / "work.txt").read_text() == "Original"


async def test_a_teleport_deferral_requires_an_owned_gateway_session(
    context: GraphRunContext[ReflexState, ReflexDeps],
) -> None:
    assert context.state.target is not None
    assert context.state.target.address is not None
    session, suspender, _ = await context.deps.runtime.resources(context)
    assert session is not None
    suspender.teleport = TeleportRequest(
        hint="Move", tool_call_id="move", destination=context.state.target.address
    )
    result = AgentRunResult[ChannelOutput](DeferredToolRequests())

    with pytest.raises(ValueError, match="owned Gateway session"):
        await context.deps.runtime.finish(context, None, suspender, result)

    node = await context.deps.runtime.finish(context, session, suspender, result)
    assert isinstance(node, Teleport)
    assert context.state.owner_id == session.owner_id


@pytest.mark.parametrize("registered", [False, True])
@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled"])
async def test_react_saves_only_a_registered_senders_failed_turn(
    context: GraphRunContext[ReflexState, ReflexDeps],
    registered: bool,
    outcome: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert context.state.target is not None
    if not registered:
        context.state.user_profile = UserProfile(channel_user_id="visitor")
    error = (
        asyncio.CancelledError()
        if outcome == "cancelled"
        else RuntimeError("run failed")
        if outcome == "failed"
        else None
    )
    react = React()
    monkeypatch.setattr(
        react,
        "react",
        AsyncMock(
            return_value=End(ReflexResult(decision=None, target=context.state.target)),
            side_effect=error,
        ),
    )
    save = AsyncMock()
    monkeypatch.setattr(context.deps.workspaces, "save", save)
    if error is not None:
        with pytest.raises(type(error)):
            await react.run(context)
    else:
        await react.run(context)
    if registered and outcome == "failed":
        save.assert_awaited_once_with(
            context.state.thread, context.state.user_profile.user_id
        )
    else:
        save.assert_not_awaited()


@pytest.mark.parametrize("operation", ["dismiss", "teleport"])
async def test_workspace_operations_leave_the_other_senders_tree_untouched(
    context: GraphRunContext[ReflexState, ReflexDeps],
    operation: str,
) -> None:
    state, deps = context.state, context.deps
    assert state.thread is not None
    assert state.user_profile.user_id is not None
    project = await deps.workspaces.projects.get(
        state.user_profile.user_id, name="demo"
    )
    assert project is not None
    additional = a_project(
        project.root.parent / "additional", owner_id=state.user_profile.user_id
    )
    additional.root.mkdir()
    await a_registry(additional)
    state.thread = await deps.thread_manager.bind(
        state.thread.id, project, additional_projects=[additional]
    )
    own = await deps.workspaces.resolve(
        state.thread.id,
        project,
        state.user_profile.user_id,
        additional_projects=[additional],
    )
    other_user = await a_user("bob")
    other_project = a_project(project.root.parent / "other", owner_id=other_user.id)
    other_project.root.mkdir()
    await a_registry(other_project)
    other = await deps.workspaces.resolve(state.thread.id, other_project, other_user.id)
    await deps.workspaces.prepare(own)
    await deps.workspaces.prepare(other)
    (own.path / "work.txt").write_text("Alice's unfinished work")
    (own.additional_checkouts[0].path / "other.txt").write_text("More unfinished work")
    (other.path / "work.txt").write_text("Bob's unfinished work")
    if operation == "dismiss":
        session, suspender, _ = await deps.runtime.resources(context)
        assert session is not None
        session.dismissing = True
        await deps.runtime.finish(
            context, session, suspender, AgentRunResult[ChannelOutput]("Done")
        )
        assert not own.path.exists()
        assert not own.additional_checkouts[0].path.exists()
    else:
        assert state.target is not None
        assert state.target.address is not None
        state.owner_id = state.user_profile.user_id
        node = Teleport(
            request=TeleportRequest(
                hint="Move",
                tool_call_id=None,
                destination=replace(
                    state.target.address, chat_type="group", channel_thread_id=None
                ),
            ),
            origin=state.target,
            agent_id="inkling",
        )
        assert isinstance(await node.run(context), End)
        assert state.thread.id != own.thread_id
        carried = await deps.workspaces.volumes.find(
            state.user_profile.user_id, state.thread.id, project.id
        )
        assert carried is not None
        assert (carried.path / "work.txt").read_text() == "Alice's unfinished work"
        assert [project.id for project in await state.thread.additional_projects] == [
            additional.id
        ]
        extra = await deps.workspaces.volumes.find(
            state.user_profile.user_id, state.thread.id, additional.id
        )
        assert extra is not None
        assert (extra.path / "other.txt").read_text() == "More unfinished work"
        assert (
            await deps.workspaces.volumes.find(
                other_user.id, state.thread.id, project.id
            )
            is None
        )
    assert (other.path / "work.txt").read_text() == "Bob's unfinished work"
    assert (
        await deps.workspaces.volumes.find(
            state.user_profile.user_id, own.thread_id, project.id
        )
        is not None
    )
