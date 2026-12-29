"""Shared dependencies and pagination queries for the FastAPI routers."""

from dataclasses import replace
from typing import Annotated, Any

from fastapi import Depends, HTTPException
from pydantic import UUID7, Field

from octomate.auth import current_user
from octomate.dependencies import (
    agent_tentacles,
    channel_tentacles,
    conversation_manager,
    deferred_action_manager,
    file_manager,
    gateway_manager,
    invocation_manager,
    project_manager,
    thread_manager,
    user_manager,
)
from octomate.dependencies import nerves as nervous_system
from octomate.managers.conversation import ConversationManager
from octomate.managers.deferred import DeferredActionManager
from octomate.managers.files import FileManager
from octomate.managers.gateway import GatewayManager, OctomateSession
from octomate.managers.invocation import InvocationManager
from octomate.managers.project import ProjectManager
from octomate.managers.thread import ThreadManager
from octomate.managers.user import UserManager
from octomate.nerve import Nerves
from octomate.schemas.pagination import DEFAULT_MESSAGE_PAGE_SIZE, PagedCriteria
from octomate.schemas.thread import Thread
from octomate.schemas.user import User, UserProfile
from octomate.tentacles.agent import AgentTentacle
from octomate.tentacles.channel import ChannelTentacle
from octomate.tentacles.fastapi.base import FastapiTentacle


class MessageQuery[T](PagedCriteria[T]):
    limit: int = Field(default=DEFAULT_MESSAGE_PAGE_SIZE, ge=1, le=500)


async def accessible_thread(
    thread_id: UUID7,
    threads: Annotated[ThreadManager, Depends(thread_manager)],
    user: Annotated[User, Depends(current_user)],
) -> Thread:
    thread = await threads.get(thread_id, with_messages=False, user_id=user.id)
    if thread is None:
        raise HTTPException(status_code=404, detail=f"no thread {thread_id}")
    return thread


async def controlled_thread(
    thread_id: UUID7,
    threads: Annotated[ThreadManager, Depends(thread_manager)],
    user: Annotated[User, Depends(current_user)],
) -> Thread:
    thread = await accessible_thread(thread_id, threads, user)
    if thread.owner_id is None or thread.owner_id != user.id:
        raise HTTPException(403, "Only the thread owner may control this task")
    return thread


async def accessible_conversation_id(
    conversation_id: UUID7,
    thread: Annotated[Thread, Depends(controlled_thread)],
    conversations: Annotated[ConversationManager, Depends(conversation_manager)],
) -> UUID7:
    if await conversations.thread_id(conversation_id) != thread.id:
        raise HTTPException(status_code=404, detail="no conversation in this thread")
    return conversation_id


async def thread_gateway(
    thread: Annotated[Thread, Depends(controlled_thread)],
    user: Annotated[User, Depends(current_user)],
    agents: Annotated[dict[str, AgentTentacle[Any, Any]], Depends(agent_tentacles)],
    channels: Annotated[
        dict[str, ChannelTentacle[Any, Any]], Depends(channel_tentacles)
    ],
    actions: Annotated[DeferredActionManager, Depends(deferred_action_manager)],
    files: Annotated[FileManager, Depends(file_manager)],
    gateway: Annotated[GatewayManager, Depends(gateway_manager)],
    invocations: Annotated[InvocationManager, Depends(invocation_manager)],
    projects: Annotated[ProjectManager, Depends(project_manager)],
    threads: Annotated[ThreadManager, Depends(thread_manager)],
    users: Annotated[UserManager, Depends(user_manager)],
    nerves: Annotated[Nerves, Depends(nervous_system)],
) -> OctomateSession:
    agent_id = thread.active_agent_tentacle_id
    if agent_id is None:
        raise HTTPException(409, "This thread has no active agent.")
    if any(gateway.get(c.id) is not None for c in thread.conversations):
        raise HTTPException(409, "Wait for the active turn to finish.")
    if await actions.for_thread(thread.id):
        raise HTTPException(409, "Resolve the pending questions or approvals first.")
    native = thread.kind == "native_thread"
    channel = channels.get(thread.channel_tentacle_id)
    if not native and (channel is None or agent_id not in agents):
        raise HTTPException(409, "The source channel or agent is not connected.")
    match channel:
        case FastapiTentacle():
            profile = await users.link_verified_profile(channel.id, str(user.id), user)
        case None:
            profile = UserProfile(
                channel_tentacle_id=thread.channel_tentacle_id,
                channel_user_id=str(user.id),
                user_id=user.id,
                name=user.name,
            )
        case _:
            for candidate in user.profiles:
                profile: UserProfile = candidate
                if profile.channel_tentacle_id == channel.id:
                    break
            else:
                raise HTTPException(
                    403, "Link your account on the source channel first."
                )
    address = thread.key.address(profile.channel_user_id)
    preferences = await invocations.prepare(user.id, agents, {})
    return OctomateSession(
        channel_routes=gateway.available_routes(channels, agents, preferences),
        preferences=preferences,
        nerves=nerves,
        current_agent_id=agent_id,
        channels=channels,
        agents=agents,
        files=files,
        invocations=invocations,
        projects=projects,
        threads=threads,
        users=users,
        user_profile=profile,
        thread_id=thread.id,
        native=native,
        # A thread's row does not say who can read it, so its channel reads that
        # off the address. A native session has no channel and nobody else in it.
        conversation_address=replace(
            address, shared=channel is not None and channel.is_shared(address)
        ),
    )
