from dataclasses import replace

import pytest
from arcanus.materia.sqlalchemy import selectinload
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.database import async_session
from octomate.managers.conversation import ConversationManager
from octomate.managers.files import FileManager
from octomate.managers.user import UserManager
from octomate.nerve import Nerve
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.events import MessageEvent
from octomate.schemas.segments import TextSegment
from octomate.schemas.thread import Thread
from tests.support.managers import a_thread_manager
from tests.support.users import a_user


@pytest.fixture(autouse=True)
async def database(in_memory_engine: AsyncEngine) -> None:
    return


@pytest.mark.parametrize("platform_thread", [False, True])
async def test_owner_can_resolve_a_task_by_its_entry_after_reload(
    platform_thread: bool,
) -> None:
    owner = await a_user("alice", profiles={"im": "alice"})
    other = await a_user("bob", profiles={"im": "bob"})
    users = UserManager()
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=users)
    profile = await users.profile("im", "alice")
    assert profile is not None
    address = ChannelAddress("im", "group", "room", "alice", shared=True)
    [entry] = await manager.record_inbounds(
        [
            MessageEvent(
                tentacle_id="im",
                chat_type="group",
                chat_id="room",
                user_id="alice",
                message_id="entry",
                sender=profile,
                segments=[TextSegment(data={"text": "start task"})],
            )
        ]
    )
    surface = await manager.ensure(address)
    if platform_thread:
        task = await manager.ensure(
            replace(address, chat_type="thread", channel_thread_id="opener"),
            owner_id=owner.id,
            entry_message_id=entry.id,
        )
        await manager.record_outbound(
            address,
            agent_tentacle_id="agent",
            sender=profile,
            platform_message_id="opener",
            segments=[TextSegment(data={"text": "Work here"})],
        )
    else:
        task = await manager.open_sub_thread(
            surface,
            owner_id=owner.id,
            entry_message_id=entry.id,
        )

    restarted = a_thread_manager(
        files=FileManager(), nerve=Nerve(), users=UserManager()
    )
    assert await restarted.get(task.id, user_id=owner.id) is not None
    assert await restarted.get(task.id, user_id=other.id) is None
    if platform_thread:
        assert task.id in {
            row.id for row in await restarted.list_threads(user_id=owner.id)
        }
        assert task.id not in {
            row.id for row in await restarted.list_threads(user_id=other.id)
        }
    quoted = await restarted.quoted_task(surface, "entry", owner.id)
    assert quoted is not None
    assert quoted.id == task.id
    assert quoted.entry_message_id == entry.id
    async with async_session() as session:
        loaded = await session.get(
            Thread,
            task.id,
            options=[selectinload(Thread["entry_message"]).noload("*")],
        )
        assert loaded is not None
        message = await loaded.entry_message
        assert message is not None
        assert message.id == entry.id
        assert message.message_text == "start task"
        main = await session.get(
            Thread,
            surface.id,
            options=[selectinload(Thread["entry_message"])],
        )
        assert main is not None
        assert await main.entry_message is None
    assert await restarted.quoted_task(surface, "entry", other.id) is None
    assert await restarted.quoted_task(surface, "unknown", owner.id) is None
    if platform_thread:
        quoted = await restarted.quoted_task(surface, "opener", owner.id)
        assert quoted is not None
        assert quoted.id == task.id

    # Platform IDs are local to a chat and channel, not global task handles.
    for other_address in (
        replace(address, chat_id="another-room"),
        replace(address, channel_tentacle_id="another-channel"),
    ):
        unrelated = await restarted.ensure(other_address)
        assert await restarted.quoted_task(unrelated, "entry", owner.id) is None
        assert await restarted.quoted_task(unrelated, "opener", owner.id) is None


async def test_quoted_answer_resolves_original_task_not_a_fork() -> None:
    owner = await a_user("alice", profiles={"im": "alice"})
    other = await a_user("bob")
    users = UserManager()
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=users)
    profile = await users.profile("im", "alice")
    assert profile is not None
    surface = await manager.ensure(ChannelAddress("im", "group", "room", "alice"))
    task = await manager.open_sub_thread(surface, owner_id=owner.id)
    conversations = ConversationManager()
    conversation = await conversations.ensure(task.id, agent_tentacle_id="agent")
    run = await conversations.record_agent_run(
        conversation,
        str(uuid7()),
        [
            ModelRequest(parts=[UserPromptPart("request")]),
            ModelResponse(parts=[TextPart("public answer")]),
        ],
    )
    assert run is not None
    answer = await manager.record_outbound(
        surface,
        agent_tentacle_id="agent",
        sender=profile,
        platform_message_id="answer",
        segments=[TextSegment(data={"text": "public answer"})],
    )
    await manager.bind_assistant_replies([answer.id], run_id=run.id)
    fork = await manager.open_sub_thread(surface, owner_id=owner.id)
    target = await conversations.ensure(fork.id, agent_tentacle_id="agent")
    await conversations.fork(conversation, target)

    quoted = await manager.quoted_task(surface, "answer", owner.id)
    assert quoted is not None
    assert quoted.id == task.id
    assert await manager.quoted_task(surface, "answer", other.id) is None


async def test_existing_task_cannot_be_reassigned_to_a_new_entry() -> None:
    owner = await a_user("alice", profiles={"im": "alice"})
    users = UserManager()
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=users)
    profile = await users.profile("im", "alice")
    assert profile is not None
    entries = [
        (
            await manager.record_inbounds(
                [
                    MessageEvent(
                        tentacle_id="im",
                        chat_type="group",
                        chat_id="room",
                        user_id="alice",
                        message_id=message_id,
                        sender=profile,
                    )
                ]
            )
        )[0]
        for message_id in ("first", "second")
    ]
    address = ChannelAddress("im", "thread", "room", "alice", "opener")
    task = await manager.ensure(
        address, owner_id=owner.id, entry_message_id=entries[0].id
    )
    repeated = await manager.ensure(
        address, owner_id=owner.id, entry_message_id=entries[0].id
    )
    assert repeated.id == task.id
    with pytest.raises(ValueError, match="different entry"):
        await manager.ensure(address, owner_id=owner.id, entry_message_id=entries[1].id)
    saved = await manager.get(task.id, with_messages=False)
    assert saved is not None
    assert saved.entry_message_id == entries[0].id
