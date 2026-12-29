"""Prepared resources for tests that call a tentacle without the core graph."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import UUID7
from uuid_utils.compat import uuid7

from octomate.config.habitat import NativeHabitatConfig
from octomate.database import async_session
from octomate.habitat import NativeHabitat
from octomate.habitat.base import Habitat
from octomate.managers.invocation import Invocation
from octomate.managers.workspaces import WorkspaceManager
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.thread import Thread
from octomate.schemas.volumes import Volume
from octomate.schemas.volumes.storage import HostDirectory
from octomate.schemas.workspaces import Workspace, WorkspaceVolumes
from octomate.tentacles.agent import AgentTentacle


async def prepare_mounts(habitat: Habitat, *volumes: Volume) -> None:
    """Record mounted paths when a test replaces runtime preparation."""
    for volume in volumes:
        path = PurePosixPath(habitat.path(volume))
        if volume.is_profile:
            habitat.mounts["home"] = path
        elif volume.usage == "environments":
            habitat.mounts["environments"] = path
        else:
            habitat.mounts["working"][volume.id] = path


def a_native_invocation(conversation: Conversation, cwd: Path) -> Invocation:
    """Describe native resources for a direct operation without opening storage."""
    return Invocation(
        id=uuid7(),
        conversation=conversation,
        workspace=Workspace(
            WorkspaceVolumes(
                thread_id=conversation.thread_id,
                volume=Volume(storage=HostDirectory(cwd), ephemeral=True),
            ),
            NativeHabitat(mode="native", config=NativeHabitatConfig()),
        ),
    )


@asynccontextmanager
async def invocation_for(
    agent: AgentTentacle[Any, Any],
    *,
    conversation_address: ChannelAddress,
    thread_id: UUID7,
    conversation_id: UUID7 | None = None,
    conversation: Conversation | None = None,
    owner_id: UUID7 | None = None,
    model: str | None = None,
    effort: str | None = None,
) -> AsyncGenerator[Invocation]:
    if agent.id not in agent.octomate.tentacles:
        agent.octomate.connect(agent)
    if conversation is None:
        conversation = await agent.resolve_conversation(
            thread_id,
            conversation_address=conversation_address,
            conversation_id=conversation_id,
        )
    thread = (
        await agent.deps.threads.get(thread_id, with_messages=False)
        if owner_id is not None
        else None
    )
    if thread is None:
        thread = Thread(
            id=thread_id,
            kind=conversation_address.chat_type,
            chat_type=conversation_address.chat_type,
            chat_id=str(thread_id),
            channel_tentacle_id=conversation_address.channel_tentacle_id,
        )
        if owner_id is not None:
            async with async_session() as database:
                database.add(thread)
                await database.commit()
    async with agent.deps.invocations.invoke(
        agent,
        model=model,
        effort=effort,
        preferences=await agent.octomate.invocations.resolve(agent, owner_id),
        thread=thread,
        conversation=conversation,
        owner_id=owner_id,
    ) as invocation:
        yield invocation


async def volume_for(
    workspaces: WorkspaceManager, thread_id: UUID7, owner_id: UUID7
) -> Volume:
    async with async_session() as session:
        thread = await session.get(Thread, thread_id)
        assert thread is not None
        project = await workspaces.projects.get(owner_id, thread=thread)
    if project is not None:
        return await workspaces.volumes.resolve(await project.volume)
    return await workspaces.volumes.tree(owner_id, thread_id)
