import json
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock

import pytest
from arcanus import Cursor, NestedCriteria
from pydantic_ai.messages import PartDeltaEvent, TextPartDelta
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.database import AsyncSession, async_session
from octomate.events import (
    ThreadCommandOutcomeRecordedEvent,
    ThreadHandoffRecordedEvent,
    ThreadMessageRecordedEvent,
    ThreadProjectBoundEvent,
    ThreadTitleChangedEvent,
    wire_event_adapter,
)
from octomate.nerve import ChannelTopic, Impulse, ThreadTopic, UserTopic
from octomate.schemas.commands import CommandIntent, CommandResult
from octomate.schemas.events import MessageEvent
from octomate.schemas.segments import TextSegment
from octomate.schemas.thread import (
    Thread,
    ThreadCommand,
    ThreadKey,
    ThreadLedger,
    ThreadMessage,
    ThreadQuery,
)
from octomate.schemas.user import UserProfile
from tests.support.managers import a_project, a_registry
from tests.support.nerve import held
from tests.support.users import a_user

KEY = ThreadKey(
    channel_tentacle_id="im",
    chat_type="thread",
    chat_id="room",
    channel_thread_id="one",
)


@pytest.fixture
async def app(in_memory_engine: AsyncEngine) -> Octomate:
    return Octomate()


def prompt(account: str, message_id: str, *, key: ThreadKey = KEY) -> MessageEvent:
    return MessageEvent(
        tentacle_id=key.channel_tentacle_id,
        chat_type=key.chat_type,
        chat_id=key.chat_id,
        channel_thread_id=key.channel_thread_id,
        user_id=account,
        message_id=message_id,
        sender=UserProfile(channel_user_id=account),
        segments=[TextSegment(data={"text": message_id})],
    )


@pytest.mark.parametrize(
    "key",
    [
        KEY,
        ThreadKey(channel_tentacle_id="im", chat_type="group", chat_id="room"),
        ThreadKey(channel_tentacle_id="im", chat_type="dm", chat_id="room"),
    ],
)
async def test_first_participation_notifies_each_user_once_and_only_on_user_topics(
    app: Octomate,
    key: ThreadKey,
) -> None:
    alice = await a_user("alice", profiles={"im": "alice"})
    bob = await a_user("bob", profiles={"im": "bob"})
    carol = await a_user("carol", profiles={"im": "carol"})
    await app.users.ensure_profile(
        "im", UserProfile(channel_user_id="alice-alias", user_id=alice.id)
    )
    async with (
        app.nerves.events.subscribe(UserTopic(alice.id)) as first,
        app.nerves.events.subscribe(UserTopic(bob.id)) as second,
        app.nerves.events.subscribe(UserTopic(carol.id)) as other,
        app.nerves.events.subscribe(ChannelTopic("im")) as channel,
        app.nerves.events.subscribe(ThreadTopic(key)) as thread_stream,
    ):
        thread = await app.threads.ensure(
            key, title="Empty", owner_id=alice.id if key.chat_type == "dm" else None
        )
        assert held(first) == held(second) == held(other) == []
        for index, account in enumerate(("alice", "alice-alias", "bob", "visitor")):
            [message] = await app.threads.record_inbounds(
                [prompt(account, str(index), key=key)]
            )
            stored = await app.threads.get(thread.id, with_messages=False)
            assert stored is not None
            notification = Impulse(
                ThreadMessageRecordedEvent(
                    thread_id=thread.id,
                    message_id=message.id,
                    updated_at=stored.updated_at,
                )
            )
            assert held(first) == [notification]
            assert held(second) == ([notification] if index >= 2 else [])
            assert held(other) == []
        await app.threads.record_inbounds([prompt("bob", "2", key=key)])
        assert held(first) == held(second) == []
        assert held(channel) == held(thread_stream) == []
        assert [row.id for row in await app.threads.list_thread(user_id=alice.id)] == [
            thread.id
        ]
        assert (await app.threads.list_thread(user_id=carol.id)).total == 0
        assert await app.threads.get(thread.id, user_id=alice.id) is not None
        assert await app.threads.get(thread.id, user_id=carol.id) is None
        await app.users.ensure_profile(
            "im", UserProfile(channel_user_id="visitor", user_id=carol.id)
        )
        bob_profile = await app.users.profile("im", "bob")
        assert bob_profile is not None
        await app.users.unlink_profile(bob, bob_profile.id)
        renamed = await app.threads.ensure(key, title="Changed bindings")
        notification = Impulse(
            ThreadTitleChangedEvent(
                thread_id=thread.id,
                title="Changed bindings",
                updated_at=renamed.updated_at,
            )
        )
        assert held(first) == held(other) == [notification]
        assert held(second) == []
        assert await app.threads.get(thread.id, user_id=carol.id) is not None
        assert await app.threads.get(thread.id, user_id=bob.id) is None
        assert (await app.threads.list_thread(user_id=bob.id)).total == 0
        assert wire_event_adapter.dump_python(notification.event, mode="json") == {
            "event_kind": "thread_title_changed",
            "thread_id": str(thread.id),
            "title": "Changed bindings",
            "updated_at": renamed.updated_at.isoformat().replace("+00:00", "Z"),
        }


async def test_sidebar_search_is_scoped_to_participation_and_current_route(
    app: Octomate, tmp_path: Path
) -> None:
    alice = await a_user("alice", profiles={"im": "alice"})
    bob = await a_user("bob", profiles={"im": "bob"})
    project = a_project(tmp_path / "Project 探索", owner_id=alice.id)
    await a_registry(project)
    thread = await app.threads.ensure(KEY, project=project, owner_id=alice.id)
    await app.threads.record_inbounds([prompt("alice", "Opening")])
    await app.threads.record_handoff(thread, to_agent_tentacle_id="first")
    await app.threads.record_handoff(thread, to_agent_tentacle_id="second")
    listing = app.threads.list_thread
    criteria = ThreadQuery.model_validate(
        {
            "project_id": json.dumps({"in": [str(project.id)]}),
            "active_agent_tentacle_id": '{"in":["second"]}',
            "or": ['{"title":{"contains":"OPENING"}}', '{"chat_id":{"eq":"other"}}'],
        }
    )
    page = await listing(criteria, user_id=alice.id)
    assert [match.id for match in page.items] == [thread.id]
    assert (await listing(criteria, user_id=bob.id)).total == 0
    continued = ThreadQuery.model_validate({"cursor": page.next_cursor})
    payload = Cursor[Thread](page.next_cursor).payload.model_dump_json()
    assert "participants" not in payload
    assert str(alice.id) not in payload
    assert [e.dump() for e in continued.filters] == [e.dump() for e in criteria.filters]
    assert (await listing(continued, user_id=bob.id)).total == 0
    end = await listing(continued, user_id=alice.id)
    assert end.total == 1
    assert end.next_cursor == page.next_cursor
    previous = ThreadQuery.model_validate(
        {"active_agent_tentacle_id": '{"eq":"first"}'}
    )
    assert (await listing(previous, user_id=alice.id)).total == 0


async def test_thread_cursors_cannot_choose_another_participant(app: Octomate) -> None:
    assert "participants" not in NestedCriteria[Thread].model_fields
    assert "participants" not in ThreadQuery.model_fields
    alice = await a_user("alice", profiles={"im": "alice"})
    bob = await a_user("bob", profiles={"im": "bob"})
    listing = app.threads.list_thread
    [mine] = await app.threads.record_inbounds([prompt("alice", "mine")])
    for name in ("other", "newest"):
        key = KEY.model_copy(update={"channel_thread_id": name})
        await app.threads.record_inbounds([prompt("bob", name, key=key)])
    first = await listing(ThreadQuery(limit=1), user_id=bob.id)
    assert first.has_more
    assert Cursor[Thread](first.next_cursor).criteria is None
    query = ThreadQuery.model_validate({"cursor": first.next_cursor})
    result = await listing(query, user_id=alice.id)
    assert result.total == 1
    assert [t.id for t in result.items] == [mine.thread_id]
    assert Cursor[Thread](result.next_cursor).criteria is None


async def test_agent_filter_and_order_survive_the_thread_cursor(app: Octomate) -> None:
    native = await app.threads.ensure(
        ThreadKey(channel_tentacle_id="codex", chat_type="thread", chat_id="session"),
        native=True,
    )
    routed = await app.threads.ensure(KEY)
    await app.conversations.ensure(routed.id, agent_tentacle_id="codex")
    await app.threads.record_handoff(routed, to_agent_tentacle_id="claude")
    await app.threads.ensure(KEY.model_copy(update={"channel_thread_id": "unrouted"}))
    criteria = ThreadQuery.model_validate(
        {
            "active_agent_tentacle_id": '{"in":["codex","claude"]}',
            "order_by": ["+active_agent_tentacle_id"],
            "limit": 1,
        }
    )
    first = await app.threads.list_thread(criteria)
    assert first.total == 2
    assert first.has_more
    assert [(t.id, t.active_agent_tentacle_id) for t in first.items] == [
        (routed.id, "claude")
    ]
    second = await app.threads.list_thread(
        ThreadQuery.model_validate({"cursor": first.next_cursor})
    )
    assert second.total == 2
    assert not second.has_more
    assert [(t.id, t.active_agent_tentacle_id) for t in second.items] == [
        (native.id, "codex")
    ]


@pytest.mark.parametrize("batch", [False, True])
async def test_first_message_publishes_its_committed_title_and_timestamp(
    app: Octomate,
    batch: bool,
) -> None:
    alice = await a_user("alice", profiles={"im": "alice"})
    async with app.nerves.events.subscribe(UserTopic(alice.id)) as live:
        opening = prompt("alice", "Opening title")
        messages = await app.threads.record_inbounds(
            [opening, prompt("alice", "Second message")] if batch else [opening]
        )
        stored = await app.threads.get(messages[0].thread_id)
        assert stored is not None
        assert stored.title == "Opening title"
        assert {message.id for message in stored.messages} == {
            message.id for message in messages
        }
        assert held(live) == [
            Impulse(
                ThreadMessageRecordedEvent(
                    thread_id=stored.id,
                    message_id=message.id,
                    updated_at=stored.updated_at,
                )
            )
            for message in messages
        ] + [
            Impulse(
                ThreadTitleChangedEvent(
                    thread_id=stored.id,
                    title="Opening title",
                    updated_at=stored.updated_at,
                )
            ),
        ]


@pytest.mark.parametrize(
    "change", ["rename", "channel_title", "message", "project", "handoff", "command"]
)
async def test_committed_listing_changes_notify_participants(
    app: Octomate,
    tmp_path: Path,
    change: Literal[
        "rename", "channel_title", "message", "project", "handoff", "command"
    ],
) -> None:
    alice = await a_user("alice", profiles={"im": "alice"})
    [message] = await app.threads.record_inbounds([prompt("alice", "opening")])
    thread = await app.threads.ensure(KEY, owner_id=alice.id)
    async with app.nerves.events.subscribe(UserTopic(alice.id)) as live:
        match change:
            case "rename":
                await app.threads.rename(thread, "Renamed")
            case "channel_title":
                await app.threads.ensure(KEY, title="Channel title")
            case "message":
                await app.threads.record_outbound(
                    thread,
                    agent_tentacle_id="agent",
                    segments=[TextSegment(data={"text": "Reply"})],
                    sender=UserProfile(channel_user_id="bot"),
                )
            case "project":
                project = a_project(tmp_path / "project", owner_id=alice.id)
                await a_registry(project)
                await app.threads.bind(thread.id, project)
            case "handoff":
                await app.threads.record_handoff(thread, to_agent_tentacle_id="agent")
            case "command":
                conversation = await app.conversations.ensure(
                    thread.id, agent_tentacle_id="agent"
                )
                receipt = ThreadCommand(
                    thread_id=thread.id,
                    sender_id=message.sender_id,
                    direction="inbound",
                    actor_kind="human",
                    platform_message_id="command",
                    conversation_id=conversation.id,
                    intent=CommandIntent(command_id="review"),
                )
                await app.threads.store_messages([receipt], thread)
                recorded = held(live)
                assert len(recorded) == 1
                assert isinstance(recorded[0].event, ThreadMessageRecordedEvent)
                assert recorded[0].event.message_id == receipt.id
                await app.threads.record_command_outcome(
                    receipt.id, CommandResult(segments=[])
                )
        notifications = held(live)
        assert len(notifications) == 1
        event = notifications[0].event
        stored = await app.threads.get(thread.id, user_id=alice.id)
        assert stored is not None
        match change, event:
            case (("rename" | "channel_title"), ThreadTitleChangedEvent()):
                assert event.title == (
                    "Renamed" if change == "rename" else "Channel title"
                )
                assert event.title == stored.title
            case "message", ThreadMessageRecordedEvent():
                assert event.message_id == stored.messages[-1].id
            case "project", ThreadProjectBoundEvent():
                assert event.project_id == stored.project_id
            case "handoff", ThreadHandoffRecordedEvent():
                assert stored.latest_handoff is not None
                assert event.handoff.model_dump() == stored.latest_handoff.model_dump()
                assert event.handoff.to_agent_tentacle_id == "agent"
            case "command", ThreadCommandOutcomeRecordedEvent():
                assert event.receipt_id == stored.messages[-1].id
                assert event.outcome == CommandResult(segments=[])
            case _:
                pytest.fail(f"Unexpected event for {change}: {event}")
        assert isinstance(
            event,
            ThreadTitleChangedEvent
            | ThreadMessageRecordedEvent
            | ThreadProjectBoundEvent
            | ThreadHandoffRecordedEvent
            | ThreadCommandOutcomeRecordedEvent,
        )
        assert event.thread_id == thread.id
        if not isinstance(event, ThreadHandoffRecordedEvent):
            assert event.updated_at == stored.updated_at
        payload = wire_event_adapter.dump_python(event, mode="json")
        assert payload["event_kind"] == event.event_kind
        assert payload["thread_id"] == str(thread.id)
        await app.threads.ensure(KEY, title=stored.title)
        await app.threads.rename(stored, stored.title)
        assert held(live) == []


@pytest.mark.parametrize("title", ["Fork", None])
async def test_inherited_history_and_unlinked_profiles_do_not_receive_changes(
    app: Octomate,
    title: str | None,
) -> None:
    alice = await a_user("alice", profiles={"im": "alice"})
    bob = await a_user("bob", profiles={"im": "bob"})
    [opening] = await app.threads.record_inbounds([prompt("alice", "opening")])
    source = await app.conversations.ensure(
        opening.thread_id, agent_tentacle_id="agent"
    )
    target = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id="im",
            chat_type="thread",
            chat_id="room",
            channel_thread_id="fork",
        )
    )
    async with async_session() as session:
        session.add(ThreadLedger(thread_id=target.id, ledger_id=opening.thread_id))
        await session.commit()
    sender = await app.users.profile("im", "bob")
    assert sender is not None
    async with (
        app.nerves.events.subscribe(UserTopic(alice.id)) as inherited,
        app.nerves.events.subscribe(UserTopic(bob.id)) as own,
    ):
        await app.threads.rename(target, "Inherited")
        assert held(inherited) == held(own) == []
        target = await app.threads.record_fork(
            source, target, sender=sender, title=title
        )
        notifications = held(own)
        assert len(notifications) == 2
        assert isinstance(notifications[0].event, ThreadMessageRecordedEvent)
        assert notifications[0].event.thread_id == target.id
        assert notifications[1] == Impulse(
            ThreadTitleChangedEvent(
                thread_id=target.id, title=title, updated_at=target.updated_at
            )
        )
        assert held(inherited) == []
        assert await app.threads.get(target.id, user_id=alice.id) is None
        assert await app.threads.get(target.id, user_id=bob.id) is not None
        await app.users.unlink_profile(bob, sender.id)
        await app.threads.rename(target, "After unlink")
        assert held(inherited) == held(own) == []


async def test_subthreads_do_not_publish_listing_changes(app: Octomate) -> None:
    alice = await a_user("alice", profiles={"im": "alice"})
    [opening] = await app.threads.record_inbounds([prompt("alice", "opening")])
    parent = await app.threads.ensure(
        ThreadKey(channel_tentacle_id="im", chat_type="group", chat_id="group")
    )
    async with app.nerves.events.subscribe(UserTopic(alice.id)) as live:
        child = await app.threads.open_sub_thread(parent)
        await app.threads.store_messages(
            [
                ThreadMessage(
                    thread_id=child.id,
                    sender_id=opening.sender_id,
                    direction="inbound",
                    actor_kind="human",
                    message_text="Child prompt",
                )
            ],
            child,
        )
        await app.threads.rename(child, "Child title")
        assert held(live) == []
        assert child.id in {
            row.id for row in await app.threads.list_thread(user_id=alice.id)
        }
        assert not (
            await app.threads.list_thread(
                ThreadQuery.model_validate(
                    {
                        "title": '{"contains":"Child title"}',
                        "parent_thread_id": '{"is_null":true}',
                    }
                ),
                user_id=alice.id,
            )
        ).items


@pytest.mark.parametrize("change", ["rename", "message"])
async def test_failed_commits_publish_nothing(
    app: Octomate, monkeypatch: pytest.MonkeyPatch, change: Literal["rename", "message"]
) -> None:
    alice = await a_user("alice", profiles={"im": "alice"})
    [opening] = await app.threads.record_inbounds([prompt("alice", "opening")])
    thread = await app.threads.ensure(KEY)
    async with app.nerves.events.subscribe(UserTopic(alice.id)) as live:
        with monkeypatch.context() as patch:
            patch.setattr(
                AsyncSession,
                "commit",
                AsyncMock(side_effect=RuntimeError("commit failed")),
            )
            operation = (
                app.threads.rename(thread, "Uncommitted")
                if change == "rename"
                else app.threads.store_messages(
                    [
                        ThreadMessage(
                            thread_id=thread.id,
                            sender_id=opening.sender_id,
                            direction="inbound",
                            actor_kind="human",
                        )
                    ],
                    thread,
                )
            )
            with pytest.raises(RuntimeError, match="commit failed"):
                await operation
        assert held(live) == []
    stored = await app.threads.get(thread.id)
    assert stored is not None
    assert stored.title == "opening"
    assert [message.id for message in stored.messages] == [opening.id]


async def test_token_events_do_not_query_visibility(
    app: Octomate, monkeypatch: pytest.MonkeyPatch
) -> None:
    lookup = AsyncMock(side_effect=AssertionError("token stream queried the database"))
    monkeypatch.setattr(AsyncSession, "scalars", lookup)
    async with app.nerves.events.subscribe(ThreadTopic(KEY)) as live:
        async with app.nerves.events.publish(KEY.address("alice")) as stream:
            for _ in range(3):
                await stream.send(
                    Impulse(
                        PartDeltaEvent(index=0, delta=TextPartDelta("word")),
                        KEY.address("alice"),
                    )
                )
        assert len(held(live)) == 3
    lookup.assert_not_called()
