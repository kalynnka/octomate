"""Runtime-specific requirements for forking a conversation."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.test import TestModel
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.schemas.events import MessageEvent
from octomate.schemas.thread import ThreadKey
from octomate.schemas.user import UserProfile
from octomate.tentacles.agent import AgentInk
from tentacles.inkling import InklingTentacle
from tests.support.agents import inkling_config
from tests.support.managers import a_conversation_manager, a_project, a_registry
from tests.support.users import a_user


async def test_fork_refuses_another_owners_destination(
    in_memory_engine: AsyncEngine,
) -> None:
    app = Octomate()
    agent = InklingTentacle(
        "inkling",
        app,
        config=inkling_config("test"),
        models={"test": TestModel()},
        deps=app.managers,
    )
    app.connect(agent)
    owner = await a_user("alice", profiles={"trunkline": "alice"})
    other = await a_user("bob")
    sender = UserProfile(channel_user_id="alice", user_id=owner.id)
    key = ThreadKey(
        channel_tentacle_id="trunkline", chat_type="thread", chat_id="source"
    )
    source_thread = await app.threads.ensure(key, owner_id=owner.id)
    await app.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id=key.channel_tentacle_id,
                chat_type=key.chat_type,
                chat_id=key.chat_id,
                user_id=sender.channel_user_id,
                sender=sender,
            )
        ]
    )
    source = await app.conversations.ensure(
        source_thread.id, agent_tentacle_id=agent.id
    )
    destination = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id="trunkline", chat_type="thread", chat_id="destination"
        ),
        owner_id=other.id,
    )
    with pytest.raises(PermissionError, match="Only the thread owner"):
        await app.threads.fork(
            agent,
            source,
            destination.key,
            sender=sender,
            conversations=app.conversations,
            workspaces=app.workspaces,
            invocations=app.invocations,
            prepared=await app.invocations.prepare(owner.id, {agent.id: agent}, {}),
        )
    assert await app.conversations.for_thread(destination.id) == []
    stored = await app.threads.get(source_thread.id)
    assert stored is not None
    assert stored.owner_id == source_thread.owner_id


@pytest.mark.parametrize("external_id", [None, "unexpected-runtime"])
@pytest.mark.parametrize("multiple", [False, True])
async def test_shared_fork_can_share_history_without_an_external_session(
    in_memory_engine: AsyncEngine,
    external_id: str | None,
    tmp_path: Path,
    multiple: bool,
) -> None:
    app = Octomate()
    agent = InklingTentacle(
        "inkling",
        app,
        config=inkling_config("test"),
        models={"test": TestModel()},
        deps=app.managers,
    )
    app.connect(agent)
    owner = await a_user(profiles={"trunkline": "owner"})
    sender = UserProfile(channel_user_id="owner", user_id=owner.id)
    key = ThreadKey(
        channel_tentacle_id="trunkline",
        chat_type="thread",
        chat_id="owner",
        channel_thread_id="source",
    )
    projects = (
        [
            a_project(tmp_path / name, owner_id=owner.id)
            for name in ("primary", "additional")
        ]
        if multiple
        else []
    )
    for project in projects:
        project.root.mkdir()
    app.workspaces.projects = await a_registry(*projects)
    source_thread = await app.threads.ensure(
        key,
        project=projects[0] if projects else None,
        additional_projects=projects[1:],
        owner_id=owner.id,
    )
    if projects:
        async with app.workspaces.open(
            source_thread.id, projects[0], owner.id, additional_projects=projects[1:]
        ) as workspace:
            for project, tree in zip(
                projects, [workspace.volume, *workspace.additional_volumes], strict=True
            ):
                (tree.path / "work.txt").write_text(project.name)
    await app.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id=key.channel_tentacle_id,
                chat_type=key.chat_type,
                chat_id=key.chat_id,
                channel_thread_id=key.channel_thread_id,
                user_id=sender.channel_user_id,
                sender=sender,
            )
        ]
    )
    source = await app.conversations.ensure(
        source_thread.id, agent_tentacle_id=agent.id, model="test"
    )
    await app.conversations.record_agent_run(
        source,
        run_id=str(uuid7()),
        messages=[ModelResponse(parts=[TextPart("Original answer")])],
    )

    assert isinstance(agent.ink, AgentInk)
    assert agent.supports_session_fork
    if external_id is not None:
        await app.conversations.set_external_id(source, external_id)
        with pytest.raises(ValueError, match="cannot have an external session id"):
            await app.threads.fork(
                agent,
                source,
                ThreadKey(
                    channel_tentacle_id="trunkline",
                    chat_type="thread",
                    chat_id="owner",
                    channel_thread_id="destination",
                ),
                sender=sender,
                conversations=app.conversations,
                workspaces=app.workspaces,
                invocations=app.invocations,
                prepared=await app.invocations.prepare(owner.id, {agent.id: agent}, {}),
            )
        return

    target_thread = await app.threads.fork(
        agent,
        source,
        ThreadKey(
            channel_tentacle_id="trunkline",
            chat_type="thread",
            chat_id="owner",
            channel_thread_id="destination",
        ),
        sender=sender,
        conversations=app.conversations,
        workspaces=app.workspaces,
        invocations=app.invocations,
        prepared=await app.invocations.prepare(owner.id, {agent.id: agent}, {}),
    )

    source = await app.conversations.get(source.id)
    target = await app.conversations.ensure(
        target_thread.id, agent_tentacle_id=agent.id
    )
    assert source.external_id is target.external_id is None
    assert (await a_conversation_manager().history(source.id))[0].id == (
        await a_conversation_manager().history(target.id)
    )[0].id
    assert target_thread.active_model == target.model == source.model == "test"
    assert target_thread.owner_id == owner.id
    assert [project.id for project in await target_thread.additional_projects] == [
        project.id for project in projects[1:]
    ]
    for project in projects:
        carried = await project.volume
        assert carried is not None
        assert (carried.path / "work.txt").read_text() == project.name
