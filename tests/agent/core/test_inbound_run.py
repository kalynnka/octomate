"""The receiving tentacle owns execution while one kick spans agent handoffs."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import TracebackType
from typing import Literal
from unittest.mock import AsyncMock

import pytest
from pydantic import UUID7, AwareDatetime
from pydantic_ai._utils import now_utc
from pydantic_ai.messages import UserContent
from pydantic_ai.tools import DeferredToolResults
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import ChannelConfig, ChannelStreamConfig, OctomateConfig
from octomate.config.habitat import NativeHabitatConfig
from octomate.database import async_session
from octomate.events import (
    ReflexAsleepEvent,
    ReflexAwakeEvent,
    RunErrorEvent,
    RunReadyEvent,
    RunStartedEvent,
)
from octomate.fibers import FiberError, MemoryFiber
from octomate.managers.gateway import OctomateSession
from octomate.managers.invocation import Interruption, Invocation
from octomate.nerve import AgentTopic, Impulse, InvocationTopic, ThreadTopic, Topic
from octomate.reflex.state import (
    ActiveReflex,
    ReflexDeps,
    ReflexGraphResult,
    ReflexState,
)
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.events import MessageEvent
from octomate.schemas.segments import FileSegment, StoredFileData, TextSegment
from octomate.schemas.thread import Kick, Thread, ThreadCursor, ThreadKey, ThreadMessage
from octomate.schemas.triage import SummonDecision
from octomate.schemas.user import HabitatPreferences, UserProfile
from octomate.signals import (
    AsleepSignal,
    AwakeSignal,
    ContinueSignal,
    DrivenAwakeSignal,
    NudgeSignal,
    Signal,
    signal_adapter,
)
from octomate.tentacles.channel import ChannelOutput
from octomate.tentacles.deferred import DeferredSuspender
from octomate.tentacles.stream import ReactStreamEvent
from octomate.types.model import ModelCatalog
from octomate.types.threads import KickOutcome
from tests.channels.slack.fakes import FakeSlackInk, slack_channel
from tests.support.agents import FakeAgent
from tests.support.channels import FakeChannelTentacle, MainOnlyChannelTentacle
from tests.support.nerve import held, kick_and_wait, listening, publish_signal
from tests.support.users import a_user

ADDRESS = ChannelAddress("im", "dm", "alice", "alice")


@dataclass
class WaitingAgent(FakeAgent):
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    before_ready: asyncio.Event | None = None
    release: asyncio.Event = field(default_factory=asyncio.Event)
    closed: asyncio.Event = field(default_factory=asyncio.Event)
    fail: bool = False
    fail_on_resume: bool = False
    wait_on_resume: bool = False
    resumed: asyncio.Event = field(default_factory=asyncio.Event)
    received: asyncio.Queue[tuple[Invocation, str | list[UserContent]]] = field(
        default_factory=asyncio.Queue
    )

    async def steer(
        self, invocation: Invocation, prompt: str | list[UserContent]
    ) -> bool:
        await self.received.put((invocation, prompt))
        return True

    async def reception(
        self,
        conversation_address: ChannelAddress,
        *,
        deferred_tool_results: DeferredToolResults | None,
        deferred_suspender: DeferredSuspender | None,
        session: OctomateSession | None,
    ) -> AsyncGenerator[ReactStreamEvent[ChannelOutput]]:
        try:
            self.entered.set()
            if self.wait_on_resume and deferred_tool_results is not None:
                self.release.clear()
                self.resumed.set()
            control = self.turns[-1].invocation.interruption
            stopped = asyncio.Event()

            async def interrupt() -> None:
                stopped.set()

            async with control.handling(interrupt):
                if self.before_ready is not None:
                    await self.before_ready.wait()
                yield RunReadyEvent()
                waiters = [
                    asyncio.create_task(self.release.wait()),
                    asyncio.create_task(stopped.wait()),
                ]
                try:
                    await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for waiter in waiters:
                        waiter.cancel()
                    await asyncio.gather(*waiters, return_exceptions=True)
            control.check()
            if self.fail or (self.fail_on_resume and deferred_tool_results is not None):
                raise RuntimeError("receiver failed")
            async for event in super().reception(
                conversation_address,
                deferred_tool_results=deferred_tool_results,
                deferred_suspender=deferred_suspender,
                session=session,
            ):
                yield event
        finally:
            self.closed.set()


@pytest.fixture
async def host(in_memory_engine) -> Octomate:
    app = Octomate(
        config=OctomateConfig(
            habitats={"native": NativeHabitatConfig(), "other": NativeHabitatConfig()}
        )
    )
    await a_user("alice", profiles={"im": "alice"})
    app.connect(
        FakeAgent(
            id="first",
            reception_summon=SummonDecision(
                agent_id="second",
                model="test",
                reason="Handoff",
                hint="Continue",
                brief="Finish the work",
            ),
        )
    )
    app.connect(WaitingAgent(id="second"))
    app.connect(
        FakeChannelTentacle(
            config=ChannelConfig(
                type="fake",
                stream=ChannelStreamConfig(enabled=False),
                agents=["first", "second"],
            )
        )
    )
    return app


@pytest.fixture
async def signal(host: Octomate) -> DrivenAwakeSignal:
    profile = await host.users.profile("im", "alice")
    assert profile is not None
    return DrivenAwakeSignal(
        [
            MessageEvent(
                tentacle_id="im",
                chat_type="dm",
                chat_id="alice",
                user_id="alice",
                sender=profile,
                segments=[TextSegment(data={"text": "Start"})],
            )
        ]
    )


@asynccontextmanager
async def running_turn(
    host: Octomate, signal: DrivenAwakeSignal
) -> AsyncGenerator[WaitingAgent]:
    agent = host.agents["second"]
    assert isinstance(agent, WaitingAgent)
    thread = ThreadKey.model_validate(ADDRESS)
    async with (
        listening(host),
        host.nerves.events.subscribe(ThreadTopic(thread)) as events,
        asyncio.timeout(5),
    ):
        await publish_signal(host, signal)
        async for impulse in events:
            if isinstance(impulse.event, RunReadyEvent):
                break
        yield agent
        agent.release.set()
        async for impulse in events:
            if isinstance(impulse.event, ReflexAsleepEvent):
                assert impulse.event.outcome == "completed"
                break
        for run in agent.turns:
            assert (
                InvocationTopic(run.invocation.id)
                not in host.nerves.signals.subscribers
            )


def message(name: str, text: str) -> MessageEvent:
    return MessageEvent(
        tentacle_id="im",
        chat_type="dm",
        chat_id="alice",
        user_id=name.lower(),
        sender=UserProfile(name=name, channel_user_id=name.lower()),
        segments=[TextSegment(data={"text": text})],
    )


async def nudge(host: Octomate, *events: MessageEvent) -> None:
    rows = await host.threads.record_inbounds(list(events))
    await publish_signal(
        host, DrivenAwakeSignal([events[-1]], trigger_message=rows[-1])
    )


@pytest.fixture
def targeted(host: Octomate, monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    committed = asyncio.Event()
    advance = host.threads.advance_cursor

    async def advance_cursor(
        thread: Thread, *, position: UUID7 | None = None, target: UUID7 | None = None
    ) -> None:
        await advance(thread, position=position, target=target)
        if target is not None:
            committed.set()

    monkeypatch.setattr(host.threads, "advance_cursor", advance_cursor)
    return committed


async def accepted_nudge(
    host: Octomate, agent: WaitingAgent
) -> tuple[Invocation, str | list[UserContent]]:
    invocation, prompt = await agent.received.get()
    # The agent observes the prompt just before React commits its position.
    thread = await host.threads.get(invocation.thread_id, with_messages=False)
    assert thread is not None
    async with host.threads.lock(thread.key), async_session() as session:
        cursor = await session.get(ThreadCursor, thread.parent_thread_id or thread.id)
        assert cursor is not None
        assert cursor.target is not None
        assert cursor.position == cursor.target
    return invocation, prompt


async def test_ready_turn_leaves_only_later_input_pending(
    host: Octomate, signal: DrivenAwakeSignal
) -> None:
    followup = signal.messages[0].model_copy(
        update={"segments": [TextSegment(data={"text": "Later"})]}
    )
    opening, later = await host.threads.record_inbounds([*signal.messages, followup])
    thread = await host.threads.ensure(ADDRESS)
    await host.threads.advance_cursor(thread, target=later.id)
    signal = DrivenAwakeSignal(
        signal.messages, trigger_message=opening, agent_id="second"
    )
    async with running_turn(host, signal) as agent:
        assert agent.turns[0].source_thread_message_ids == [opening.id]
        pending = await host.threads.pending_prompt_messages(thread, agent.id)
        assert [message.id for message in pending] == [later.id]
    first, followup_run = agent.turns
    assert followup_run.conversation_id == first.conversation_id
    assert followup_run.source_thread_message_ids == [later.id]
    assert await host.threads.pending_prompt_messages(thread, agent.id) == []


async def test_ready_agent_without_steering_declines_nudges(
    host: Octomate, signal: DrivenAwakeSignal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr(WaitingAgent, "steer")
    async with running_turn(host, signal) as agent:
        [run] = agent.turns
        assert InvocationTopic(run.invocation.id) in host.nerves.signals.subscribers
        assert await agent.steer(run.invocation, "Later") is False


async def test_nudge_requires_a_persisted_trigger_before_admission(
    host: Octomate, signal: DrivenAwakeSignal, targeted: asyncio.Event
) -> None:
    async with running_turn(host, signal) as agent:
        with pytest.raises(ValueError, match="persisted trigger"):
            await agent.siphon.reflex(
                signal, origin=ADDRESS, interruption=Interruption()
            )
        assert not targeted.is_set()
        assert agent.received.empty()
    assert len(agent.turns) == 1


async def test_two_messages_before_admission_wake_only_once(host: Octomate) -> None:
    receiver = host.agents["second"]
    assert isinstance(receiver, WaitingAgent)
    channel = host.channels["im"]
    assert isinstance(channel, FakeChannelTentacle)
    key = ThreadKey.model_validate(ADDRESS)
    entry = AgentTopic("first")
    # Buffer both messages before the agent can admit either one.
    async with MemoryFiber[Signal]() as inbox:
        with host.nerves.signals.accept(entry, inbox):
            for text in ("Start", "Follow up"):
                await channel.ingest(
                    {
                        "message_id": text,
                        "chat_id": "alice",
                        "user_id": "alice",
                        "chat_type": "dm",
                        "segments": [TextSegment(data={"text": text})],
                    }
                )
        first, second = inbox.receive_nowait(), inbox.receive_nowait()
    assert key not in host.active_reflexes
    async with (
        listening(host),
        host.nerves.events.subscribe(ThreadTopic(key)) as events,
        asyncio.timeout(5),
    ):
        host.nerves.signals.dispatch(entry, first)
        host.nerves.signals.dispatch(entry, second)
        invocation, prompt = await accepted_nudge(host, receiver)
        assert invocation == receiver.turns[0].invocation
        assert isinstance(prompt, str)
        assert prompt.endswith("\nFollow up")
        receiver.release.set()
        wakes = 0
        async for impulse in events:
            if isinstance(impulse.event, ReflexAwakeEvent):
                wakes += 1
            if isinstance(impulse.event, ReflexAsleepEvent):
                assert impulse.event.outcome == "completed"
                break
    assert wakes == 1
    assert len(receiver.turns) == 1


@pytest.mark.parametrize(
    ("channel_type", "handoff"), [("channel", False), ("im", False), ("channel", True)]
)
async def test_reply_steers_the_opening_turn_in_a_platform_thread(
    host: Octomate, channel_type: str, handoff: bool
) -> None:
    await a_user("slack-owner", profiles={"slack": "U1"})
    agent = host.agents["second"]
    assert isinstance(agent, WaitingAgent)
    channel = host.connect(slack_channel(FakeSlackInk(), host.deferred_actions))
    channel.config.agents = ["first", "second"] if handoff else ["second"]
    channel.self_profile = UserProfile(channel_user_id="UBOT")
    channel.user_profiles = {}
    group = channel_type == "channel"
    chat = "C1" if group else "D1"
    root = "1710000000.000100"
    second = "1710000000.000150"
    origin = ThreadKey(
        channel_tentacle_id="slack", chat_type="group" if group else "dm", chat_id=chat
    )
    async with (
        listening(host),
        host.nerves.events.subscribe(ThreadTopic(origin)) as events,
        asyncio.timeout(5),
    ):
        for timestamp, text in [(root, "Start"), (second, "Separate task")]:
            await channel.ingest(
                {
                    "channel": chat,
                    "channel_type": channel_type,
                    "user": "U1",
                    "ts": timestamp,
                    "text": f"<@UBOT> {text}" if group else text,
                }
            )
        awake: set[ThreadKey] = set()
        ready = 0
        async for impulse in events:
            if isinstance(impulse.event, ReflexAwakeEvent):
                assert impulse.address is not None
                awake.add(impulse.address.key)
            if isinstance(impulse.event, RunReadyEvent):
                ready += 1
            if ready == 2:
                break
        runs = {turn.address.channel_thread_id: turn for turn in agent.turns}
        run = runs[root]
        thread = run.address.key
        other = runs[second].address.key
        assert awake == set(host.active_reflexes) == {thread, other}
        await channel.ingest(
            {
                "channel": chat,
                "channel_type": channel_type,
                "user": "U1",
                "ts": "1710000000.000200",
                "thread_ts": root,
                "text": "Focus on the API",
            }
        )
        invocation, prompt = await accepted_nudge(host, agent)
        assert invocation is run.invocation
        assert isinstance(prompt, str)
        assert prompt.endswith("\nFocus on the API")
        assert host.interrupt_thread(thread)
        async for impulse in events:
            if isinstance(impulse.event, ReflexAsleepEvent):
                assert impulse.event.outcome == "cancelled"
                break
        assert list(host.active_reflexes) == [other]
        agent.release.set()
        async for impulse in events:
            if isinstance(impulse.event, ReflexAsleepEvent):
                assert impulse.event.outcome == "completed"
                break
    assert len(agent.turns) == 2
    assert not host.active_reflexes


async def test_flat_group_steers_only_on_an_owner_message(in_memory_engine) -> None:
    host = Octomate()
    for name in ("alice", "bob"):
        await a_user(name, profiles={"im": name})
    agent = host.connect(WaitingAgent())
    channel = host.connect(
        MainOnlyChannelTentacle(
            config=ChannelConfig(type="fake", agents=[agent.id], mention_only=False)
        )
    )
    group = ThreadKey(channel_tentacle_id="im", chat_type="group", chat_id="room")
    async with (
        listening(host),
        host.nerves.events.subscribe(ThreadTopic(group)) as events,
        asyncio.timeout(5),
    ):
        for sender, text in [("alice", "Start"), ("bob", "B111"), ("alice", "A222")]:
            await channel.ingest(
                {
                    "chat_type": "group",
                    "chat_id": "room",
                    "message_id": text,
                    "user_id": sender,
                    "segments": [TextSegment(data={"text": text})],
                }
            )
            if text == "Start":
                await agent.entered.wait()
        invocation, prompt = await accepted_nudge(host, agent)
        assert invocation is agent.turns[0].invocation
        assert isinstance(prompt, str)
        assert "Start" not in prompt
        assert prompt.index("B111") < prompt.index("A222")
        agent.release.set()
        async for impulse in events:
            if isinstance(impulse.event, ReflexAsleepEvent):
                assert impulse.event.outcome == "completed"
                break
    assert len(agent.turns) == 1
    assert agent.received.empty()


@pytest.mark.parametrize(
    "origin",
    [ADDRESS, ChannelAddress("im", "group", "other", "alice")],
    ids=["previous-reflex", "other-thread"],
)
async def test_nudge_during_startup_waits_for_readiness(
    host: Octomate,
    signal: DrivenAwakeSignal,
    targeted: asyncio.Event,
    origin: ChannelAddress,
) -> None:
    receiver = host.agents["second"]
    assert isinstance(receiver, WaitingAgent)
    receiver.before_ready = asyncio.Event()
    topic = ThreadTopic(ThreadKey.model_validate(ADDRESS))
    async with (
        listening(host),
        host.nerves.events.subscribe(topic) as events,
        asyncio.timeout(5),
    ):
        await publish_signal(host, signal)
        await receiver.entered.wait()
        await nudge(host, message("Alice", "Early"))
        await targeted.wait()
        async with host.nerves.events.publish(origin) as publisher:
            await publisher.send(Impulse(ReflexAsleepEvent(outcome="failed"), ADDRESS))
        assert isinstance(held(events)[-1].event, ReflexAsleepEvent)
        receiver.before_ready.set()
        [run] = receiver.turns
        assert await accepted_nudge(host, receiver) == (
            run.invocation,
            "Alice (alice, user:alice):\nEarly",
        )
        receiver.release.set()
        async for impulse in events:
            if isinstance(impulse.event, ReflexAsleepEvent):
                assert impulse.event.outcome == "completed"
                break
    assert receiver.turns == [run]


async def test_nudges_reach_the_running_invocation_in_order(
    host: Octomate, signal: DrivenAwakeSignal
) -> None:
    async with running_turn(host, signal) as agent:
        [run] = agent.turns
        for first, second in (("B111", "A222"), ("B222", "A333")):
            await nudge(host, message("Bob", first), message("Alice", second))
            assert await accepted_nudge(host, agent) == (
                run.invocation,
                f"Bob (bob):\n{first}\n\nAlice (alice, user:alice):\n{second}",
            )
        assert run.prompt == "Finish the work"


async def test_nudges_through_the_same_target_deliver_one_prompt(
    host: Octomate, signal: DrivenAwakeSignal, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running_turn(host, signal) as agent:
        [run] = agent.turns
        thread = await host.threads.ensure(ADDRESS)
        first, second, later = await host.threads.record_inbounds(
            [
                message("Alice", "First"),
                message("Alice", "Second"),
                message("Bob", "Later"),
            ]
        )
        await host.threads.advance_cursor(thread, target=first.id)
        await host.threads.advance_cursor(thread, target=second.id)
        read = host.threads.pending_prompt_messages
        drained = asyncio.Event()

        async def pending(thread: Thread, active_agent_id: str) -> list[ThreadMessage]:
            rows = await read(thread, active_agent_id)
            if not rows:
                drained.set()
            return rows

        monkeypatch.setattr(host.threads, "pending_prompt_messages", pending)
        topic = InvocationTopic(run.invocation.id)
        host.nerves.signals.dispatch(topic, NudgeSignal())
        host.nerves.signals.dispatch(topic, NudgeSignal())
        await drained.wait()
        assert await agent.received.get() == (
            run.invocation,
            "Alice (alice, user:alice):\nFirst\n\nAlice (alice, user:alice):\nSecond",
        )
        assert agent.received.empty()
        remaining = await read(thread, agent.id, trigger_message_id=later.id)
        assert [row.id for row in remaining] == [later.id]


async def test_nudge_prepares_attachments_in_the_running_invocation(
    host: Octomate, signal: DrivenAwakeSignal, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running_turn(host, signal) as agent:
        [run] = agent.turns
        followup = message("Alice", "Look")
        file_id = uuid7()
        followup.segments.append(FileSegment(data=StoredFileData(file_id=file_id)))
        prepare = AsyncMock(return_value=["prepared attachment"])
        monkeypatch.setattr(host.threads, "prepare_prompt", prepare)
        await nudge(host, followup)
        assert await accepted_nudge(host, agent) == (
            run.invocation,
            ["prepared attachment"],
        )
        prepare.assert_awaited_once_with(
            f"Alice (alice, user:alice):\nLook\n[file: {file_id}]",
            [file_id],
            invocation=run.invocation,
        )


@pytest.mark.parametrize("fails", [False, True])
async def test_rejected_nudge_leaves_input_pending_for_the_next_nudge(
    host: Octomate,
    signal: DrivenAwakeSignal,
    monkeypatch: pytest.MonkeyPatch,
    fails: bool,
) -> None:
    rejected = asyncio.Event()

    async def reject(invocation: Invocation, prompt: str | list[UserContent]) -> bool:
        rejected.set()
        if fails:
            raise RuntimeError("rejected")
        return False

    async with (
        running_turn(host, signal) as agent,
        host.nerves.events.subscribe(
            ThreadTopic(ThreadKey.model_validate(ADDRESS))
        ) as events,
    ):
        [run] = agent.turns
        with monkeypatch.context() as patch:
            patch.setattr(agent, "steer", reject)
            await nudge(host, message("Alice", "First"))
            await rejected.wait()
        if fails:
            error = (await events.receive()).event
            assert isinstance(error, RunErrorEvent)
            assert error.message == "rejected"
        await nudge(host, message("Alice", "Next"))
        assert await accepted_nudge(host, agent) == (
            run.invocation,
            "Alice (alice, user:alice):\nFirst\n\nAlice (alice, user:alice):\nNext",
        )


async def test_turn_closes_steering_and_resumes_undelivered_input(
    host: Octomate, signal: DrivenAwakeSignal, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    subscribed_at_cancel = asyncio.Future[bool]()

    async def blocked(invocation: Invocation, prompt: str | list[UserContent]) -> None:
        started.set()
        try:
            await asyncio.Future[None]()
        finally:
            subscribed_at_cancel.set_result(
                InvocationTopic(invocation.id) in host.nerves.signals.subscribers
            )

    async with running_turn(host, signal) as agent:
        monkeypatch.setattr(agent, "steer", blocked)
        await nudge(host, message("Alice", "Wait"))
        await started.wait()
    assert subscribed_at_cancel.result() is False
    first, followup = agent.turns
    assert first.prompt == "Finish the work"
    assert followup.prompt == "Alice (alice, user:alice):\nWait"
    assert followup.run_name == "react"
    assert followup.conversation_id == first.conversation_id
    assert followup.invocation.id != first.invocation.id
    async with async_session() as session:
        [kick] = await session.list(Kick)
        assert kick.outcome == "completed"


async def test_message_before_final_read_resumes_once_inside_react(
    host: Octomate,
    signal: DrivenAwakeSignal,
    targeted: asyncio.Event,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    finishing = asyncio.Event()
    read = host.threads.pending_prompt_messages

    async def pending(thread: Thread, active_agent_id: str) -> list[ThreadMessage]:
        finishing.set()
        await targeted.wait()
        return await read(thread, active_agent_id)

    async with running_turn(host, signal) as receiver:
        monkeypatch.setattr(host.threads, "pending_prompt_messages", pending)
        receiver.release.set()
        await finishing.wait()
        await nudge(host, message("Alice", "During"))
    first, followup = receiver.turns
    assert followup.conversation_id == first.conversation_id
    assert followup.prompt == "Alice (alice, user:alice):\nDuring"
    assert receiver.received.empty()
    async with async_session() as session:
        [kick] = await session.list(Kick)
        assert kick.outcome == "completed"


async def test_message_after_final_read_wakes_after_sleep(
    host: Octomate,
    signal: DrivenAwakeSignal,
    targeted: asyncio.Event,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recording = asyncio.Event()
    record = host.threads.record_kick

    async def record_kick(
        thread: Thread, *, woke_at: AwareDatetime, outcome: KickOutcome
    ) -> Kick:
        recording.set()
        await targeted.wait()
        return await record(thread, woke_at=woke_at, outcome=outcome)

    monkeypatch.setattr(host.threads, "record_kick", record_kick)
    receiver = host.agents["second"]
    assert isinstance(receiver, WaitingAgent)
    receiver.release.set()
    key = ThreadKey.model_validate(ADDRESS)
    async with (
        listening(host),
        host.nerves.events.subscribe(ThreadTopic(key)) as events,
        asyncio.timeout(5),
    ):
        await publish_signal(host, signal)
        await recording.wait()
        assert key in host.active_reflexes
        assert not host.threads.lock(key).locked()
        await nudge(host, message("Alice", "Later"))
        lifecycle = []
        async for impulse in events:
            if isinstance(impulse.event, ReflexAwakeEvent | ReflexAsleepEvent):
                lifecycle.append(type(impulse.event))
            if len(lifecycle) == 4:
                break
    assert lifecycle == [ReflexAwakeEvent, ReflexAsleepEvent] * 2
    first, next_run = receiver.turns
    assert next_run.conversation_id == first.conversation_id
    assert next_run.prompt == "Alice (alice, user:alice):\nLater"


async def test_linked_sender_can_choose_the_entry_agent(
    host: Octomate, signal: DrivenAwakeSignal
) -> None:
    owner_id = signal.messages[0].sender.user_id
    assert owner_id is not None
    await host.users.update_preferences(owner_id, {"agent": "second"})
    async with running_turn(host, signal) as receiver:
        first = host.agents["first"]
        assert isinstance(first, FakeAgent)
        assert not first.turns
        assert len(receiver.turns) == 1


async def test_handoff_uses_the_linked_senders_preferences_for_the_receiver(
    host: Octomate, signal: DrivenAwakeSignal
) -> None:
    owner_id = signal.messages[0].sender.user_id
    assert owner_id is not None
    selected = HabitatPreferences(name="other", mode="native")
    await host.users.update_preferences(
        owner_id, {"agents": {"second": {"habitat": selected}}}
    )
    async with running_turn(host, signal) as receiver:
        assert (
            receiver.turns[0].invocation.habitat.config
            is host.habitats.pool(selected.name).config
        )
        assert receiver.turns[0].invocation.habitat.mode == selected.mode


async def test_handoff_keeps_the_catalog_prepared_for_the_turn(
    host: Octomate, signal: DrivenAwakeSignal, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatch = host.nerves.signals.dispatch

    def transmit(topic: Topic, sent: Signal) -> None:
        if isinstance(sent, ContinueSignal):
            host.providers.register_models("second", ModelCatalog({}))
        dispatch(topic, signal_adapter.validate_json(signal_adapter.dump_json(sent)))

    monkeypatch.setattr(host.nerves.signals, "dispatch", transmit)
    async with running_turn(host, signal) as receiver:
        assert not receiver.catalog.models
        assert receiver.turns[0].model == "fake-model"
    prepared = await host.invocations.prepare(
        signal.messages[0].sender.user_id, host.agents, {}
    )
    assert isinstance(prepared.agents["second"], str)


@pytest.mark.parametrize("handoff", [False, True])
async def test_only_the_agent_with_stale_preferences_is_rejected(
    host: Octomate, signal: DrivenAwakeSignal, handoff: bool
) -> None:
    first, second = host.agents["first"], host.agents["second"]
    assert isinstance(first, FakeAgent)
    assert isinstance(second, WaitingAgent)
    if not handoff:
        first.reception_summon = None
    second.release.set()
    owner_id = signal.messages[0].sender.user_id
    assert owner_id is not None
    removed = HabitatPreferences(name="gone", mode="hosted")
    await host.users.update_preferences(
        owner_id, {"agents": {"second": {"habitat": removed}}}
    )
    signal.agent_preferences["second"] = {
        "habitat": HabitatPreferences(name="native", mode="native")
    }
    errors = []
    async with (
        listening(host),
        host.nerves.events.subscribe(
            ThreadTopic(ThreadKey.model_validate(ADDRESS))
        ) as events,
        asyncio.timeout(5),
    ):
        await publish_signal(host, signal)
        async for impulse in events:
            if isinstance(impulse.event, RunErrorEvent):
                errors.append(impulse.event.message)
            if isinstance(impulse.event, ReflexAsleepEvent):
                assert impulse.event.outcome == ("failed" if handoff else "completed")
                break
    assert len(first.turns) == 1
    assert not second.turns
    if handoff:
        [message] = errors
        assert "unknown habitat 'gone'" in message
    else:
        assert not errors
    assert await host.users.saved_preferences(owner_id) == {
        "agents": {"second": {"habitat": removed}}
    }


@pytest.mark.parametrize("ending", ["completed", "failed", "cancelled"])
@pytest.mark.parametrize("target", ["thread", "invocation"])
async def test_receiver_owns_execution_and_handoff(
    host: Octomate,
    signal: DrivenAwakeSignal,
    monkeypatch: pytest.MonkeyPatch,
    ending: Literal["completed", "failed", "cancelled"],
    target: str,
) -> None:
    selected = HabitatPreferences(name="other", mode="native")
    signal.agent_preferences["first"] = {
        "habitat": HabitatPreferences(name="native", mode="native")
    }
    signal.agent_preferences["second"] = {"habitat": selected}
    receiver = host.agents["second"]
    assert isinstance(receiver, WaitingAgent)
    receiver.fail = ending == "failed"
    recipients: list[str] = []
    dispatch = host.nerves.signals.dispatch

    def transmit(topic: Topic, sent: Signal) -> None:
        assert isinstance(topic, AgentTopic)
        if isinstance(sent, AwakeSignal):
            recipients.append(topic.agent_id)
        dispatch(topic, signal_adapter.validate_json(signal_adapter.dump_json(sent)))

    monkeypatch.setattr(host.nerves.signals, "dispatch", transmit)
    async with (
        listening(host),
        host.nerves.events.subscribe(
            ThreadTopic(ThreadKey.model_validate(ADDRESS))
        ) as events,
        asyncio.timeout(5),
    ):
        assert await publish_signal(host, signal) is None
        assert not hasattr(host, "awakes")
        assert not hasattr(host, "kick")
        await receiver.entered.wait()
        assert (
            receiver.turns[0].invocation.habitat.config
            is host.habitats.pool(selected.name).config
        )
        assert receiver.turns[0].invocation.habitat.mode == selected.mode
        assert receiver.siphon.reflexes
        assert not host.agents["first"].siphon.reflexes
        if ending != "completed":
            thread = await host.threads.ensure(ADDRESS)
            [later] = await host.threads.record_inbounds([message("Alice", "Later")])
            await host.threads.advance_cursor(thread, target=later.id)
        if ending == "cancelled":
            await publish_signal(
                host,
                AsleepSignal(thread=ThreadKey.model_validate(ADDRESS))
                if target == "thread"
                else AsleepSignal(invocation_id=receiver.turns[0].invocation.id),
            )
        else:
            receiver.release.set()
        observed = []
        async for impulse in events:
            observed.append(impulse.event)
            if isinstance(impulse.event, ReflexAsleepEvent):
                break
        assert not host.active_reflexes
    assert recipients == ["first", "second"]
    assert len(receiver.turns) == 1
    assert receiver.closed.is_set()
    assert not host.invocations.interruptions
    assert not host.nerves.signals.subscribers
    assert not host.nerves.events.retained
    assert sum(isinstance(event, ReflexAwakeEvent) for event in observed) == 1
    assert observed[-1] == ReflexAsleepEvent(outcome=ending)


@pytest.mark.parametrize("fails", [False, True])
async def test_readiness_waits_for_the_executing_harness(
    host: Octomate,
    signal: DrivenAwakeSignal,
    monkeypatch: pytest.MonkeyPatch,
    fails: bool,
) -> None:
    starting, acknowledge = asyncio.Event(), asyncio.Event()
    handling = Interruption.handling

    @asynccontextmanager
    async def delayed_handler(
        control: Interruption, handler: Callable[[], Awaitable[None]]
    ) -> AsyncGenerator[None]:
        starting.set()
        await acknowledge.wait()
        if fails:
            raise RuntimeError("harness startup failed")
        async with handling(control, handler):
            yield

    monkeypatch.setattr(Interruption, "handling", delayed_handler)
    [opening] = await host.threads.record_inbounds(signal.messages)
    signal = DrivenAwakeSignal(
        signal.messages, trigger_message=opening, agent_id="second"
    )
    thread = ThreadKey.model_validate(ADDRESS)
    topic = ThreadTopic(thread)
    async with (
        listening(host),
        host.nerves.events.subscribe(topic) as events,
        asyncio.timeout(5),
    ):
        await publish_signal(host, signal)
        await starting.wait()
        active = host.active_reflexes[thread]
        assert not active.ready.done()
        assert not active.asleep.done()
        async with async_session() as session:
            assert await session.get(ThreadCursor, opening.thread_id) is None
        assert not any(
            isinstance(key, InvocationTopic) for key in host.nerves.signals.subscribers
        )
        sent = [impulse.event for impulse in host.nerves.events.retained[topic]]
        assert any(isinstance(event, RunStartedEvent) for event in sent)
        assert not any(isinstance(event, RunReadyEvent) for event in sent)
        acknowledge.set()
        observed = []
        async for impulse in events:
            observed.append(impulse.event)
            if isinstance(impulse.event, RunReadyEvent):
                assert active.ready.result() in host.nerves.signals.subscribers
                assert not active.asleep.done()
                assert host.interrupt_thread(thread)
            if isinstance(impulse.event, ReflexAsleepEvent):
                break
        assert not active.ready.done()
        assert active.asleep.result() == ("failed" if fails else "cancelled")
    assert sum(isinstance(event, RunReadyEvent) for event in observed) == (
        0 if fails else 1
    )
    assert observed[-1] == ReflexAsleepEvent(outcome="failed" if fails else "cancelled")
    async with async_session() as session:
        cursor = await session.get(ThreadCursor, opening.thread_id)
        if fails:
            assert cursor is None
        else:
            assert cursor is not None
            assert cursor.position == opening.id
    assert not host.active_reflexes


async def test_continuation_requires_an_active_reflex(
    host: Octomate, signal: DrivenAwakeSignal
) -> None:
    first, second = host.agents["first"], host.agents["second"]
    assert isinstance(first, FakeAgent)
    assert first.reception_summon is not None
    assert isinstance(second, WaitingAgent)
    profile = signal.messages[-1].sender
    thread = await host.threads.ensure(ADDRESS, owner_id=profile.user_id)
    continuation = ContinueSignal(
        decision=first.reception_summon,
        destination=ADDRESS,
        agent_id=first.id,
        user_profile=profile,
        thread_id=thread.id,
        origin=ADDRESS,
        source_address=ADDRESS,
        woke_at=now_utc(),
    )
    with pytest.raises(RuntimeError, match="No active reflex"):
        await second.siphon.reflex(
            continuation, origin=ADDRESS, interruption=Interruption()
        )
    assert continuation.woke_at is not None
    other = ActiveReflex(continuation.woke_at, second.id, owner_id=uuid7())
    host.active_reflexes[ADDRESS.key] = other
    with pytest.raises(RuntimeError, match="does not belong"):
        await second.siphon.reflex(
            continuation, origin=ADDRESS, interruption=Interruption()
        )
    assert host.active_reflexes.pop(ADDRESS.key) is other
    assert not second.entered.is_set()


async def test_handoff_can_return_to_first_receiver(
    host: Octomate, signal: DrivenAwakeSignal, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = host.agents["first"], host.agents["second"]
    assert isinstance(first, FakeAgent)
    assert isinstance(second, WaitingAgent)
    second.release.set()
    second.reception_summon = SummonDecision(
        agent_id="first", model="test", reason="Return", hint="Finish", brief="Back"
    )
    dispatch = host.nerves.signals.dispatch

    def transmit(topic: Topic, sent: Signal) -> None:
        if (
            isinstance(topic, AgentTopic)
            and isinstance(sent, ContinueSignal)
            and topic.agent_id == "first"
        ):
            first.reception_summon = None
        dispatch(topic, signal_adapter.validate_json(signal_adapter.dump_json(sent)))

    monkeypatch.setattr(host.nerves.signals, "dispatch", transmit)
    await kick_and_wait(host, signal)
    assert len(first.turns) == 2
    assert not host.active_reflexes


async def test_interrupt_targets_a_queued_handoff_before_receiver_registration(
    host: Octomate, signal: DrivenAwakeSignal, monkeypatch: pytest.MonkeyPatch
) -> None:
    receiver = host.agents["second"]
    assert isinstance(receiver, WaitingAgent)
    thread = ThreadKey.model_validate(ADDRESS)
    queued = asyncio.Event()
    release_receiver = asyncio.Event()
    sensing = receiver.siphon.sensing
    dispatch = host.nerves.signals.dispatch
    interruptions: list[str] = []

    async def delayed_receiver(signals: MemoryFiber[Signal]) -> None:
        await release_receiver.wait()
        await sensing(signals)

    def transmit(topic: Topic, sent: Signal) -> None:
        assert isinstance(topic, AgentTopic)
        dispatch(topic, signal_adapter.validate_json(signal_adapter.dump_json(sent)))
        if isinstance(sent, ContinueSignal):
            queued.set()
        elif isinstance(sent, AsleepSignal):
            interruptions.append(topic.agent_id)

    monkeypatch.setattr(receiver.siphon, "sensing", delayed_receiver)
    monkeypatch.setattr(host.nerves.signals, "dispatch", transmit)
    async with (
        asyncio.timeout(5),
        listening(host),
        host.nerves.events.subscribe(ThreadTopic(thread)) as events,
    ):
        try:
            await publish_signal(host, signal)
            await queued.wait()
            assert host.active_reflexes[thread].agent_id == "second"
            assert not receiver.siphon.reflexes
            assert host.interrupt_thread(thread)
            assert host.interrupt_thread(thread)
            assert interruptions == ["second"]
            release_receiver.set()
            impulse = await events.receive()
            while not isinstance(impulse.event, ReflexAsleepEvent):
                impulse = await events.receive()
            assert impulse.event.outcome == "cancelled"
        finally:
            release_receiver.set()
    assert not receiver.entered.is_set()
    assert not host.active_reflexes


async def test_accepted_interrupt_prevents_handoff_before_signal_is_consumed(
    host: Octomate, signal: DrivenAwakeSignal, monkeypatch: pytest.MonkeyPatch
) -> None:
    thread = ThreadKey.model_validate(ADDRESS)
    handoff = ReflexDeps.handoff
    dispatch = host.nerves.signals.dispatch
    interruptions: list[str] = []
    continuations: list[str] = []

    async def interrupt_before_handoff(
        deps: ReflexDeps,
        state: ReflexState,
        *,
        resume_batch_id: UUID7 | None,
        tool_results: dict[str, str] | None,
    ) -> ReflexGraphResult:
        assert host.active_reflexes[thread].agent_id == "first"
        assert host.interrupt_thread(thread)
        return await handoff(
            deps, state, resume_batch_id=resume_batch_id, tool_results=tool_results
        )

    def transmit(topic: Topic, sent: Signal) -> None:
        assert isinstance(topic, AgentTopic)
        if isinstance(sent, AsleepSignal):
            interruptions.append(topic.agent_id)
        elif isinstance(sent, ContinueSignal):
            continuations.append(topic.agent_id)
        dispatch(topic, signal_adapter.validate_json(signal_adapter.dump_json(sent)))

    monkeypatch.setattr(ReflexDeps, "handoff", interrupt_before_handoff)
    monkeypatch.setattr(host.nerves.signals, "dispatch", transmit)
    async with (
        asyncio.timeout(5),
        listening(host),
        host.nerves.events.subscribe(ThreadTopic(thread)) as events,
    ):
        await publish_signal(host, signal)
        impulse = await events.receive()
        while not isinstance(impulse.event, ReflexAsleepEvent):
            impulse = await events.receive()
        assert impulse.event.outcome == "cancelled"
    assert interruptions == ["first"]
    assert continuations == []
    assert not host.active_reflexes


@pytest.mark.parametrize("ending", ["completed", "failed", "cancelled"])
async def test_final_thread_after_handoff_and_teleport(
    host: Octomate,
    signal: DrivenAwakeSignal,
    ending: Literal["completed", "failed", "cancelled"],
) -> None:
    receiver = host.agents["second"]
    assert isinstance(receiver, WaitingAgent)
    receiver.release.set()
    receiver.reception_teleport = "Continue in a thread"
    receiver.fail_on_resume = ending == "failed"
    receiver.wait_on_resume = ending == "cancelled"
    async with (
        listening(host),
        host.nerves.events.subscribe(
            ThreadTopic(ThreadKey.model_validate(ADDRESS))
        ) as events,
        asyncio.timeout(5),
    ):
        await publish_signal(host, signal)
        if ending == "cancelled":
            await receiver.resumed.wait()
            await publish_signal(
                host, AsleepSignal(thread=ThreadKey.model_validate(ADDRESS))
            )
        observed = []
        async for impulse in events:
            observed.append(impulse)
            if isinstance(impulse.event, ReflexAsleepEvent):
                break
    started = [
        impulse for impulse in observed if isinstance(impulse.event, RunStartedEvent)
    ]
    assert len(started) == 3
    final_address = started[-1].address
    assert final_address is not None
    assert final_address != ADDRESS
    assert observed[-1].address == final_address
    assert observed[-1].event == ReflexAsleepEvent(outcome=ending)
    final_thread = await host.threads.get(
        ThreadKey.model_validate(final_address), with_messages=False
    )
    assert final_thread is not None
    assert receiver.turns[-1].source_thread_message_ids == []
    async with async_session() as session:
        cursor = await session.get(ThreadCursor, final_thread.id)
        assert cursor is not None
        assert cursor.position == receiver.turns[0].source_thread_message_ids[-1]
        kicks = await session.list(Kick)
    assert len(kicks) == 1
    assert kicks[0].thread_id == final_thread.id
    assert kicks[0].outcome == ending


async def test_delivery_without_receiver_refuses_and_releases_status(
    host: Octomate, signal: DrivenAwakeSignal
) -> None:
    with pytest.raises(FiberError, match="exactly one ready receiver"):
        await publish_signal(host, signal)
    assert not host.active_reflexes


async def test_interrupt_reports_idle_and_does_not_record_failed_delivery(
    host: Octomate,
) -> None:
    thread = ThreadKey.model_validate(ADDRESS)
    assert host.interrupt_thread(thread) is False
    active = ActiveReflex(now_utc(), "first")
    host.active_reflexes[thread] = active
    with pytest.raises(FiberError, match="exactly one ready receiver"):
        host.interrupt_thread(thread)
    assert not active.interrupt_requested
    assert active.agent_id == "first"


async def test_immediate_interrupt_settles_on_the_event_stream(
    host: Octomate, signal: DrivenAwakeSignal
) -> None:
    async with (
        listening(host),
        host.nerves.events.subscribe(
            ThreadTopic(ThreadKey.model_validate(ADDRESS))
        ) as events,
        asyncio.timeout(5),
    ):
        await publish_signal(host, signal)
        await publish_signal(
            host, AsleepSignal(thread=ThreadKey.model_validate(ADDRESS))
        )
        async for impulse in events:
            if isinstance(impulse.event, ReflexAsleepEvent):
                assert impulse.event.outcome == "cancelled"
                break
    assert not host.active_reflexes


async def test_receiver_shutdown_drains_accepted_signals_and_cancels_execution(
    host: Octomate, signal: DrivenAwakeSignal
) -> None:
    async with listening(host):
        await publish_signal(host, signal)
    assert not host.active_reflexes
    assert all(not agent.siphon.reflexes for agent in host.agents.values())
    assert not host.nerves.signals.subscribers


async def test_agent_resources_close_after_receiver_and_reflexes(
    host: Octomate, signal: DrivenAwakeSignal
) -> None:
    agent = host.agents["second"]
    assert isinstance(agent, WaitingAgent)
    closed: list[bool] = []

    async def close_resource() -> None:
        assert agent.closed.is_set()
        assert not agent.siphon.reflexes
        assert not host.nerves.signals.subscribers
        closed.append(True)

    agent.resources.push_async_callback(close_resource)
    async with agent, asyncio.timeout(5):
        host.nerves.signals.dispatch(
            AgentTopic(agent.id), DrivenAwakeSignal(signal.messages, agent_id=agent.id)
        )
        await agent.entered.wait()

    assert closed == [True]


async def test_agent_resources_unwind_after_cleanup_failure(host: Octomate) -> None:
    agent = host.agents["second"]
    closed: list[bool] = []

    def fail_cleanup() -> None:
        raise RuntimeError("resource cleanup failed")

    agent.resources.callback(closed.append, True)
    agent.resources.callback(fail_cleanup)
    with pytest.raises(RuntimeError, match="resource cleanup failed"):
        async with agent:
            pass

    assert closed == [True]
    assert not agent.routes(agent.catalog)
    assert not host.nerves.signals.subscribers


async def test_sensing_failure_closes_delivery_and_releases_resources(
    host: Octomate,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = host.agents["second"]
    closed: list[bool] = []
    agent.resources.callback(closed.append, True)

    async def fail(signals: MemoryFiber[Signal]) -> None:
        await signals.receive()
        raise RuntimeError("receiver failed")

    monkeypatch.setattr(agent.siphon, "sensing", fail)

    await agent.__aenter__()
    try:
        host.nerves.signals.dispatch(
            AgentTopic(agent.id), AsleepSignal(invocation_id=uuid7())
        )
        assert agent.siphon.sensing_task is not None
        done, _ = await asyncio.wait({agent.siphon.sensing_task}, timeout=5)
        assert done
        with pytest.raises(FiberError, match="exactly one ready receiver"):
            host.nerves.signals.dispatch(
                AgentTopic(agent.id), AsleepSignal(invocation_id=uuid7())
            )
    finally:
        with pytest.raises(RuntimeError, match="receiver failed"):
            await agent.__aexit__()

    assert closed == [True]
    assert agent.siphon.signals is None
    assert agent.siphon.sensing_task is None
    assert not host.nerves.signals.subscribers


@pytest.mark.parametrize("target", ["thread", "invocation"])
async def test_interrupt_is_scoped_and_receiver_accepts_the_next_run(
    host: Octomate,
    signal: DrivenAwakeSignal,
    target: str,
) -> None:
    agent = host.agents["second"]
    assert isinstance(agent, WaitingAgent)
    first = ThreadKey.model_validate(ADDRESS)
    other = first.model_copy(update={"chat_id": "bob"})
    async with (
        agent,
        asyncio.timeout(5),
        host.nerves.events.subscribe(ThreadTopic(first)) as events,
    ):
        host.nerves.signals.dispatch(
            AgentTopic(agent.id), AsleepSignal(invocation_id=uuid7())
        )
        host.nerves.signals.dispatch(
            AgentTopic(agent.id),
            DrivenAwakeSignal(signal.messages, agent_id=agent.id),
        )
        await agent.entered.wait()
        invocation = agent.turns[0].invocation
        await host.agents["first"].siphon.sense(
            AsleepSignal(invocation_id=invocation.id)
        )
        assert not invocation.interruption.requested
        [first_task] = agent.siphon.reflexes[first]
        agent.entered.clear()
        host.nerves.signals.dispatch(
            AgentTopic(agent.id),
            DrivenAwakeSignal(
                [signal.messages[0].model_copy(update={"chat_id": "bob"})],
                agent_id=agent.id,
            ),
        )
        await agent.entered.wait()
        [other_task] = agent.siphon.reflexes[other]
        interruption = (
            AsleepSignal(thread=first)
            if target == "thread"
            else AsleepSignal(invocation_id=invocation.id)
        )
        host.nerves.signals.dispatch(AgentTopic(agent.id), interruption)
        host.nerves.signals.dispatch(AgentTopic(agent.id), interruption)
        async for impulse in events:
            if isinstance(impulse.event, ReflexAsleepEvent):
                assert impulse.event.outcome == "cancelled"
                break
        await asyncio.gather(first_task, return_exceptions=True)
        assert not other_task.done()
        assert not other_task.cancelling()
        assert (agent.id, invocation.id) not in host.invocations.interruptions
        host.nerves.signals.dispatch(AgentTopic(agent.id), interruption)
        agent.release.set()
        await other_task
        agent.entered.clear()
        host.nerves.signals.dispatch(
            AgentTopic(agent.id),
            DrivenAwakeSignal(signal.messages, agent_id=agent.id),
        )
        await agent.entered.wait()
        async for impulse in events:
            if isinstance(impulse.event, ReflexAsleepEvent):
                assert impulse.event.outcome == "completed"
                break
        await asyncio.gather(*agent.siphon.reflexes.get(first, set()))
    assert not agent.siphon.reflexes
    assert not host.invocations.interruptions


async def test_prepare_failure_rolls_back_ink_and_teardown(
    host: Octomate,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = host.agents["second"]
    events: list[str] = []

    async def ink_enter() -> None:
        events.append("ink_enter")

    async def ink_exit(
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        events.append("ink_exit")

    async def prepare() -> None:
        events.append("prepare")
        raise RuntimeError("prepare failed")

    async def teardown() -> None:
        events.append("teardown")

    monkeypatch.setattr(agent.ink, "__aenter__", ink_enter)
    monkeypatch.setattr(agent.ink, "__aexit__", ink_exit)
    monkeypatch.setattr(agent, "prepare", prepare)
    monkeypatch.setattr(agent, "teardown", teardown)

    with pytest.raises(RuntimeError, match="prepare failed"):
        await agent.__aenter__()

    assert events == ["ink_enter", "prepare", "teardown", "ink_exit"]
    assert not host.nerves.signals.subscribers
