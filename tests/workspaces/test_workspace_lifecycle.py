"""Core lifecycle operations select the requesting user's volume."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from pydantic_ai import AgentRunResult
from pydantic_ai.tools import DeferredToolRequests
from pydantic_graph import GraphRunContext
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.managers.invocation import ResolvedPreferences
from octomate.reflex.nodes.awake import Awake
from octomate.reflex.nodes.react import React
from octomate.reflex.nodes.teleport import Teleport
from octomate.reflex.state import ReflexDeps, ReflexState, ResponseTarget
from octomate.reflex.suspender import TeleportRequest
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.triage import (
    AgentRouteKey,
    SummonDecision,
)
from octomate.schemas.user import UserProfile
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
    app.connect(FakeAgent(octomate=app))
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
    state.preferences = ResolvedPreferences(
        agent=None, agents=dict(app.users.defaults["agents"])
    )
    async with app.nerves.events.publish(address) as impulses:
        yield GraphRunContext(
            state=state,
            deps=ReflexDeps(
                tentacles=app.tentacles,
                thread_manager=app.threads,
                conversation_manager=app.conversations,
                action_manager=app.deferred_actions,
                users=app.users,
                invocations=app.invocations,
                gateway=app.gateway,
                workspaces=app.workspaces,
                impulses=impulses,
            ),
        )


@pytest.mark.parametrize("entry", ["summon", "teleport"])
async def test_project_preparation_uses_the_senders_volume(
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
            ),
            origin=state.target,
            agent_id="inkling",
        )
    assert isinstance(await node.run(context), React)
    project = await context.deps.workspaces.projects.get(
        state.user_profile.user_id, thread=state.thread
    )
    assert project is not None
    volume = await project.volume
    assert volume.owner_id == state.user_profile.user_id
    assert volume.id == project.volume_id
    assert (volume.path / "work.txt").read_text() == "Original"
    assert not (volume.path / ".git").exists()


async def test_a_teleport_deferral_requires_an_owned_gateway_session(
    context: GraphRunContext[ReflexState, ReflexDeps],
) -> None:
    assert context.state.target is not None
    assert context.state.target.address is not None
    session, suspender, _ = await context.deps.resources(context.state)
    assert session is not None
    suspender.teleport = TeleportRequest(
        hint="Move", tool_call_id="move", destination=context.state.target.address
    )
    result = AgentRunResult[ChannelOutput](DeferredToolRequests())

    with pytest.raises(ValueError, match="owned Gateway session"):
        await context.deps.finish(context.state, None, suspender, result)

    node = await context.deps.finish(context.state, session, suspender, result)
    assert isinstance(node, Teleport)
    assert context.state.owner_id == session.owner_id
