"""Prepared resources for tests that call a tentacle without the core graph."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from pydantic import UUID7
from uuid_utils.compat import uuid7

from octomate.config.habitat import NativeHabitatConfig
from octomate.database import async_session
from octomate.habitat import NativeHabitat
from octomate.managers.habitat import Invocation
from octomate.managers.workspaces import WorkspaceManager
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.thread import Thread
from octomate.schemas.volumes import GitVolume, Volume
from octomate.schemas.volumes.storage import HostDirectory
from octomate.schemas.workspaces import Workspace
from octomate.tentacles.agent import AgentTentacle


def a_native_invocation(conversation: Conversation, cwd: Path) -> Invocation:
    """Describe native resources for a direct operation without opening storage."""
    return Invocation(
        id=uuid7(),
        conversation=conversation,
        habitat=NativeHabitat(config=NativeHabitatConfig()),
        workspace=Workspace(
            thread_id=conversation.thread_id,
            volume=Volume(storage=HostDirectory(cwd), ephemeral=True),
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
) -> AsyncGenerator[Invocation]:
    if conversation is None:
        conversation = await agent.resolve_conversation(
            thread_id,
            conversation_address=conversation_address,
            conversation_id=conversation_id,
        )
    thread = (
        await agent.threads.get(thread_id, with_messages=False)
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
    async with agent.inhabit(
        thread=thread,
        conversation=conversation,
        owner_id=owner_id,
    ) as invocation:
        yield invocation


async def volume_for(
    workspaces: WorkspaceManager, thread_id: UUID7, owner_id: UUID7
) -> GitVolume:
    async with async_session() as session:
        thread = await session.get(Thread, thread_id)
        assert thread is not None
        project = await workspaces.projects.get(owner_id, thread=thread)
    volume = await workspaces.volumes.find(
        owner_id, thread_id, project.id if project else None
    )
    assert volume is not None
    return volume
