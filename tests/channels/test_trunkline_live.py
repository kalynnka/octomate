"""A console watches a thread over the live socket, and what the nerve publishes
to the thread reaches it."""

from __future__ import annotations

import asyncio

import pytest
from pydantic_ai.messages import PartDeltaEvent, TextPartDelta
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.types import Message
from starlette.websockets import WebSocket
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config.channels import FastapiChannelConfig
from octomate.events import (
    ReflexAsleepEvent,
    RunEndedEvent,
    wire_event_adapter,
    wire_event_batch_adapter,
)
from octomate.nerve import EventTopic, Impulse, ThreadTopic, UserTopic
from octomate.schemas.events import MessageEvent
from octomate.schemas.segments import TextSegment
from octomate.schemas.thread import ThreadKey
from octomate.signals import DrivenAwakeSignal
from octomate.tentacles.fastapi import base as trunkline_base
from octomate.tentacles.fastapi.base import FastapiSiphon, FastapiTentacle
from tests.agent.core.test_inbound_run import WaitingAgent
from tests.support.nerve import kick_and_wait
from tests.support.users import a_user

KEY = ThreadKey(
    channel_tentacle_id="web", chat_type="thread", chat_id="lu", channel_thread_id="t1"
)
OTHER = ThreadKey(
    channel_tentacle_id="web", chat_type="thread", chat_id="lu", channel_thread_id="t2"
)
EVENT = PartDeltaEvent(index=0, delta=TextPartDelta(content_delta="hi"))


class ConsoleSocket:
    """A console's websocket as the server sees it: what the console sends is
    queued in, and what the server sends is kept."""

    def __init__(self) -> None:
        self.inbound: asyncio.Queue[Message] = asyncio.Queue()
        self.sent: list[Message] = []
        self.gone = False  # whether the peer is gone, so a send fails
        self.closed = asyncio.Event()  # set once the server closes the socket
        self.inbound.put_nowait({"type": "websocket.connect"})
        self.websocket = WebSocket(
            {"type": "websocket", "headers": []}, self.inbound.get, self.send
        )

    async def send(self, message: Message) -> None:
        if self.gone:
            raise OSError("connection reset")
        self.sent.append(message)
        if message["type"] == "websocket.close":
            self.closed.set()

    def leave(self) -> None:
        self.inbound.put_nowait({"type": "websocket.disconnect", "code": 1000})

    @property
    def events(self) -> list[object]:
        return [
            wire_event_adapter.validate_json(one["text"])
            for one in self.sent
            if one["type"] == "websocket.send"
        ]


async def streaming(
    socket: ConsoleSocket, topic: EventTopic
) -> tuple[Octomate, asyncio.Task[None]]:
    """A console watching `topic` through `socket`, subscribed and held."""
    octomate = Octomate()
    channel = FastapiTentacle(
        "web",
        octomate,
        config=FastapiChannelConfig(agents=["first"]),
        managers=octomate.managers,
    )
    assert isinstance(channel.siphon, FastapiSiphon)
    task = asyncio.create_task(channel.siphon.watch(socket.websocket, topic))
    # The fake socket never suspends, so one turn of the loop subscribes it.
    await asyncio.sleep(0)
    assert octomate.nerves.events.subscribers[topic]
    return octomate, task


async def test_a_threads_events_reach_its_socket() -> None:
    socket = ConsoleSocket()
    octomate, task = await streaming(socket, ThreadTopic(KEY))

    octomate.nerves.events.deliver(ThreadTopic(KEY), Impulse(EVENT, KEY.address("lu")))
    octomate.nerves.events.deliver(
        ThreadTopic(OTHER), Impulse(EVENT, OTHER.address("lu"))
    )
    # One turn of the loop pumps it down the socket.
    await asyncio.sleep(0)
    socket.leave()
    await task

    assert socket.events == [EVENT]
    assert octomate.nerves.events.subscribers == {}


async def test_socket_disconnect_does_not_cancel_a_running_reflex(
    in_memory_engine: AsyncEngine,
) -> None:
    user = await a_user("lu")
    host = Octomate()
    agent = host.connect(WaitingAgent(id="first"))
    channel = host.connect(
        FastapiTentacle(
            "web",
            host,
            config=FastapiChannelConfig(agents=[agent.id]),
            managers=host.managers,
        )
    )
    assert isinstance(channel.siphon, FastapiSiphon)
    signal = DrivenAwakeSignal(
        [
            MessageEvent(
                tentacle_id="web",
                chat_type="thread",
                chat_id="lu",
                channel_thread_id="t1",
                user_id="lu",
                sender=await host.users.link_verified_profile("web", "lu", user),
                segments=[TextSegment(data={"text": "work"})],
            )
        ]
    )
    async with channel:
        running = asyncio.create_task(kick_and_wait(host, signal))
        socket = ConsoleSocket()
        watching = asyncio.create_task(
            channel.siphon.watch(socket.websocket, ThreadTopic(KEY))
        )
        try:
            async with asyncio.timeout(5):
                await agent.entered.wait()
                socket.leave()
                await watching
                assert not running.done()
                assert KEY in host.active_reflexes
                assert not agent.closed.is_set()
                socket = ConsoleSocket()
                watching = asyncio.create_task(
                    channel.siphon.watch(socket.websocket, ThreadTopic(KEY))
                )
                await asyncio.sleep(0)
                agent.release.set()
                await running
                socket.leave()
                await watching
            assert agent.closed.is_set()
            assert [
                event.outcome
                for event in socket.events
                if isinstance(event, ReflexAsleepEvent)
            ] == ["completed"]
            assert (
                len(
                    [
                        event
                        for event in socket.events
                        if isinstance(event, RunEndedEvent)
                    ]
                )
                == 1
            )
        finally:
            agent.release.set()
            socket.leave()
            await asyncio.gather(running, watching, return_exceptions=True)


async def test_console_siphon_context_does_not_subscribe_without_a_socket() -> None:
    octomate = Octomate()
    channel = FastapiTentacle(
        "web",
        octomate,
        config=FastapiChannelConfig(agents=["first"]),
        managers=octomate.managers,
    )
    assert isinstance(channel.siphon, FastapiSiphon)
    async with channel.siphon as siphon:
        assert siphon is channel.siphon
        assert not octomate.nerves.events.subscribers
    assert not octomate.nerves.events.subscribers


async def test_a_console_that_is_gone_ends_quietly() -> None:
    socket = ConsoleSocket()
    octomate, task = await streaming(socket, ThreadTopic(KEY))
    socket.gone = True

    octomate.nerves.events.deliver(ThreadTopic(KEY), Impulse(EVENT, KEY.address("lu")))
    await asyncio.sleep(0)
    socket.leave()
    await task

    assert socket.events == []
    assert octomate.nerves.events.subscribers == {}


@pytest.mark.parametrize("replay", ["true", "batch"])
async def test_a_replaying_console_that_opens_during_a_kick_starts_after_its_last_ended_run(
    replay: trunkline_base.ReplayMode,
) -> None:
    octomate = Octomate()
    channel = FastapiTentacle(
        "web",
        octomate,
        config=FastapiChannelConfig(agents=["first"]),
        managers=octomate.managers,
    )
    assert isinstance(channel.siphon, FastapiSiphon)
    socket = ConsoleSocket()
    saved = PartDeltaEvent(index=0, delta=TextPartDelta(content_delta="saved"))
    retained = PartDeltaEvent(index=0, delta=TextPartDelta(content_delta=" there"))
    following = PartDeltaEvent(index=0, delta=TextPartDelta(content_delta="again"))
    async with (
        octomate.nerves.events.subscribe(ThreadTopic(KEY)) as routed,
        octomate.nerves.events.publish(KEY.address("lu"), retain=True) as impulses,
    ):
        for event in (saved, RunEndedEvent(), EVENT, retained):
            await impulses.send(Impulse(event, KEY.address("lu")))
            await routed.receive()
        task = asyncio.create_task(
            channel.siphon.watch(socket.websocket, ThreadTopic(KEY), replay=replay)
        )
        await asyncio.sleep(0)
        await impulses.send(Impulse(following, KEY.address("lu")))
        await routed.receive()
        # The individual replay yields once per retained event.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        socket.leave()
        await task

    if replay == "batch":
        _, batch, live = socket.sent
        assert wire_event_batch_adapter.validate_json(batch["text"]) == [
            EVENT,
            retained,
        ]
        assert wire_event_adapter.validate_json(live["text"]) == following
    else:
        assert socket.events == [EVENT, retained, following]


async def test_a_console_that_opens_during_a_kick_without_replay_reads_from_then_on() -> (
    None
):
    socket = ConsoleSocket()
    following = PartDeltaEvent(index=0, delta=TextPartDelta(content_delta="again"))
    octomate = Octomate()
    async with (
        octomate.nerves.events.subscribe(ThreadTopic(KEY)) as routed,
        octomate.nerves.events.publish(KEY.address("lu"), retain=True) as impulses,
    ):
        await impulses.send(Impulse(EVENT, KEY.address("lu")))
        await routed.receive()
        channel = FastapiTentacle(
            "web",
            octomate,
            config=FastapiChannelConfig(agents=["first"]),
            managers=octomate.managers,
        )
        assert isinstance(channel.siphon, FastapiSiphon)
        task = asyncio.create_task(
            channel.siphon.watch(socket.websocket, ThreadTopic(KEY))
        )
        await asyncio.sleep(0)
        await impulses.send(Impulse(following, KEY.address("lu")))
        await routed.receive()
        # One turn of the loop pumps it down the socket.
        await asyncio.sleep(0)
        socket.leave()
        await task

    assert socket.events == [following]


@pytest.mark.parametrize("topic", [ThreadTopic(KEY), UserTopic(uuid7())])
async def test_a_console_that_fell_behind_is_closed_to_read_the_thread_again(
    monkeypatch: pytest.MonkeyPatch, topic: EventTopic
) -> None:
    monkeypatch.setattr(trunkline_base, "CONSOLE_BACKLOG", 1)
    socket = ConsoleSocket()
    octomate, task = await streaming(socket, topic)

    # Nothing is read in between, so the second finds the backlog full.
    for _ in range(2):
        octomate.nerves.events.deliver(topic, Impulse(EVENT, KEY.address("lu")))
    await asyncio.wait_for(socket.closed.wait(), 1)
    socket.leave()
    await task

    assert socket.events == [EVENT]
    assert socket.sent[-1] == {
        "type": "websocket.close",
        "code": 1013,
        "reason": "fell behind",
    }
