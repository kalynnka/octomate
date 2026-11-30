"""What is published reaches the subscribers of its channel, its thread and the
thread the kick was asked on, each once, and waits for none."""

from __future__ import annotations

from typing import assert_type

import anyio
import pytest
from anyio.abc import ObjectReceiveStream, ObjectSendStream
from pydantic_ai.messages import PartDeltaEvent, TextPartDelta
from uuid_utils.compat import uuid7

from octomate.events import HabitatFailedEvent, HabitatProgressEvent, MessageSentEvent
from octomate.fibers import FiberError, MemoryFiber
from octomate.nerve import (
    ChannelTopic,
    HabitatTopic,
    Impulse,
    InvocationTopic,
    Nerve,
    ThreadTopic,
    UserTopic,
)
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.thread import ThreadKey
from octomate.signals import AsleepSignal, Signal
from tests.support.nerve import held

HERE = ChannelAddress("web", "thread", "lu", "lu", channel_thread_id="t1")
THERE = ChannelAddress("web", "thread", "lu", "lu", channel_thread_id="t2")
FAR = ChannelAddress("slack", "dm", "D1", "U1")
EVENT = PartDeltaEvent(index=0, delta=TextPartDelta(content_delta="hi"))
INVOCATION_ID = uuid7()
SIGNAL = AsleepSignal(invocation_id=INVOCATION_ID)
LATER = PartDeltaEvent(index=0, delta=TextPartDelta(content_delta="there"))


async def test_directed_delivery_requires_one_ready_receiver() -> None:
    nerve = Nerve[Signal]()
    topic = InvocationTopic(INVOCATION_ID)
    with pytest.raises(FiberError, match="exactly one"):
        nerve.dispatch(topic, SIGNAL)
    async with MemoryFiber[Signal]() as first, MemoryFiber[Signal]() as second:
        with nerve.accept(topic, first):
            nerve.dispatch(topic, SIGNAL)
            assert held(first) == [SIGNAL]
            with (
                nerve.accept(topic, second),
                pytest.raises(FiberError, match="exactly one"),
            ):
                nerve.dispatch(topic, SIGNAL)
            assert held(first) == []
            assert held(second) == []
            first.close()
            with pytest.raises(FiberError, match="exactly one"):
                nerve.dispatch(topic, SIGNAL)


async def test_directed_delivery_reports_a_full_receiver() -> None:
    nerve = Nerve[Signal]()
    topic = InvocationTopic(INVOCATION_ID)
    async with nerve.subscribe(topic, backlog=1) as receiver:
        nerve.dispatch(topic, SIGNAL)
        with pytest.raises(anyio.WouldBlock):
            nerve.dispatch(topic, SIGNAL)
        assert await receiver.receive() == SIGNAL


@pytest.mark.parametrize("supplied", [False, True])
async def test_specialized_nerve_preserves_fiber_and_stream_event_types(
    supplied: bool,
) -> None:
    nerve = Nerve[Impulse[PartDeltaEvent]]()
    topic = UserTopic(uuid7())
    async with (
        MemoryFiber[Impulse[PartDeltaEvent]]() as publisher,
        MemoryFiber[Impulse[PartDeltaEvent]]() as subscriber,
        nerve.subscribe(topic, fiber=subscriber if supplied else None) as events,
        nerve.publish(topic, fiber=publisher if supplied else None) as impulses,
    ):
        assert_type(events, ObjectReceiveStream[Impulse[PartDeltaEvent]])
        assert_type(impulses, ObjectSendStream[Impulse[PartDeltaEvent]])
        await impulses.send(Impulse(EVENT))
        received = await events.receive()
        assert_type(received.event, PartDeltaEvent)
        assert received.event == EVENT


async def test_an_impulse_reaches_its_channel_and_its_thread() -> None:
    nerve = Nerve()
    async with (
        nerve.subscribe(ChannelTopic("web")) as channel,
        nerve.subscribe(ThreadTopic(ThreadKey.model_validate(HERE))) as here,
        nerve.subscribe(ThreadTopic(ThreadKey.model_validate(THERE))) as there,
    ):
        async with nerve.publish(None) as impulses:
            await impulses.send(Impulse(EVENT, HERE))

        assert held(channel) == [Impulse(EVENT, HERE)]
        assert held(here) == [Impulse(EVENT, HERE)]
        assert held(there) == []
    assert nerve.subscribers == {}


async def test_an_impulse_on_the_asking_thread_is_heard_there_once() -> None:
    nerve = Nerve()
    asked = ThreadKey.model_validate(HERE)
    async with nerve.subscribe(ThreadTopic(asked)) as here:
        async with nerve.publish(HERE) as impulses:
            await impulses.send(Impulse(EVENT, HERE))

        assert held(here) == [Impulse(EVENT, HERE, origin=asked)]


async def test_the_asking_thread_hears_a_kick_wherever_it_goes() -> None:
    nerve = Nerve()
    asked = ThreadKey.model_validate(HERE)
    async with (
        nerve.subscribe(ThreadTopic(asked)) as asking,
        nerve.subscribe(ChannelTopic("slack")) as far,
    ):
        async with nerve.publish(HERE) as impulses:
            await impulses.send(Impulse(EVENT, FAR))
            await impulses.send(Impulse(EVENT))

        moved = Impulse(EVENT, FAR, origin=asked)
        assert held(asking) == [moved, Impulse(EVENT, origin=asked)]
        # A channel hears only what happens at its addresses.
        assert held(far) == [moved]


async def test_a_private_impulse_is_heard_only_where_it_lands() -> None:
    nerve = Nerve()
    sent = Impulse(MessageSentEvent(segments=[]), FAR, private=True)
    async with (
        nerve.subscribe(ThreadTopic(ThreadKey.model_validate(HERE))) as asking,
        nerve.subscribe(ThreadTopic(ThreadKey.model_validate(FAR))) as dm,
    ):
        async with nerve.publish(HERE) as impulses:
            await impulses.send(sent)

        assert [impulse.event for impulse in held(dm)] == [sent.event]
        assert held(asking) == []


async def test_a_reader_past_its_backlog_reads_what_was_held_and_ends() -> None:
    nerve = Nerve()
    async with nerve.subscribe(
        ThreadTopic(ThreadKey.model_validate(HERE)), backlog=2
    ) as behind:
        for _ in range(3):
            nerve.deliver(
                ThreadTopic(ThreadKey.model_validate(HERE)),
                Impulse(EVENT, HERE),
            )

        assert [impulse async for impulse in behind] == [Impulse(EVENT, HERE)] * 2


def test_delivering_where_nobody_subscribes_is_nothing() -> None:
    Nerve().deliver(ChannelTopic("web"), Impulse(EVENT, HERE))


async def test_a_replaying_thread_reader_starts_with_what_a_retaining_publisher_said() -> (
    None
):
    nerve = Nerve()
    thread = ThreadTopic(ThreadKey.model_validate(HERE))
    async with (
        nerve.subscribe(ChannelTopic("web")) as routed,
        nerve.publish(HERE, retain=True) as impulses,
    ):
        await impulses.send(Impulse(EVENT, HERE))
        await routed.receive()
        async with (
            nerve.subscribe(thread, replay=0) as late,
            nerve.subscribe(thread) as fresh,
        ):
            await impulses.send(Impulse(LATER, HERE))
            await routed.receive()

            assert [impulse.event for impulse in held(late)] == [EVENT, LATER]
            assert [impulse.event for impulse in held(fresh)] == [LATER]


async def test_a_replaying_reader_starts_past_the_offset_it_names() -> None:
    nerve = Nerve()
    thread = ThreadTopic(ThreadKey.model_validate(HERE))
    async with (
        nerve.subscribe(ChannelTopic("web")) as routed,
        nerve.publish(HERE, retain=True) as impulses,
    ):
        for event in (EVENT, LATER, EVENT):
            await impulses.send(Impulse(event, HERE))
            await routed.receive()

        assert [impulse.event for impulse in nerve.retained[thread]] == [
            EVENT,
            LATER,
            EVENT,
        ]
        async with nerve.subscribe(thread, replay=1) as late:
            assert [impulse.event for impulse in held(late)] == [LATER, EVENT]
        async with nerve.subscribe(thread, replay=3) as late:
            assert held(late) == []


async def test_a_replay_is_read_one_impulse_at_a_time() -> None:
    nerve = Nerve()
    thread = ThreadTopic(ThreadKey.model_validate(HERE))
    async with (
        nerve.subscribe(ChannelTopic("web")) as routed,
        nerve.publish(HERE, retain=True) as impulses,
    ):
        for event in (EVENT, LATER):
            await impulses.send(Impulse(event, HERE))
            await routed.receive()
        async with nerve.subscribe(thread, replay=0) as late:
            await impulses.send(Impulse(EVENT, HERE))
            await routed.receive()

            assert [(await late.receive()).event for _ in range(3)] == [
                EVENT,
                LATER,
                EVENT,
            ]


async def test_only_what_reaches_the_asking_thread_is_kept_for_it() -> None:
    nerve = Nerve()
    async with (
        nerve.subscribe(ChannelTopic("web")) as routed,
        nerve.publish(HERE, retain=True) as impulses,
    ):
        await impulses.send(Impulse(EVENT, THERE, private=True))
        await routed.receive()
        await impulses.send(Impulse(LATER, THERE))
        await routed.receive()

        assert [
            impulse.event
            for impulse in nerve.retained[ThreadTopic(ThreadKey.model_validate(HERE))]
        ] == [LATER]
        assert ThreadTopic(ThreadKey.model_validate(THERE)) not in nerve.retained


async def test_a_supplied_fiber_cannot_replay() -> None:
    nerve = Nerve()
    async with MemoryFiber[Impulse]() as fiber:
        with pytest.raises(ValueError, match="cannot replay"):
            async with nerve.subscribe(
                ThreadTopic(ThreadKey.model_validate(HERE)), fiber=fiber, replay=0
            ):
                pass


async def test_a_retaining_publisher_keeps_nothing_past_its_block() -> None:
    nerve = Nerve()
    thread = ThreadTopic(ThreadKey.model_validate(HERE))
    async with nerve.publish(HERE, retain=True) as impulses:
        await impulses.send(Impulse(EVENT, HERE))

    assert nerve.retained == {}
    async with nerve.subscribe(thread, replay=0) as late:
        assert held(late) == []


async def test_a_publisher_that_does_not_retain_is_not_replayed() -> None:
    nerve = Nerve()
    async with (
        nerve.subscribe(ChannelTopic("web")) as routed,
        nerve.publish(HERE) as impulses,
    ):
        await impulses.send(Impulse(EVENT, HERE))
        await routed.receive()
        async with nerve.subscribe(
            ThreadTopic(ThreadKey.model_validate(HERE)), replay=0
        ) as late:
            assert held(late) == []


async def test_retaining_publishers_on_one_thread_keep_in_one_stream_until_the_last_closes() -> (
    None
):
    nerve = Nerve()
    thread = ThreadTopic(ThreadKey.model_validate(HERE))
    async with nerve.subscribe(ChannelTopic("web")) as routed:
        ending = nerve.publish(HERE, retain=True)
        first = await ending.__aenter__()
        await first.send(Impulse(EVENT, HERE))
        await routed.receive()
        async with nerve.publish(HERE, retain=True) as following:
            await following.send(Impulse(LATER, HERE))
            await routed.receive()
            await first.send(Impulse(EVENT, HERE))
            await routed.receive()
            await ending.__aexit__(None, None, None)

            async with nerve.subscribe(thread, replay=0) as late:
                assert [impulse.event for impulse in held(late)] == [
                    EVENT,
                    LATER,
                    EVENT,
                ]
    assert nerve.retained == {}
    assert nerve.retaining == {}


async def test_the_replay_does_not_count_against_the_backlog() -> None:
    nerve = Nerve()
    async with (
        nerve.subscribe(ChannelTopic("web")) as routed,
        nerve.publish(HERE, retain=True) as impulses,
    ):
        for _ in range(3):
            await impulses.send(Impulse(EVENT, HERE))
            await routed.receive()
        async with nerve.subscribe(
            ThreadTopic(ThreadKey.model_validate(HERE)), backlog=1, replay=0
        ) as late:
            await impulses.send(Impulse(LATER, HERE))
            await routed.receive()

            assert [impulse.event for impulse in held(late)] == [EVENT] * 3 + [LATER]


async def test_multiple_publications_notify_only_the_chosen_user_topics() -> None:
    nerve = Nerve()
    alice, bob, carol = uuid7(), uuid7(), uuid7()
    notification = Impulse(EVENT)
    address = ChannelAddress(alice.hex, "thread", str(bob), str(bob))
    async with (
        nerve.subscribe(UserTopic(alice)) as first,
        nerve.subscribe(UserTopic(alice)) as second,
        nerve.subscribe(UserTopic(bob)) as other,
        nerve.subscribe(UserTopic(carol)) as another_recipient,
        nerve.subscribe(ChannelTopic(alice.hex)) as channel,
        nerve.subscribe(ThreadTopic(ThreadKey.model_validate(HERE))) as asking,
    ):
        nerve.deliver(UserTopic(alice), notification)
        nerve.deliver(UserTopic(carol), notification)
        nerve.deliver(ChannelTopic(alice.hex), Impulse(EVENT, address))

        assert held(first) == [notification]
        assert held(second) == [notification]
        assert held(other) == []
        assert held(another_recipient) == [notification]
        assert held(channel) == [Impulse(EVENT, address)]
        assert held(asking) == []
    assert nerve.subscribers == {}


async def test_publication_uses_only_the_topic_regardless_of_routing_metadata() -> None:
    nerve = Nerve()
    user_id = uuid7()
    asked = ThreadKey.model_validate(HERE)
    impulse = Impulse(EVENT, FAR, private=True, origin=asked)
    async with (
        nerve.subscribe(UserTopic(user_id)) as user,
        nerve.subscribe(ThreadTopic(asked)) as asking,
        nerve.subscribe(ThreadTopic(ThreadKey.model_validate(FAR))) as destination,
        nerve.subscribe(ChannelTopic(FAR.channel_tentacle_id)) as channel,
    ):
        nerve.deliver(UserTopic(user_id), impulse)

        assert held(user) == [impulse]
        assert held(destination) == []
        assert held(asking) == []
        assert held(channel) == []

        nerve.deliver(ThreadTopic(asked), impulse)
        nerve.deliver(ThreadTopic(asked), impulse)
        assert held(asking) == [impulse, impulse]
        assert held(user) == []
        assert held(destination) == []
        assert held(channel) == []


async def test_user_notifications_share_backlog_and_no_replay_behavior() -> None:
    nerve = Nerve()
    user_id = uuid7()
    notification = Impulse(EVENT)
    nerve.deliver(UserTopic(user_id), notification)
    async with (
        nerve.subscribe(UserTopic(user_id), backlog=1) as behind,
        nerve.subscribe(UserTopic(user_id)) as current,
    ):
        assert held(behind) == []
        assert held(current) == []
        for _ in range(3):
            nerve.deliver(UserTopic(user_id), notification)
        assert [impulse async for impulse in behind] == [notification]
        assert held(current) == [notification] * 3
    assert nerve.subscribers == {}
    async with nerve.subscribe(UserTopic(user_id)) as reopened:
        assert held(reopened) == []


async def test_publisher_buffers_1024_and_drains_without_waiting_for_readers() -> None:
    nerve = Nerve()
    sent = [
        Impulse(PartDeltaEvent(index=index, delta=TextPartDelta(str(index))), HERE)
        for index in range(1025)
    ]
    async with (
        nerve.subscribe(ThreadTopic(ThreadKey.model_validate(HERE))) as here,
        nerve.subscribe(ChannelTopic("web"), backlog=2) as behind,
    ):
        async with nerve.publish(None) as impulses:
            assert isinstance(impulses, MemoryFiber)
            for impulse in sent[:-1]:
                impulses.send_nowait(impulse)
            with pytest.raises(anyio.WouldBlock):
                impulses.send_nowait(sent[-1])
            await impulses.send(sent[-1])

        assert held(here) == sent
        assert [impulse async for impulse in behind] == sent[:2]
        with pytest.raises(anyio.ClosedResourceError):
            await impulses.send(sent[-1])


async def test_topic_publisher_preserves_impulses_and_drains_on_exit() -> None:
    nerve = Nerve()
    topic = HabitatTopic(uuid7())
    sent = Impulse(
        EVENT,
        HERE,
        private=True,
        origin=ThreadKey.model_validate(THERE),
    )
    async with (
        nerve.subscribe(topic) as events,
        nerve.subscribe(ChannelTopic("web")) as channel,
    ):
        async with nerve.publish(topic) as impulses:
            await impulses.send(sent)
        assert held(events) == [sent]
        assert held(channel) == []
    assert not nerve.subscribers


async def test_habitat_lifecycle_events_share_the_same_subscribers() -> None:
    nerve = Nerve()
    topic = HabitatTopic(uuid7())
    sent: list[Impulse] = [
        Impulse(
            HabitatProgressEvent(
                user_id=topic.user_id,
                habitat="local",
                name="local",
                sequence=1,
                phase="preparing",
            )
        ),
        Impulse(
            HabitatFailedEvent(
                user_id=topic.user_id,
                habitat="local",
                name="local",
                sequence=2,
                message="failed",
            )
        ),
    ]
    for impulse in sent:
        nerve.deliver(topic, impulse)
    async with (
        nerve.subscribe(topic) as first,
        nerve.subscribe(topic) as second,
        nerve.subscribe(UserTopic(topic.user_id)) as ui,
    ):
        assert held(first) == []
        assert held(second) == []
        async with nerve.publish(topic) as publisher:
            for impulse in sent:
                await publisher.send(impulse)
        assert held(first) == sent
        assert held(second) == sent
        assert held(ui) == []
    async with nerve.publish(topic) as publisher:
        await publisher.send(sent[0])


async def test_habitat_overflow_disconnects_only_the_slow_subscriber() -> None:
    nerve = Nerve()
    topic = HabitatTopic(uuid7())
    sent = [Impulse(EVENT), Impulse(EVENT)]
    async with (
        nerve.subscribe(topic, backlog=1) as behind,
        nerve.subscribe(topic) as current,
    ):
        for impulse in sent:
            nerve.deliver(topic, impulse)
        assert [item async for item in behind] == sent[:1]
        assert held(current) == sent
        nerve.deliver(topic, sent[0])
        assert await current.receive() == sent[0]


@pytest.mark.parametrize("routed", [False, True])
async def test_supplied_memory_fibers_use_the_same_api_and_remain_caller_owned(
    routed: bool,
) -> None:
    nerve = Nerve()
    topic = ChannelTopic("web")
    publisher = MemoryFiber[Impulse]()
    subscriber = MemoryFiber[Impulse]()
    sent = Impulse(EVENT, HERE, private=True)
    expected = (
        Impulse(EVENT, HERE, private=True, origin=ThreadKey.model_validate(HERE))
        if routed
        else sent
    )
    try:
        async with (
            nerve.subscribe(topic, fiber=subscriber) as events,
            nerve.publish(HERE if routed else topic, fiber=publisher),
        ):
            await publisher.send(sent)
            assert await events.receive() == expected
        assert not publisher.closed
        assert not subscriber.closed
        assert not nerve.subscribers
        nerve.deliver(topic, sent)
        assert held(subscriber) == []
        await publisher.send(sent)
        assert await publisher.receive() == sent
    finally:
        publisher.close()
        subscriber.close()


async def test_a_signal_reaches_the_subscribers_of_its_topic() -> None:
    signals = Nerve[Signal]()
    topic = ThreadTopic(ThreadKey.model_validate(HERE))
    first, second, other = (MemoryFiber[Signal]() for _ in range(3))
    with (
        signals.accept(topic, first),
        signals.accept(topic, second),
        signals.accept(ThreadTopic(ThreadKey.model_validate(THERE)), other),
    ):
        signals.deliver(topic, SIGNAL)
        assert held(first) == [SIGNAL]
        assert held(second) == [SIGNAL]
        assert held(other) == []
    assert not signals.subscribers
    # Leaving keeps each fiber open for its owner.
    assert [first.closed, second.closed, other.closed] == [False] * 3
    first.close()
    second.close()
    other.close()
