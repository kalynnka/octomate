from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from arcanus.materia.sqlalchemy import selectinload
from pydantic import ValidationError
from pydantic_ai.messages import ModelRequest as RawModelRequest
from pydantic_ai.messages import ModelResponse as RawModelResponse
from pydantic_ai.messages import TextPart, UserPromptPart
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.database import async_session
from octomate.managers import UserManager
from octomate.managers.files import FileManager
from octomate.managers.thread import history_match_query
from octomate.nerve import Nerve
from octomate.schemas.conversation import ChannelAddress, ChatType
from octomate.schemas.events import MessageEvent
from octomate.schemas.files import File, InlineAttachment
from octomate.schemas.segments import FileData, FileSegment, StoredFileData, TextSegment
from octomate.schemas.thread import (
    ATTRIBUTABLE_KINDS,
    MessageBinding,
    Thread,
    ThreadCursor,
    ThreadKey,
    ThreadMessage,
    ThreadMessageFTS,
    ThreadQuery,
)
from octomate.schemas.user import UserProfile
from tests.support.managers import (
    a_conversation_manager,
    a_loaded_thread,
    a_thread_manager,
)
from tests.support.users import a_user


@pytest.fixture(autouse=True)
async def _db(in_memory_engine: AsyncEngine) -> None:
    return


def address(user_id: str = "alice") -> ChannelAddress:
    return ChannelAddress(
        channel_tentacle_id="slack",
        chat_type="thread",
        chat_id="C123",
        user_id=user_id,
        channel_thread_id="1710000000.000001",
    )


def event(message_id: str, user_id: str, text: str) -> MessageEvent:
    return MessageEvent(
        tentacle_id="slack",
        message_id=message_id,
        channel_thread_id="1710000000.000001",
        timestamp=1710000000.0,
        user_id=user_id,
        chat_id="C123",
        chat_type="thread",
        sender=UserProfile(channel_user_id=user_id, name=user_id.title()),
        segments=[TextSegment(data={"text": text})],
        raw=text,
    )


async def test_ensure_thread_ignores_sender_user_id() -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())

    alice_thread = await manager.ensure(address("alice"))
    bob_thread = await manager.ensure(address("bob"))
    await manager.record_inbounds([event("m1", "alice", "alpha")])
    await manager.record_inbounds([event("m2", "bob", "beta")])

    fresh_thread = await a_loaded_thread(
        a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager()),
        address("charlie"),
    )

    assert alice_thread.id == bob_thread.id == fresh_thread.id
    assert [message.user_id for message in fresh_thread.messages] == ["alice", "bob"]


async def test_driven_thread_requires_its_owner_but_retains_participant_history() -> (
    None
):
    alice = await a_user("alice", profiles={"slack": "alice"})
    bob = await a_user("bob", profiles={"slack": "bob"})
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    [first] = await manager.record_inbounds([event("m1", "alice", "alpha")])
    unclaimed = await manager.get(first.thread_id, with_messages=False)
    assert unclaimed is not None
    assert unclaimed.owner_id is None
    shared = await manager.enter(address("bob"), owner_id=bob.id)
    [second] = await manager.record_inbounds([event("m2", "bob", "beta")])
    with pytest.raises(PermissionError, match="Only the thread owner"):
        await manager.enter(address("alice"), owner_id=alice.id)
    continued = await manager.enter(address("bob"), owner_id=bob.id)
    reloaded = await a_loaded_thread(
        a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager()),
        address("bob"),
    )

    assert (
        first.thread_id == second.thread_id == shared.id == continued.id == reloaded.id
    )
    assert reloaded.owner_id == bob.id
    assert [message.user_id for message in reloaded.messages] == ["alice", "bob"]
    assert await manager.get(shared.id, user_id=alice.id) is not None
    assert await manager.get(shared.id, user_id=bob.id) is not None


async def test_group_admission_keeps_the_main_ledger_for_each_caller() -> None:
    alice, bob = await a_user("alice"), await a_user("bob")
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    room = ChannelAddress(
        channel_tentacle_id="slack", chat_type="group", chat_id="room", user_id="alice"
    )
    first = await manager.enter(room, owner_id=alice.id)
    second = await manager.enter(replace(room, user_id="bob"), owner_id=bob.id)

    assert first.id == second.id
    assert first.parent_thread_id is None
    assert second.parent_thread_id is None


@pytest.mark.parametrize("chat_type", ["group", "dm"])
async def test_group_titles_come_from_channel_but_subthreads_can_name(
    chat_type: ChatType,
) -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    await a_user("alice", profiles={"slack": "alice"})
    opening = event("group-message", "alice", "An opening line")
    opening.chat_type = chat_type
    opening.channel_thread_id = None
    [message] = await manager.record_inbounds([opening])
    group = await manager.get(message.thread_id)
    assert group is not None
    assert group.title is None
    group = await manager.ensure(group.key, title="Our group")
    await manager.rename(group, "Generated title")
    await manager.ensure(group.key)
    saved = await manager.get(group.id)
    assert saved is not None
    assert saved.title == "Our group"
    await manager.ensure(group.key, title="Renamed group")
    saved = await manager.get(group.id)
    assert saved is not None
    assert saved.title == "Renamed group"
    child = await manager.open_sub_thread(group)
    await manager.rename(child, "Agent work")
    saved_child = await manager.get(child.id)
    assert saved_child is not None
    assert saved_child.title == "Agent work"


async def test_concurrent_first_sightings_of_one_key_insert_once() -> None:
    """The bug this manager was missing a guard for: two coroutines that miss
    together both insert, and the loser trips the threads UNIQUE constraint —
    which escapes into `follow`'s handler and strands the rest of the session.
    A session's follow task preparing while a hook pokes it does exactly this,
    and so do two people replying at once in a chat with no thread row yet."""
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    key = ThreadKey(
        channel_tentacle_id="slack",
        chat_type="thread",
        chat_id="C123",
        channel_thread_id="1.5",
    )

    threads = await asyncio.gather(*(manager.ensure(key) for _ in range(4)))

    assert len({thread.id for thread in threads}) == 1
    async with async_session() as session:
        assert await session.count(Thread) == 1


async def test_ensure_locks_only_the_matching_thread() -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    key = ThreadKey.model_validate(address())
    other_key = ThreadKey(
        channel_tentacle_id="slack",
        chat_type="thread",
        chat_id="C123",
        channel_thread_id="other",
    )

    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        async with manager.lock(key):
            duplicate = tasks.create_task(manager.ensure(address("bob")))
            await asyncio.sleep(0)
            other = await manager.ensure(other_key)
            assert not duplicate.done()
        assert (await duplicate).id != other.id


async def test_a_re_delivered_message_is_recorded_once() -> None:
    """A platform re-sends when it misses an ack, and the second send is the same
    message. Recording is idempotent: asking again is answered with the row that
    already exists, not with a second one."""
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    thread = await manager.ensure(address())
    [first] = await manager.record_inbounds([event("m1", "alice", "hello")])

    [again] = await manager.record_inbounds([event("m1", "alice", "hello")])

    assert again.id == first.id
    loaded = await manager.get(thread.id)
    assert loaded is not None
    assert [message.id for message in loaded.messages] == [first.id]


async def test_inbound_commits_follow_message_ids_within_each_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = a_thread_manager(nerve=Nerve(), users=UserManager())
    store = manager.store_messages
    allocated = asyncio.Event()
    release = asyncio.Event()
    committed: list[str | None] = []

    async def pause_first(
        messages: list[ThreadMessage],
        thread: Thread,
        *,
        quiet: bool = False,
        historical: bool = False,
    ) -> None:
        if messages[0].platform_message_id == "first":
            allocated.set()
            await release.wait()
        await store(messages, thread, quiet=quiet, historical=historical)
        committed.extend(message.platform_message_id for message in messages)

    monkeypatch.setattr(manager, "store_messages", pause_first)
    other = event("other", "alice", "independent")
    other.channel_thread_id = "another-thread"
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(
            manager.record_inbounds([event("first", "bob", "B111")])
        )
        await allocated.wait()
        second = tasks.create_task(
            manager.record_inbounds([event("second", "alice", "A222")])
        )
        await manager.record_inbounds([other])
        assert not second.done()
        release.set()

    assert committed == ["other", "first", "second"]
    assert first.result()[0].id < second.result()[0].id


async def test_concurrent_inbound_redeliveries_share_one_row() -> None:
    manager = a_thread_manager(nerve=Nerve(), users=UserManager())
    async with asyncio.TaskGroup() as tasks:
        deliveries = [
            tasks.create_task(manager.record_inbounds([event("m1", "alice", "hello")]))
            for _ in range(2)
        ]
    assert len({delivery.result()[0].id for delivery in deliveries}) == 1


@pytest.mark.parametrize("override_time", [None, datetime(2026, 1, 1, tzinfo=UTC)])
async def test_inbound_batch_preserves_order_and_reuses_deliveries(
    override_time: datetime | None,
) -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    [existing] = await manager.record_inbounds([event("old", "alice", "original")])
    inputs = [
        event("new-1", "alice", "first"),
        event("old", "alice", "redelivery"),
        event("new-2", "alice", "second"),
        event("new-1", "alice", "duplicate in batch"),
        event("", "alice", "unnamed first"),
        event("", "alice", "unnamed second"),
    ]
    messages = await manager.record_inbounds(inputs, happened_at=override_time)
    assert [message.platform_message_id for message in messages] == [
        "new-1",
        "old",
        "new-2",
        "new-1",
        None,
        None,
    ]
    assert messages[1].id == existing.id
    assert messages[3].id == messages[0].id
    assert messages[1].message_text == "original"
    assert messages[3].message_text == "first"
    assert messages[0].id < messages[2].id < messages[4].id < messages[5].id
    assert all(
        message.happened_at
        == (override_time or datetime.fromtimestamp(inputs[index].timestamp, UTC))
        for index, message in enumerate(messages)
        if index != 1
    )
    assert all(
        item.sender.id == messages[index].sender_id for index, item in enumerate(inputs)
    )
    thread = await manager.get(existing.thread_id)
    assert thread is not None
    assert len(thread.messages) == 5
    async with async_session() as session:
        entries = await session.list(ThreadMessageFTS, limit=None)
    assert sorted(entry.message_id for entry in entries) == sorted(
        message.id for message in thread.messages
    )
    assert await manager.record_inbounds([]) == []


async def test_inbound_profiles_progress_independently_and_keep_sender_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    users = UserManager()
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=users)
    ensure_profile = users.ensure_profile
    bob_ready = asyncio.Event()

    async def observe(
        channel: str, observed: UserProfile, *, channel_user_id: str
    ) -> UserProfile:
        profile = await ensure_profile(
            channel, observed, channel_user_id=channel_user_id
        )
        if observed.channel_user_id == "bob":
            bob_ready.set()
        return profile

    monkeypatch.setattr(users, "ensure_profile", observe)
    inputs = [
        event("one", "alice", "first"),
        event("two", "bob", "second"),
        event("three", "alice", "third"),
    ]
    inputs[2].sender.name = "Updated Alice"
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        async with users.lock(("slack", "alice")):
            batch = tasks.create_task(manager.record_inbounds(inputs))
            await bob_ready.wait()
            assert not batch.done()

    messages = batch.result()
    assert [message.user_id for message in messages] == ["alice", "bob", "alice"]
    assert [message.sender_id for message in messages] == [
        item.sender.id for item in inputs
    ]
    assert messages[0].sender_id == messages[2].sender_id != messages[1].sender_id
    assert messages[0].id < messages[1].id < messages[2].id
    alice = await users.profile("slack", "alice")
    assert alice is not None
    assert alice.name == "Updated Alice"
    async with async_session() as session:
        assert await session.count(UserProfile) == 2


async def test_inbound_attachment_limit_is_per_message_even_without_a_channel() -> None:
    manager = a_thread_manager(nerve=Nerve(), users=UserManager())
    manager.files.config.max_files_per_message = 1
    first = event("one", "alice", "first")
    second = event("two", "alice", "second")
    stored = StoredFileData(file_id=uuid7())
    first.segments.extend([FileSegment(data=stored), FileSegment(data=stored)])
    second.segments.append(FileSegment(data=StoredFileData(file_id=uuid7())))
    assert len(await manager.record_inbounds([first, second])) == 2


@pytest.mark.parametrize("remote", [False, True])
async def test_inbound_batch_keeps_messages_and_skips_only_the_excess_batch(
    remote: bool,
) -> None:
    manager = a_thread_manager(nerve=Nerve(), users=UserManager())
    manager.files.config.max_files_per_message = 1
    first = event("one", "alice", "first")
    allowed = FileSegment(data=StoredFileData(file_id=uuid7()))
    first.segments.append(allowed)
    second = event("two", "alice", "second")
    second.segments.append(FileSegment(data=StoredFileData(file_id=uuid7())))
    extra = FileData(file="remote") if remote else StoredFileData(file_id=uuid7())
    second.segments.append(FileSegment(data=extra))
    one, two = await manager.record_inbounds([first, second])
    assert one.segments[-1] == allowed
    assert two.message_text == "second"
    assert two.segments == second.segments
    [text] = two.segments
    assert isinstance(text, TextSegment)
    assert "annotations" in text.data
    [notice] = text.data["annotations"].references
    assert notice.path == "2 attachments"
    assert notice.roles == ["Unimported attachment"]
    assert notice.note == "Attachment count limit exceeded."
    saved = await manager.find_message(two.thread_id, "two", "inbound")
    assert saved is not None
    assert saved.segments == two.segments


@pytest.mark.parametrize(
    ("provider", "source"), [("custom", "channel"), ("codex", "codex")]
)
async def test_native_prompt_skips_excess_attachments_without_a_tailer(
    provider: str, source: str
) -> None:
    manager = a_thread_manager(nerve=Nerve(), users=UserManager())
    manager.files.config.max_files_per_message = 1
    owner = await a_user("alice")
    sender = await manager.users.native_profile(provider, owner.username)
    assert sender is not None
    key = ThreadKey(
        channel_tentacle_id=provider, chat_type="thread", chat_id=str(uuid7())
    )
    message = await manager.record_native_prompt(
        key.address(sender.channel_user_id),
        message_id="one",
        text="keep this",
        sender=sender,
        timestamp=datetime.now(UTC),
        attachments=[
            InlineAttachment(name=name, media_type="text/plain", data=b"notes")
            for name in ("one.txt", "two.txt")
        ],
    )
    assert message.message_text == "keep this"
    [text] = message.segments
    assert isinstance(text, TextSegment)
    assert "annotations" in text.data
    assert text.data["annotations"].source == source
    [notice] = text.data["annotations"].references
    assert notice.path == "2 attachments"
    assert notice.note == "Attachment count limit exceeded."
    async with async_session() as session:
        assert await session.count(File) == 0


async def test_inbound_batch_rejects_different_ledgers_before_writing() -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    first = event("one", "alice", "first")
    second = event("two", "alice", "second")
    second.chat_id = "another-chat"
    with pytest.raises(ValueError, match="one thread"):
        await manager.record_inbounds([first, second])
    async with async_session() as session:
        assert await session.list(ThreadMessage) == []
        assert await session.list(UserProfile) == []


async def test_inbound_batch_rolls_back_all_rows_when_a_later_insert_fails(
    in_memory_engine: AsyncEngine,
) -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    thread = await manager.ensure(address())
    async with in_memory_engine.begin() as connection:
        await connection.exec_driver_sql(
            "CREATE TRIGGER reject_second BEFORE INSERT ON thread_messages "
            "WHEN NEW.platform_message_id = 'reject' "
            "BEGIN SELECT RAISE(ABORT, 'rejected second message'); END"
        )
    with pytest.raises(IntegrityError, match="rejected second message"):
        await manager.record_inbounds(
            [
                event("first", "alice", "must roll back"),
                event("reject", "alice", "rejected"),
            ]
        )
    assert await manager.find_message(thread.id, "first", "inbound") is None
    assert await manager.find_message(thread.id, "reject", "inbound") is None
    async with async_session() as session:
        assert await session.list(ThreadMessageFTS) == []
    stored = await manager.get(thread.id, with_messages=False)
    assert stored is not None
    assert stored.title == thread.title


async def test_a_message_the_platform_never_named_is_always_recorded() -> None:
    """There is nothing to recognise it by, so refusing one would drop real
    messages rather than duplicates."""
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    thread = await manager.ensure(address())

    [first] = await manager.record_inbounds([event("", "alice", "hello")])
    [second] = await manager.record_inbounds([event("", "alice", "hello")])

    assert first.id != second.id
    loaded = await manager.get(thread.id)
    assert loaded is not None
    assert len(loaded.messages) == 2


async def test_a_reply_may_share_the_id_of_the_message_it_answers() -> None:
    """A native runtime files a turn's prompt and its answer under one id — the
    pair is what its transcript names — so direction is part of the key."""
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    thread = await manager.ensure(address())

    [inbound] = await manager.record_inbounds([event("m1", "alice", "asked")])
    outbound = await manager.record_outbound(
        thread,
        agent_tentacle_id="inkling",
        segments=[TextSegment(data={"text": "answered"})],
        sender=UserProfile(channel_user_id="bot", name="Bot"),
        platform_message_id="m1",
    )

    assert outbound.platform_message_id == inbound.platform_message_id


async def test_pending_prompt_messages_and_cursor_skip_active_agent_output() -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    owner = await a_user("alice", profiles={"slack": "alice"})
    thread = await manager.enter(address(), owner_id=owner.id)
    [human_message] = await manager.record_inbounds(
        [event("m1", "alice", "human asks")]
    )
    await a_user("bob", profiles={"slack": "bob"})
    [participant_message] = await manager.record_inbounds(
        [event("observer", "bob", "do something else")]
    )
    [unlinked_message] = await manager.record_inbounds(
        [event("anonymous", "charlie", "unlinked input")]
    )
    [bot_message] = await manager.record_inbounds(
        [event("m2", "bot", "bot adds detail")],
        actor_kind="bot",
    )
    own_output = await manager.record_outbound(
        thread,
        agent_tentacle_id="inkling",
        segments=[TextSegment(data={"text": "inkling already answered"})],
        sender=UserProfile(channel_user_id="bot", name="Bot"),
    )
    other_agent_output = await manager.record_outbound(
        thread,
        agent_tentacle_id="claude",
        segments=[TextSegment(data={"text": "claude added context"})],
        sender=UserProfile(channel_user_id="bot", name="Bot"),
    )
    [trigger] = await manager.record_inbounds([event("m3", "alice", "wake now")])

    pending = await manager.pending_prompt_messages(
        thread,
        active_agent_id="inkling",
        trigger_message_id=trigger.id,
    )
    assert [message.id for message in pending] == [
        human_message.id,
        participant_message.id,
        unlinked_message.id,
        bot_message.id,
        other_agent_output.id,
        trigger.id,
    ]
    assert own_output.id not in {message.id for message in pending}

    await manager.advance_cursor(thread, position=bot_message.id, target=trigger.id)
    pending_after_cursor = await manager.pending_prompt_messages(thread, "inkling")
    assert [message.id for message in pending_after_cursor] == [
        other_agent_output.id,
        trigger.id,
    ]
    recorded = await manager.get(thread.id)
    assert recorded is not None
    assert {message.id for message in recorded.messages} == {
        human_message.id,
        participant_message.id,
        unlinked_message.id,
        bot_message.id,
        own_output.id,
        other_agent_output.id,
        trigger.id,
    }


async def test_pending_prompt_loads_cursor_and_senders_in_one_query(
    in_memory_engine: AsyncEngine,
) -> None:
    manager = a_thread_manager(nerve=Nerve(), users=UserManager())
    owner = await a_user("owner", profiles={"slack": "alice"})
    thread = await manager.enter(address(), owner_id=owner.id)
    opening, context, nudge = await manager.record_inbounds(
        [
            event("m1", "alice", "start"),
            event("m2", "bob", "detail"),
            event("m3", "alice", "correction"),
        ]
    )
    await manager.advance_cursor(thread, position=opening.id, target=nudge.id)

    queries = Mock()
    sqlalchemy_event.listen(
        in_memory_engine.sync_engine, "before_cursor_execute", queries
    )
    try:
        pending = await manager.pending_prompt_messages(thread, "codex")
    finally:
        sqlalchemy_event.remove(
            in_memory_engine.sync_engine, "before_cursor_execute", queries
        )

    assert queries.call_count == 1
    assert [message.id for message in pending] == [context.id, nudge.id]
    assert manager.render_prompt(pending) == (
        "Bob (bob) #msg:m2:\ndetail\n\nAlice (alice, user:owner) #msg:m3:\ncorrection"
    )


async def test_cursor_operations_reject_missing_message_ids() -> None:
    manager = a_thread_manager(nerve=Nerve(), users=UserManager())
    thread = await manager.ensure(address())
    with pytest.raises(ValueError, match="position or target"):
        await manager.advance_cursor(thread)
    with pytest.raises(ValueError, match="trigger message"):
        await manager.pending_prompt_messages(thread, "codex", trigger_only=True)


async def test_delayed_opening_prompt_cannot_rewind_the_cursor() -> None:
    manager = a_thread_manager(nerve=Nerve(), users=UserManager())
    thread = await manager.ensure(address())
    opening, nudge = await manager.record_inbounds(
        [event("m1", "alice", "start"), event("m2", "alice", "correction")]
    )
    await manager.advance_cursor(thread, position=nudge.id)
    await manager.advance_cursor(thread, position=opening.id)
    pending = await manager.pending_prompt_messages(
        thread, "codex", trigger_message_id=nudge.id
    )
    assert pending == []


async def test_nudges_drain_in_order_through_the_latest_target() -> None:
    manager = a_thread_manager(nerve=Nerve(), users=UserManager())
    thread = await manager.ensure(address())
    messages = await manager.record_inbounds(
        [
            event(str(i), "alice" if i % 2 else "bob", f"message {i}")
            for i in range(1, 11)
        ]
    )
    assert await manager.pending_prompt_messages(thread, "codex") == []
    await manager.advance_cursor(thread, position=messages[0].id)
    assert await manager.pending_prompt_messages(thread, "codex") == []

    await manager.advance_cursor(thread, target=messages[2].id)
    batch = await manager.pending_prompt_messages(thread, "codex")
    assert [m.id for m in batch] == [messages[1].id, messages[2].id]

    # A second nudge arrives before the agent accepts the first batch.
    await manager.advance_cursor(thread, target=messages[4].id)
    await manager.advance_cursor(thread, position=batch[-1].id)
    batch = await manager.pending_prompt_messages(thread, "codex")
    assert [m.id for m in batch] == [messages[3].id, messages[4].id]
    await manager.advance_cursor(thread, position=batch[-1].id)

    async with asyncio.TaskGroup() as tasks:
        for nudge in (messages[8], messages[8], messages[6]):
            tasks.create_task(manager.advance_cursor(thread, target=nudge.id))
    batch = await manager.pending_prompt_messages(thread, "codex")
    assert [m.id for m in batch] == [m.id for m in messages[5:9]]
    retry = await manager.pending_prompt_messages(thread, "codex")
    assert [m.id for m in retry] == [m.id for m in batch]
    await manager.advance_cursor(thread, position=batch[-1].id)
    assert await manager.pending_prompt_messages(thread, "codex") == []

    [next_nudge] = await manager.record_inbounds([event("11", "alice", "continue")])
    await manager.advance_cursor(thread, target=next_nudge.id)
    batch = await manager.pending_prompt_messages(thread, "codex")
    assert [m.id for m in batch] == [messages[9].id, next_nudge.id]


async def test_opening_trigger_and_nudge_target_bound_independent_reads() -> None:
    manager = a_thread_manager(nerve=Nerve(), users=UserManager())
    thread = await manager.ensure(address())
    context, opening, nudge = await manager.record_inbounds(
        [
            event("m1", "bob", "context"),
            event("m2", "alice", "start"),
            event("m3", "alice", "correction"),
        ]
    )
    await manager.advance_cursor(thread, target=nudge.id)
    messages = await manager.pending_prompt_messages(
        thread, "codex", trigger_message_id=opening.id
    )
    assert [m.id for m in messages] == [context.id, opening.id]
    messages = await manager.pending_prompt_messages(
        thread, "codex", trigger_message_id=opening.id, trigger_only=True
    )
    assert [m.id for m in messages] == [opening.id]
    messages = await manager.pending_prompt_messages(thread, "codex")
    assert [m.id for m in messages] == [context.id, opening.id, nudge.id]


async def test_subthread_advances_the_shared_cursor_without_touching_the_chat() -> None:
    manager = a_thread_manager(nerve=Nerve(), users=UserManager())
    events = [event("m1", "bob", "detail"), event("m2", "alice", "question")]
    for incoming in events:
        incoming.chat_type = "group"
        incoming.channel_thread_id = None
    first, last = await manager.record_inbounds(events)
    chat = await manager.get(first.thread_id)
    assert chat is not None
    task = await manager.open_sub_thread(chat)
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(manager.advance_cursor(chat, target=last.id))
        tasks.create_task(manager.advance_cursor(task, position=first.id))
    pending = await manager.pending_prompt_messages(task, "codex")
    assert [message.id for message in pending] == [last.id]
    async with async_session() as session:
        cursor = await session.get(ThreadCursor, chat.id)
        assert cursor is not None
        assert cursor.position == first.id
        assert cursor.target == last.id
        assert await session.get(ThreadCursor, task.id) is None
        stored = await session.get(Thread, chat.id)
        assert stored is not None
        assert stored.updated_at == chat.updated_at


async def test_prompt_sources_bind_in_order_to_the_first_user_request() -> None:
    threads = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    conversations = a_conversation_manager()
    first, trigger, later = await threads.record_inbounds(
        [
            event("m1", "bob", "first detail"),
            event("m2", "alice", "wake now"),
            event("m3", "alice", "later"),
        ]
    )
    target = await threads.ensure(replace(address(), channel_thread_id="other"))
    conversation = await conversations.ensure(target.id, agent_tentacle_id="codex")
    run = await conversations.record_agent_run(
        conversation,
        "run-prompt",
        [
            RawModelResponse(parts=[TextPart("context")]),
            RawModelRequest(parts=[UserPromptPart("first detail\n\nwake now")]),
            RawModelRequest(parts=[UserPromptPart("later")]),
        ],
    )
    assert run is not None
    await threads.bind_prompt_sources(
        [first.id, trigger.id], run_id=run.id, messages=run.messages
    )

    async with async_session() as session:
        bindings = await session.list(
            MessageBinding, order_bys=[MessageBinding["position"]]
        )
        assert await session.get(ThreadCursor, first.thread_id) is None
        assert await session.get(ThreadCursor, target.id) is None
    assert [binding.thread_message_id for binding in bindings] == [first.id, trigger.id]
    assert {binding.model_message_id for binding in bindings} == {run.messages[1].id}
    assert {binding.run_id for binding in bindings} == {run.id}
    assert {binding.kind for binding in bindings} == {"request_source"}
    source = await threads.ensure(address())
    pending = await threads.pending_prompt_messages(
        source, "codex", trigger_message_id=later.id
    )
    assert [row.id for row in pending] == [first.id, trigger.id, later.id]


async def test_missing_user_request_leaves_prompt_sources_pending() -> None:
    threads = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    [trigger] = await threads.record_inbounds([event("m1", "alice", "wake now")])
    with pytest.raises(RuntimeError, match="persisted user ModelRequest"):
        await threads.bind_prompt_sources([trigger.id], run_id="empty", messages=[])
    async with async_session() as session:
        assert await session.get(ThreadCursor, trigger.thread_id) is None


async def test_pending_prompt_messages_ensures_thread() -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    owner = await a_user("alice", profiles={"slack": "alice"})
    thread = await manager.enter(address(), owner_id=owner.id)
    [trigger] = await manager.record_inbounds([event("m1", "alice", "wake now")])

    pending = await a_thread_manager(
        files=FileManager(), nerve=Nerve(), users=UserManager()
    ).pending_prompt_messages(
        thread,
        active_agent_id="inkling",
        trigger_message_id=trigger.id,
    )

    assert [message.id for message in pending] == [trigger.id]


async def test_record_inbound_stamps_linked_identity_on_the_event() -> None:
    await a_user("luhui", name="Lu Hui", profiles={"slack": "U1", "lark": "ou_1"})
    users = UserManager()
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=users)

    slack = event("m1", "U1", "hello from slack")
    await manager.record_inbounds([slack])
    lark = MessageEvent(
        tentacle_id="lark",
        message_id="m2",
        channel_thread_id="t1",
        timestamp=1710000000.0,
        user_id="ou_1",
        chat_id="oc_1",
        chat_type="thread",
        sender=UserProfile(channel_user_id="ou_1", name="陆晖"),
        segments=[TextSegment(data={"text": "hello from lark"})],
        raw="hello from lark",
    )
    await manager.record_inbounds([lark])

    # One human, two channels, one stable marker in both prompts — resolved
    # through event.sender.user, not a stamped field.
    slack_owner = await slack.sender.user
    assert slack_owner is not None
    assert slack_owner.name == "Lu Hui"
    assert "(U1, user:luhui)" in str(slack)
    assert "(ou_1, user:luhui)" in str(lark)


async def test_sender_line_leaves_an_undeclared_sender_as_a_visitor() -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())

    stranger = event("m1", "alice", "plain")
    await manager.record_inbounds([stranger])

    assert stranger.sender.user.peek() is None
    assert stranger.sender.user_id is None
    assert "(alice)" in str(stranger)
    assert "user:" not in str(stranger)


async def test_record_handoff_updates_the_active_owner() -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    thread = await manager.ensure(address())

    await manager.record_handoff(
        thread,
        to_agent_tentacle_id="inkling",
        to_model="haiku",
        reason="Initial owner.",
    )
    await manager.record_handoff(
        thread,
        source_agent_tentacle_id="inkling",
        to_agent_tentacle_id="claude",
        to_model="sonnet",
        reason="Needs code work.",
    )

    hot = await manager.ensure(address())

    assert hot.active_agent_tentacle_id == "claude"
    assert hot.active_model == "sonnet"
    assert [handoff.to_agent_tentacle_id for handoff in hot.handoffs] == [
        "inkling",
        "claude",
    ]


async def test_handoff_updates_only_the_selected_conversation() -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    conversations = a_conversation_manager()
    parent = await manager.ensure(chat_room(), owner_id=(await a_user()).id)
    root = await conversations.ensure(
        parent.id, agent_tentacle_id="codex", model="first"
    )
    child = await manager.open_sub_thread(parent, owner_id=parent.owner_id)
    task = await conversations.ensure(child.id, agent_tentacle_id="codex")
    parent = await manager.ensure(chat_room(), owner_id=parent.owner_id)

    await manager.record_handoff(
        parent,
        to_agent_tentacle_id="codex",
        target_conversation_id=root.id,
        to_model="second",
    )
    assert parent.active_model == "second"
    await manager.record_handoff(
        parent,
        to_agent_tentacle_id="codex",
        target_conversation_id=task.id,
        to_model="third",
    )
    assert parent.active_model == "third"
    assert (await conversations.get(root.id)).model == "second"
    assert (await conversations.get(task.id)).model == "third"


async def test_chat_history_search_paging_and_message_bindings(
    in_memory_engine: AsyncEngine,
) -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    thread = await manager.ensure(address())
    [first] = await manager.record_inbounds([event("m1", "alice", "alpha first")])
    [second] = await manager.record_inbounds([event("m2", "bob", "beta second")])
    [third] = await manager.record_inbounds([event("m3", "alice", "alpha third")])
    alice = await manager.users.profile("slack", "alice")
    assert alice is not None

    conversation_manager = a_conversation_manager()
    conversation = await conversation_manager.ensure(
        thread.id,
        agent_tentacle_id="inkling",
    )
    run_id = "run-chat-binding"
    await conversation_manager.record_agent_run(
        conversation,
        run_id=run_id,
        messages=[
            RawModelRequest(
                parts=[UserPromptPart(content="alpha first\nbeta second")],
                run_id=run_id,
                conversation_id=str(conversation.id),
                timestamp=datetime.now(UTC),
            )
        ],
    )
    model_message = (
        await conversation_manager.search_messages(conversation.id, "alpha")
    )[0]

    bindings = await manager.bind_messages(
        [first.id, second.id],
        model_message.id,
        kind="request_source",
        run_id=run_id,
    )

    queries = Mock()
    sqlalchemy_event.listen(
        in_memory_engine.sync_engine, "before_cursor_execute", queries
    )
    try:
        hits = await manager.search_chat_messages(alice, "alpha")
        anchor = await manager.chat_message(alice, "#msg:m1")
        before = await manager.chat_messages_before(thread.id, third.id, limit=1)
        after = await manager.chat_messages_after(thread.id, anchor.id, limit=1)
    finally:
        sqlalchemy_event.remove(
            in_memory_engine.sync_engine, "before_cursor_execute", queries
        )
    assert all("model_messages" not in call.args[2] for call in queries.call_args_list)
    assert [message.id for message in hits] == [third.id, first.id]
    assert anchor.id == first.id
    assert [message.id for message in before] == [second.id]
    assert [message.id for message in after] == [second.id]

    async with async_session() as session:
        stored_message = await session.one_or_none(
            ThreadMessage,
            expressions=[ThreadMessage["id"] == first.id],
        )
        assert stored_message is not None
        await stored_message.model_messages

    assert [binding.position for binding in bindings] == [0, 1]
    assert stored_message.model_messages[0].id == model_message.id


async def test_chat_history_search_ranks_bm25_then_newest() -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    [older] = await manager.record_inbounds(
        [event("m1", "alice", "authentication bug")], happened_at=moment
    )
    [verbose] = await manager.record_inbounds(
        [
            event(
                "m2",
                "alice",
                "authentication bug " + "background detail " * 40,
            )
        ],
        happened_at=moment.replace(hour=2),
    )
    [newer] = await manager.record_inbounds(
        [event("m3", "alice", "authentication bug")],
        happened_at=moment.replace(hour=1),
    )
    alice = await manager.users.profile("slack", "alice")
    assert alice is not None

    hits = await manager.search_chat_messages(alice, "authentication bug")

    assert [message.id for message in hits] == [newer.id, older.id, verbose.id]


async def test_chat_history_search_stems_and_requires_every_literal_term() -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    [matching] = await manager.record_inbounds(
        [event("m1", "alice", "The corrected authentication settings are stable.")]
    )
    await manager.record_inbounds(
        [event("m2", "alice", "The corrected deployment is stable.")]
    )
    [literal] = await manager.record_inbounds([event("m3", "alice", "auth OR C++")])
    alice = await manager.users.profile("slack", "alice")
    assert alice is not None

    stemmed = await manager.search_chat_messages(alice, "correcting setting")
    operators = await manager.search_chat_messages(alice, "auth OR C++")

    assert [message.id for message in stemmed] == [matching.id]
    assert [message.id for message in operators] == [literal.id]
    assert history_match_query('auth OR "bug"') == '"auth" AND "OR" AND """bug"""'
    with pytest.raises(ValueError, match="at least one word"):
        history_match_query(" \n ")


@pytest.mark.parametrize(
    ("message", "query"),
    [
        ("今天讨论消息检索功能", "消息检索"),
        ("今天部署完成", "部署"),
        ("今天部署完成", "今"),
        ("繁體訊息檢索功能", "訊息檢索"),
        ("扩展汉字𠀀𠀁完成", "𠀀𠀁"),
        ("今天部署后修复配置", "部署 配置"),
        ("配置检查后部署", "部署 配置"),
        ("部署corrected settings完成", "部署 correcting setting"),
        ("部署corrected settings完成", "部署correcting"),
        ('部署 OR "配置"', '部署 OR "配置"'),
    ],
)
async def test_chinese_history_keywords(message: str, query: str) -> None:
    manager = a_thread_manager(nerve=Nerve(), users=UserManager())
    [hit] = await manager.record_inbounds([event("m1", "alice", message)])
    await manager.record_inbounds([event("m2", "alice", "部件签署")])
    alice = await manager.users.profile("slack", "alice")
    assert alice is not None
    hits = await manager.search_chat_messages(alice, query)
    assert [row.id for row in hits] == [hit.id]
    assert hits[0].message_text == message


@pytest.mark.parametrize(
    ("message", "query"),
    [
        ("部 署", "部署"),
        ("部\n署", "部署"),
        ("部\uff0c署", "部署"),
        ("文件已发到总部。署名请写全称", "部署"),
        ("发票已开, 发货时间待定", "开发"),
        ("部.署corrected", "部署correcting"),
        ("部署后配 置", "部署 配置"),
        ("𠀀 𠀁", "𠀀𠀁"),
    ],
)
async def test_history_requires_contiguous_han_text(message: str, query: str) -> None:
    manager = a_thread_manager(nerve=Nerve(), users=UserManager())
    await manager.record_inbounds([event("m1", "alice", message)])
    alice = await manager.users.profile("slack", "alice")
    assert alice is not None
    assert await manager.search_chat_messages(alice, query) == []


async def test_chinese_history_requires_every_phrase() -> None:
    manager = a_thread_manager(nerve=Nerve(), users=UserManager())
    await manager.record_inbounds([event("m1", "alice", "部署功能, 修复界面配置")])
    alice = await manager.users.profile("slack", "alice")
    assert alice is not None
    assert await manager.search_chat_messages(alice, "部署配置") == []
    assert await manager.search_chat_messages(alice, "部署 缺失") == []
    assert await manager.search_chat_messages(alice, "部件签署") == []


async def test_chinese_history_ranking_and_actor_scope() -> None:
    manager = a_thread_manager(nerve=Nerve(), users=UserManager())
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    [older] = await manager.record_inbounds(
        [event("m1", "alice", "部署配置")], happened_at=moment
    )
    await manager.record_inbounds(
        [event("m2", "alice", "部署配置 " + "背景说明 " * 40)],
        happened_at=moment.replace(hour=2),
    )
    [newer] = await manager.record_inbounds(
        [event("m3", "alice", "部署配置")], happened_at=moment.replace(hour=1)
    )
    await manager.record_inbounds(
        [event("m4", "alice", "部 署配置")], happened_at=moment.replace(hour=3)
    )
    await manager.record_outbound(
        address(),
        agent_tentacle_id="inkling",
        segments=[TextSegment(data={"text": "部署配置"})],
        sender=UserProfile(channel_user_id="inkling", name="Inkling"),
    )
    alice = await manager.users.profile("slack", "alice")
    assert alice is not None
    hits = await manager.search_chat_messages(
        alice, "部署 配置", actor_kind="human", limit=2
    )
    assert [row.id for row in hits] == [newer.id, older.id]


async def test_message_text_is_immutable_after_recording() -> None:
    manager = a_thread_manager(nerve=Nerve(), users=UserManager())
    [hit] = await manager.record_inbounds([event("m1", "alice", "今天部署完成")])
    async with async_session() as session:
        stored = await session.get(ThreadMessage, hit.id)
        assert stored is not None
        with pytest.raises(ValidationError, match="frozen_field"):
            stored.message_text = "已经删除"
        assert stored.message_text == "今天部署完成"


async def test_history_indexes_fork_notices() -> None:
    manager = a_thread_manager(nerve=Nerve(), users=UserManager())
    [opening] = await manager.record_inbounds([event("m1", "alice", "original")])
    source = await a_conversation_manager().ensure(
        opening.thread_id, agent_tentacle_id="inkling"
    )
    target = await manager.ensure(replace(address(), channel_thread_id="fork"))
    alice = await manager.users.profile("slack", "alice")
    assert alice is not None
    await manager.record_fork(source, target, sender=alice, title="今天部署完成")
    [notice] = await manager.search_chat_messages(alice, "部署", actor_kind="system")
    assert notice.thread_id == target.id


async def test_chat_history_actor_filter_is_applied_before_limit() -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    [human] = await manager.record_inbounds([event("m1", "alice", "alpha")])
    await manager.record_outbound(
        address(),
        agent_tentacle_id="inkling",
        segments=[TextSegment(data={"text": "alpha " * 20})],
        sender=UserProfile(channel_user_id="inkling", name="Inkling"),
    )
    alice = await manager.users.profile("slack", "alice")
    assert alice is not None

    hits = await manager.search_chat_messages(
        alice, "alpha", actor_kind="human", limit=1
    )

    assert [message.id for message in hits] == [human.id]


async def test_message_and_fts_index_write_share_a_transaction(
    in_memory_engine: AsyncEngine,
) -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    thread = await manager.ensure(address())
    async with in_memory_engine.begin() as connection:
        await connection.exec_driver_sql("DROP TABLE thread_messages_fts")

    with pytest.raises(OperationalError, match="thread_messages_fts"):
        await manager.record_inbounds([event("m1", "alice", "never half stored")])

    assert await manager.find_message(thread.id, "m1", "inbound") is None


@pytest.mark.parametrize("initial_text", ["original marker", None, ""])
async def test_history_indexes_only_nonempty_messages(
    initial_text: str | None, in_memory_engine: AsyncEngine
) -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    thread = await manager.ensure(address())
    sender = await manager.users.ensure_profile(
        "slack", UserProfile(channel_user_id="alice", name="Alice")
    )
    message = ThreadMessage(
        thread_id=thread.id,
        sender_id=sender.id,
        happened_at=datetime.now(UTC),
        direction="inbound",
        actor_kind="human",
        segments=[],
        message_text=initial_text,
    )
    await manager.store_messages([message], thread)
    async with async_session() as session:
        entries = await session.list(ThreadMessageFTS, limit=None)
        assert [entry.message_id for entry in entries] == (
            [message.id] if initial_text else []
        )
        stored = await session.get(ThreadMessage, message.id)
        assert stored is not None
        await session.delete(stored)
        await session.commit()
    # Inspect the index itself: a join could hide orphaned index entries.
    async with in_memory_engine.connect() as connection:
        assert (
            await connection.exec_driver_sql("SELECT count(*) FROM thread_messages_fts")
        ).scalar_one() == 0


async def test_history_index_is_mapped_through_arcanus() -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    [message] = await manager.record_inbounds([event("m1", "alice", "mapped marker")])
    async with async_session() as session:
        hit = await session.one(
            ThreadMessageFTS,
            expressions=[ThreadMessageFTS["message_text"].match("marker")],
        )
    assert isinstance(hit, ThreadMessageFTS)
    assert isinstance(hit.rowid, int)
    assert hit.message_id == message.id
    assert hit.message_text == "mapped marker"
    assert hit.rank is not None
    assert hit.rank < 0


async def test_history_index_follows_database_cascade(
    in_memory_engine: AsyncEngine,
) -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    [message] = await manager.record_inbounds([event("m1", "alice", "cascade marker")])
    # Delete the parent in SQL so only the database can maintain the index.
    async with in_memory_engine.begin() as connection:
        await connection.exec_driver_sql(
            "DELETE FROM threads WHERE id = ?", (message.thread_id.hex,)
        )
        assert (
            await connection.exec_driver_sql("SELECT count(*) FROM thread_messages_fts")
        ).scalar_one() == 0


async def test_assistant_reply_binding_uses_persisted_response() -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    thread = await manager.ensure(address())
    reply = await manager.record_outbound(
        thread,
        agent_tentacle_id="inkling",
        segments=[TextSegment(data={"text": "visible answer"})],
        platform_message_id="bot-reply-1",
        sender=UserProfile(channel_user_id="bot", name="Bot"),
    )

    conversation_manager = a_conversation_manager()
    conversation = await conversation_manager.ensure(
        thread.id,
        agent_tentacle_id="inkling",
    )
    run_id = "run-assistant-reply-binding"
    await conversation_manager.record_agent_run(
        conversation,
        run_id=run_id,
        messages=[
            RawModelRequest(
                parts=[UserPromptPart(content="question")],
                run_id=run_id,
                conversation_id=str(conversation.id),
                timestamp=datetime.now(UTC),
            ),
            RawModelResponse(
                parts=[TextPart(content="visible answer")],
                run_id=run_id,
                conversation_id=str(conversation.id),
                timestamp=datetime.now(UTC),
            ),
        ],
    )
    model_message = (
        await conversation_manager.search_messages(
            conversation.id, "visible answer", role="assistant"
        )
    )[0]

    bindings = await manager.bind_assistant_replies([reply.id], run_id=run_id)

    async with async_session() as session:
        stored_message = await session.one_or_none(
            ThreadMessage,
            expressions=[ThreadMessage["id"] == reply.id],
        )
        stored_binding = await session.one_or_none(
            MessageBinding,
            expressions=[
                MessageBinding["thread_message_id"] == reply.id,
                MessageBinding["model_message_id"] == model_message.id,
                MessageBinding["kind"] == "assistant_reply",
            ],
        )
        assert stored_message is not None
        assert stored_binding is not None
        await stored_message.model_messages

    assert [binding.thread_message_id for binding in bindings] == [reply.id]
    assert bindings[0].model_message_id == model_message.id
    assert stored_message.model_messages[0].id == model_message.id


async def test_history_written_late_still_sorts_where_it_happened() -> None:
    """The ledger's order is the conversation's, not the order Octomate learned it in.

    A session Octomate meets mid-conversation is exactly this shape: the live turn is
    written first, and the history behind it is backfilled afterwards — so the rows
    written last are the ones that happened first. The uuid7 `id` carries the moment of
    writing, so ordering on it puts a newcomer at the head of its own history.
    """
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    earlier = datetime(2026, 7, 9, 10, 0, tzinfo=UTC)
    later = datetime(2026, 7, 9, 11, 0, tzinfo=UTC)

    # The live turn lands first...
    [live] = await manager.record_inbounds(
        [event("m-live", "alice", "and now this")], happened_at=later
    )
    # ...and only then is the history that precedes it replayed off a transcript.
    [replayed] = await manager.record_inbounds(
        [event("m-old", "alice", "this came first")], happened_at=earlier
    )

    thread = await a_loaded_thread(manager, ThreadKey.model_validate(address()))
    assert [m.message_text for m in thread.messages] == [
        "this came first",
        "and now this",
    ]
    # Written in the opposite order to the one it reads back in — the point of the test.
    assert replayed.id > live.id


async def test_one_instant_keeps_the_order_it_was_written_in() -> None:
    """`happened_at` alone is not a total order: a transcript line can produce several
    messages at one instant, and a clock has finite resolution. `id` breaks the tie, so
    rows sharing an instant stay in the order they were written rather than shuffling."""
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    same = datetime(2026, 7, 9, 10, 0, tzinfo=UTC)

    [first] = await manager.record_inbounds(
        [event("m-1", "alice", "first")], happened_at=same
    )
    [second] = await manager.record_inbounds(
        [event("m-2", "alice", "second")], happened_at=same
    )

    thread = await a_loaded_thread(manager, ThreadKey.model_validate(address()))
    assert [m.message_text for m in thread.messages] == ["first", "second"]
    assert first.id < second.id


async def test_a_kick_never_reads_the_rooms_whole_ledger(
    in_memory_engine: AsyncEngine,
) -> None:
    """The bound this manager exists to keep: a room's ledger has no ceiling, so
    the reads a turn makes must not grow with its tenure.

    `ensure` is what every inbound event and every tailer commit goes through, and
    `find_message` is how the hooks ask whether they already wrote a turn's row.
    Neither may fetch a chat row it was not asked for — the regression is a
    `selectinload` creeping back onto either, which reads the whole room to answer
    a question about one row.
    """
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    for index in range(12):
        await manager.record_inbounds([event(f"m-{index}", "alice", f"line {index}")])

    rows_read: list[str] = []

    @sqlalchemy_event.listens_for(in_memory_engine.sync_engine, "before_cursor_execute")
    def record(
        conn: object,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        if "FROM thread_messages" in statement:
            rows_read.append(statement)

    thread = await manager.ensure(address())
    assert rows_read == [], "ensure read the ledger it was not asked for"

    found = await manager.find_message(thread.id, "m-7", "inbound")
    assert found is not None
    assert found.message_text == "line 7"
    # One statement, and it carries the key rather than filtering in Python.
    assert len(rows_read) == 1, rows_read
    assert "platform_message_id" in rows_read[0]

    # And the reader that does want the whole thing still gets it.
    thread = await a_loaded_thread(manager, address())
    assert len(list(thread.messages)) == 12


async def test_message_pages_default_to_100_unless_explicitly_unbounded() -> None:
    threads = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    conversations = a_conversation_manager()
    await threads.record_inbounds(
        [event(f"m-{i}", "alice", f"line {i}") for i in range(101)]
    )
    thread = await threads.ensure(address())
    conversation = await conversations.ensure(thread.id, agent_tentacle_id="claude")
    await conversations.record_agent_run(
        conversation,
        "run-1",
        [RawModelRequest(parts=[UserPromptPart(f"line {i}")]) for i in range(101)],
    )

    for manager in (threads, conversations):
        first = await manager.messages_page(thread.id)
        rest = await manager.messages_page(thread.id, first.next_cursor)
        whole = await manager.messages_page(thread.id, limit=None)
        assert (len(first), first.total, first.has_more) == (100, 101, True)
        assert (len(rest), rest.has_more) == (1, False)
        assert (len(whole), whole.has_more) == (101, False)
        assert [m.id for m in (*first, *rest)] == [m.id for m in whole]


async def test_unbound_chat_is_what_no_model_message_of_the_thread_carries() -> None:
    """A prompt is read through the request it was bound into; a notice nothing
    was built from stays on the thread's own ledger, a page at a time."""
    threads = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    conversations = a_conversation_manager()
    [asked] = await threads.record_inbounds([event("m-1", "alice", "fix the build")])
    [notice] = await threads.record_inbounds(
        [event("m-2", "alice", "forked from elsewhere")]
    )
    thread = await threads.ensure(address())
    own = await conversations.ensure(thread.id, agent_tentacle_id="claude")
    run = await conversations.record_agent_run(
        own,
        "run-1",
        [
            RawModelRequest(parts=[UserPromptPart("fix the build")]),
            RawModelResponse(parts=[TextPart("fixed")]),
        ],
    )
    assert run is not None
    request = next(message for message in run.messages if message.kind == "request")
    await threads.bind_messages(
        [asked.id], request.id, kind="request_source", run_id="run-1"
    )

    unbound = await threads.messages_page(thread.id, unbound=True, limit=10)
    assert [message.id for message in unbound] == [notice.id]
    assert (unbound.total, unbound.has_more) == (1, False)

    newest = await threads.messages_page(thread.id, limit=1)
    rest = await threads.messages_page(thread.id, newest.next_cursor, limit=1)
    assert [message.id for message in (*newest, *rest)] == [notice.id, asked.id]
    assert (newest.has_more, rest.total) == (True, 2)


async def test_a_row_is_never_undated() -> None:
    """The order is only total if every row carries a `happened_at` — and every outbound
    caller but the tailers passes none, so the manager owns the answer rather than the
    call sites."""
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())

    [inbound] = await manager.record_inbounds(
        [
            MessageEvent(
                tentacle_id="slack",
                chat_id="C123",
                chat_type="group",
                segments=[TextSegment(data={"text": "no clock on this event"})],
            )
        ]
    )
    outbound = await manager.record_outbound(
        ThreadKey.model_validate(address()),
        agent_tentacle_id="a",
        segments=[TextSegment(data={"text": "hi"})],
        sender=UserProfile(channel_user_id="bot", name="Bot"),
    )

    assert inbound.happened_at is not None
    assert outbound.happened_at is not None


def said(
    tentacle_id: str, message_id: str, user_id: str, text: str, at: float
) -> MessageEvent:
    """A direct message from `user_id` on `tentacle_id`, in their own chat."""
    return MessageEvent(
        tentacle_id=tentacle_id,
        message_id=message_id,
        timestamp=at,
        user_id=user_id,
        chat_id=user_id,
        chat_type="dm",
        sender=UserProfile(channel_user_id=user_id, name=user_id.title()),
        segments=[TextSegment(data={"text": text})],
    )


async def test_a_persons_history_is_every_thread_their_accounts_spoke_in() -> None:
    """Registered, alice is one person on slack and on lark: read as either
    account, her history holds both threads. Bob's own direct messages, where she
    never spoke, are his and not hers."""
    await a_user("alice", profiles={"slack": "alice", "lark": "ou_alice"})
    await a_user("bob", profiles={"slack": "bob"})
    users = UserManager()
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=users)
    await manager.record_inbounds([event("m1", "alice", "alpha on slack")])
    await manager.record_inbounds(
        [said("lark", "l1", "ou_alice", "alpha on lark", 1710000001.0)]
    )
    await manager.record_inbounds(
        [said("slack", "b1", "bob", "alpha, bob alone", 1710000002.0)]
    )
    alice = await users.profile("lark", "ou_alice")
    bob = await users.profile("slack", "bob")
    assert alice is not None
    assert bob is not None

    hers = await manager.search_chat_messages(alice, "alpha")
    his = await manager.search_chat_messages(bob, "alpha")

    assert {message.message_text for message in hers} == {
        "alpha on slack",
        "alpha on lark",
    }
    assert [message.message_text for message in his] == ["alpha, bob alone"]


async def test_chat_message_resolves_a_handle_within_a_persons_history() -> None:
    await a_user("bob", profiles={"slack": "bob"})
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    [first] = await manager.record_inbounds(
        [event("1710000000.000002", "alice", "first")]
    )
    await manager.record_inbounds(
        [said("slack", "b1", "bob", "bob alone", 1710000001.0)]
    )
    alice = await manager.users.profile("slack", "alice")
    bob = await manager.users.profile("slack", "bob")
    assert alice is not None
    assert bob is not None

    assert (await manager.chat_message(alice, "#msg:1710000000.000002")).id == first.id
    assert (await manager.chat_message(alice, str(first.id))).id == first.id
    with pytest.raises(ValueError, match="no message #msg:nope"):
        await manager.chat_message(alice, "#msg:nope")
    # Bob never spoke in alice's thread: her message is not his to name.
    with pytest.raises(ValueError, match="no message"):
        await manager.chat_message(bob, str(first.id))


def chat_room() -> ThreadKey:
    return ThreadKey(channel_tentacle_id="slack", chat_type="dm", chat_id="D9")


async def test_a_chat_room_can_hold_more_than_one_sub_thread() -> None:
    """The key that pins one row per chat would otherwise refuse the second: a
    sub-thread shares its chat room's address, having none of its own."""
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    owner = await a_user()
    parent = await manager.ensure(chat_room(), owner_id=owner.id)

    first = await manager.open_sub_thread(parent)
    second = await manager.open_sub_thread(parent)

    assert first.id != second.id
    assert first.parent_thread_id == parent.id
    assert second.parent_thread_id == parent.id
    # The chat room's own address is untouched, and still resolves to it.
    assert (await manager.ensure(chat_room())).id == parent.id


async def test_a_sub_thread_shares_its_chat_rooms_address() -> None:
    """Nothing is invented here. A channel sends a reply to whatever
    `channel_thread_id` holds, so a made-up one would be posted at the platform —
    and sharing the chat room's is what makes a sub-thread's key resolve to it."""
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    owner = await a_user()
    parent = await manager.ensure(chat_room(), owner_id=owner.id)

    child = await manager.open_sub_thread(parent)

    assert child.channel_thread_id == parent.channel_thread_id
    assert (await manager.ensure(chat_room())).id == parent.id
    # Its kind is the chat room's, so it stays out of ATTRIBUTABLE_KINDS and
    # carries no project — work in a dm or a group chat is not attributable, and a
    # sub-thread does not change that.
    assert child.kind == "dm"
    assert child.kind not in ATTRIBUTABLE_KINDS


async def test_a_chat_room_is_one_row_however_its_address_is_spelled() -> None:
    """A channel reporting no thread writes `""` where another writes NULL. They
    name the same chat, and a key that kept both spellings would file it twice —
    under different unique indexes, so neither would catch the other."""
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    blank = ThreadKey(
        channel_tentacle_id="slack",
        chat_type="dm",
        chat_id="D9",
        channel_thread_id="",
    )

    owner = await a_user()
    await manager.ensure(chat_room(), owner_id=owner.id)
    assert blank.channel_thread_id is None
    assert blank == chat_room()
    assert (await manager.ensure(blank)).id == (await manager.ensure(chat_room())).id


async def test_entering_a_group_keeps_the_main_until_routing() -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    group = ThreadKey(channel_tentacle_id="slack", chat_type="group", chat_id="C9")

    entered = await manager.enter(group)

    assert entered.id == (await manager.ensure(group)).id
    assert entered.parent_thread_id is None


async def test_entering_a_thread_is_the_thread_itself() -> None:
    """A thread is a piece of work already, so nothing is opened inside it and the
    turn runs where it always did."""
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    owner = await a_user()

    entered = await manager.enter(address(), owner_id=owner.id)

    assert entered.parent_thread_id is None
    assert entered.id == (await manager.ensure(address())).id


async def test_unregistered_caller_cannot_start_a_platform_task() -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    with pytest.raises(PermissionError, match="Only the thread owner"):
        await manager.enter(address())


async def test_dm_conversation_and_owner_survive_manager_restart() -> None:
    owner = await a_user("alice")
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    conversations = a_conversation_manager()
    first = await manager.enter(chat_room(), owner_id=owner.id)
    conversation = await conversations.ensure(first.id, agent_tentacle_id="claude")

    restarted = a_thread_manager(
        files=FileManager(), nerve=Nerve(), users=UserManager()
    )
    stored = await restarted.get(first.id, with_messages=False)
    assert stored is not None
    assert stored.owner_id == owner.id
    second = await restarted.enter(chat_room(), owner_id=owner.id)
    resumed = await a_conversation_manager().ensure(
        second.id, agent_tentacle_id="claude"
    )

    assert first.id == second.id
    assert second.parent_thread_id is None
    assert second.owner_id == owner.id
    assert resumed.id == conversation.id


@pytest.mark.parametrize("registered", [False, True], ids=["unlinked", "other-user"])
@pytest.mark.parametrize("chat_type", ["dm", "thread", "native_thread"])
async def test_owned_task_rejects_a_changed_caller(
    registered: bool, chat_type: str
) -> None:
    owner = await a_user("alice")
    caller = await a_user("bob") if registered else None
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    key = chat_room() if chat_type == "dm" else address()
    thread = await manager.ensure(
        key, owner_id=owner.id, native=chat_type == "native_thread"
    )
    await a_conversation_manager().ensure(thread.id, agent_tentacle_id="claude")

    restarted = a_thread_manager(
        files=FileManager(), nerve=Nerve(), users=UserManager()
    )
    with pytest.raises(PermissionError, match="Only the thread owner"):
        await restarted.enter(key, owner_id=caller.id if caller else None)

    stored = await restarted.get(thread.id, with_messages=False)
    assert stored is not None
    assert stored.owner_id == owner.id
    assert len(stored.conversations) == 1


async def test_manager_refuses_to_create_an_ownerless_dm() -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    with pytest.raises(ValueError, match="DM threads require a registered owner"):
        await manager.ensure(chat_room())
    assert await manager.get(chat_room(), with_messages=False) is None


@pytest.mark.parametrize("registered", [False, True])
async def test_manager_does_not_claim_ownerless_dm_history(registered: bool) -> None:
    caller = await a_user() if registered else None
    thread = Thread(
        kind="dm", chat_type="dm", chat_id="D9", channel_tentacle_id="slack"
    )
    async with async_session() as session:
        session.add(thread)
        await session.commit()
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    with pytest.raises(ValueError, match="DM threads require a registered owner"):
        await manager.ensure(thread.key, owner_id=caller.id if caller else None)
    async with async_session() as session:
        stored = await session.get(Thread, thread.id)
        assert stored is not None
        assert stored.owner_id is None


async def test_manager_refuses_a_child_of_an_ownerless_dm() -> None:
    owner = await a_user()
    parent = Thread(
        kind="dm", chat_type="dm", chat_id="D9", channel_tentacle_id="slack"
    )
    async with async_session() as session:
        session.add(parent)
        await session.commit()
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    with pytest.raises(ValueError, match="DM threads require a registered owner"):
        await manager.open_sub_thread(parent, owner_id=owner.id)
    async with async_session() as session:
        children = await session.list(
            Thread, expressions=[Thread["parent_thread_id"] == parent.id]
        )
        assert not children


async def test_dm_handoff_keeps_a_legacy_sub_thread() -> None:
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    owner = await a_user("alice")
    parent = await manager.ensure(chat_room(), owner_id=owner.id)
    entered = await manager.open_sub_thread(parent, owner_id=owner.id)

    again = await manager.enter(chat_room(), current=entered, owner_id=owner.id)

    assert again.id == entered.id
    assert again.parent_thread_id == parent.id
    assert (await manager.enter(chat_room(), owner_id=owner.id)).id == parent.id


async def test_a_chat_room_nests_one_level() -> None:
    """The rule that keeps `surface` a single hop rather than a walk."""
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    owner = await a_user()
    parent = await manager.ensure(chat_room(), owner_id=owner.id)
    child = await manager.open_sub_thread(parent)

    with pytest.raises(ValueError, match="nests one level"):
        await manager.open_sub_thread(child)


async def test_a_sub_threads_surface_is_its_chat_room() -> None:
    """The split this whole shape rests on: the work is the sub-thread's, the
    surface is the chat room, and one call says which is which."""
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    owner = await a_user()
    parent = await manager.ensure(chat_room(), owner_id=owner.id)
    child = await manager.open_sub_thread(parent)

    assert (await manager.surface(child)).id == parent.id
    # A thread nobody opened is its own surface, so the caller never branches.
    assert (await manager.surface(parent)).id == parent.id


async def test_a_listing_names_chat_rooms_and_not_their_sub_threads() -> None:
    """A listing names the surfaces a person can open. A chat room's sub-threads
    are reached through it, and a busy one would otherwise bury every other."""
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    owner = await a_user()
    parent = await manager.ensure(chat_room(), owner_id=owner.id)
    await manager.open_sub_thread(parent)
    await manager.open_sub_thread(parent)
    work = await manager.ensure(address())

    assert (await manager.list_thread()).total == 4
    surfaces = ThreadQuery.model_validate({"parent_thread_id": '{"is_null":true}'})
    listed = {thread.id for thread in await manager.list_thread(surfaces)}

    assert listed == {parent.id, work.id}


async def test_the_parent_relation_loads_the_chat_room_when_asked() -> None:
    """`remote_side` points the self-reference at the parent rather than at the
    children, and `raise_on_sql` keeps it off every read that did not ask: a listing
    that fetched each row's parent would read the same chat rooms over again."""
    manager = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    owner = await a_user()
    parent = await manager.ensure(chat_room(), owner_id=owner.id)
    child = await manager.open_sub_thread(parent)

    async with async_session() as session:
        rows = await session.list(
            Thread,
            limit=1,
            options=[selectinload(Thread["parent"])],
            expressions=[Thread["id"] == child.id],
        )
        loaded = rows[0].parent.peek()

    assert loaded is not None
    assert loaded.id == parent.id


async def test_ledger_pages_preserve_append_order_despite_source_clocks() -> None:
    threads = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    for message_id, second in (("new", 3), ("old", 1), ("middle", 2), ("same-time", 2)):
        incoming = event(message_id, "alice", message_id)
        incoming.timestamp += second
        await threads.record_inbounds([incoming])
    thread = await threads.ensure(address())
    page = await threads.messages_page(thread.id, limit=1)
    found = list(page.items)
    while page.has_more:
        page = await threads.messages_page(thread.id, page.next_cursor, limit=1)
        found.extend(page.items)
    assert [m.platform_message_id for m in found] == [
        "same-time",
        "middle",
        "old",
        "new",
    ]
