"""Octomate.kick end-to-end under the collapsed dispatch: signal → Awake → Route →
one self-routing reception run (which may summon or teleport) → channel rendering,
over the real ConversationManager/ThreadManager on in-memory SQLite."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import cast
from unittest.mock import AsyncMock

import pytest
from pydantic import UUID7
from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import (
    AgentInfo,
    DeltaToolCall,
    DeltaToolCalls,
    FunctionModel,
)
from pydantic_ai.tools import DeferredToolRequests
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.config import (
    ChannelConfig,
    ChannelStreamConfig,
)
from octomate.config.channels import ChatRecapConfig
from octomate.database import async_session
from octomate.events import (
    ActionBatchEvent,
    HabitatPreparationEvent,
    ReflexAsleepEvent,
    ReflexAwakeEvent,
    ReflexPhaseChangedEvent,
    RunActivityChangedEvent,
    RunEndedEvent,
    RunErrorEvent,
    RunStartedEvent,
)
from octomate.fibers import Fiber
from octomate.managers.thread import RECAP_HEADER
from octomate.nerve import ChannelTopic, Impulse, ThreadTopic
from octomate.prompts import untagged
from octomate.reflex.state import ReflexDeps, ReflexResult
from octomate.schemas.conversation import ChannelAddress, ChatType
from octomate.schemas.events import MessageEvent
from octomate.schemas.model import ModelMeta
from octomate.schemas.segments import ReplyData, ReplySegment, TextSegment
from octomate.schemas.thread import (
    ChannelActorKind,
    Kick,
    Thread,
    ThreadCursor,
    ThreadKey,
    ThreadMessage,
)
from octomate.schemas.triage import (
    SummonDecision,
)
from octomate.schemas.user import User, UserProfile
from octomate.signals import DeferredActionBatchResponse, DrivenAwakeSignal
from octomate.tentacles.base import Tentacle
from octomate.tentacles.inkling import InklingTentacle
from octomate.tentacles.inkling.agent import Agent
from octomate.tentacles.inkling.base import InklingOutput
from octomate.tentacles.inkling.capabilities.ask import AskCapability
from octomate.tentacles.slack import SlackTentacle
from tests.channels.slack.fakes import FakeSlackInk, slack_channel
from tests.support.agents import FakeAgent
from tests.support.channels import (
    FakeChannelTentacle,
    MainOnlyChannelTentacle,
    NativeMessage,
    RecordingInk,
)
from tests.support.managers import a_loaded_thread
from tests.support.nerve import (
    awake_on,
    held,
    kicked,
    listening,
    publish_signal,
    settled,
)
from tests.support.scenarios import mid_run_notice
from tests.support.users import GATEWAY_OWNER, a_user


@pytest.fixture(autouse=True)
async def _db(in_memory_engine: AsyncEngine) -> None:
    async with async_session() as session:
        session.add(User(id=GATEWAY_OWNER.id, username=GATEWAY_OWNER.username))
        await session.commit()


def _entry_config(*, stream: bool, entry: str = "inkling") -> ChannelConfig:
    """The entry (default) agent is receptions[0]; extra receptions are summon routes."""
    return ChannelConfig(
        type="fake",
        stream=ChannelStreamConfig(enabled=stream),
        agents=[entry],
    )


def _summon_config(*, stream: bool) -> ChannelConfig:
    return ChannelConfig(
        type="fake",
        stream=ChannelStreamConfig(enabled=stream),
        agents=[
            "inkling",
            "claude",
        ],
    )


def _event(
    *,
    tentacle_id: str = "im",
    message_id: str = "m1",
    user_id: str = "alice",
    text: str = "hi",
    thread_id: str = "",
    chat_type: ChatType = "dm",
) -> MessageEvent:
    return MessageEvent(
        tentacle_id=tentacle_id,
        message_id=message_id,
        # Promoted for the same reason `_key` promotes: both chromos read a message
        # carrying a thread id back as a thread, whatever chat it arrived in.
        chat_type="thread" if thread_id else chat_type,
        chat_id="team" if chat_type == "group" else "alice",
        user_id=user_id,
        sender=UserProfile(
            channel_tentacle_id=tentacle_id,
            channel_user_id=user_id,
            user_id=GATEWAY_OWNER.id,
        ),
        channel_thread_id=thread_id,
        segments=[TextSegment(data={"text": text})],
    )


async def _agent_rows(thread_id: UUID7, text: str) -> list[ThreadMessage]:
    """The agent's own rows in a thread, read off the ledger: what reception
    recorded, before anyone's history tools come to search it."""
    async with async_session() as session:
        rows = await session.list(
            ThreadMessage,
            limit=None,
            expressions=[
                ThreadMessage["thread_id"] == thread_id,
                ThreadMessage["actor_kind"] == "agent",
                ThreadMessage["message_text"].ilike(f"%{text}%"),
            ],
        )
    return list(rows)


def _key(thread_id: str = "") -> ChannelAddress:
    return ChannelAddress(
        channel_tentacle_id="im",
        # A thread id makes it a thread, which is how both chromos read one back:
        # a surface carrying one ends, and only a chat that does not is a chat room.
        chat_type="thread" if thread_id else "dm",
        chat_id="alice",
        user_id="alice",
        channel_thread_id=thread_id,
    )


def _register_agents(octomate: Octomate, *agents: FakeAgent) -> None:
    for agent in agents:
        octomate.connect(agent)


class FailingMarkdownFeeler:
    async def present(self, address: ChannelAddress, markdown: str) -> str | None:
        raise RuntimeError("channel presentation failed")


class FailingSendInk(RecordingInk):
    async def send_message(
        self,
        chat_id: str,
        chat_type: str,
        messages: list[NativeMessage],
        *,
        channel_thread_id: str,
        reply_to: str | None = None,
        reply_in_thread: bool = False,
    ) -> str | None:
        raise RuntimeError("timeline presentation failed")


async def test_entry_agent_answers_in_main_conversation_without_a_handoff() -> None:
    # The collapsed dispatch: the channel default agent runs once (react) and
    # answers without recording an explicit handoff.
    octomate = Octomate()
    entry = FakeAgent(reception_output="handled")
    channel = FakeChannelTentacle(config=_entry_config(stream=False))
    _register_agents(octomate, entry)
    octomate.connect(channel)

    await kicked(octomate, DrivenAwakeSignal([_event(text="answer me")]))

    assert [turn.run_name for turn in entry.turns] == ["react"]
    assert channel.sent[0][2][0]["text"] == "handled"

    thread = await octomate.threads.ensure(_key())
    assert list(thread.handoffs) == []
    assert thread.active_agent_tentacle_id == entry.id


async def test_only_the_first_registered_caller_can_continue_the_thread() -> None:
    alice = await a_user("alice", profiles={"im": "alice"})
    bob = await a_user("bob", profiles={"im": "bob"})
    app = Octomate()
    entry = app.connect(FakeAgent(reception_output="handled"))
    app.connect(FakeChannelTentacle(config=_entry_config(stream=False)))
    for user in (alice, bob):
        event = _event(
            message_id=user.username,
            user_id=user.username,
            thread_id="shared-thread",
        )
        event.sender.user_id = user.id
        if user == bob:
            with pytest.raises(PermissionError, match="Only the thread owner"):
                await kicked(app, DrivenAwakeSignal([event]))
        else:
            await kicked(app, DrivenAwakeSignal([event]))

    thread = await app.threads.ensure(_key("shared-thread"))
    assert thread.owner_id == alice.id
    assert len(entry.turns) == 1
    assert entry.turns[0].invocation.owner_id == alice.id


async def test_summon_here_transmits_current_dm_ownership() -> None:
    octomate = Octomate()
    entry = FakeAgent(
        reception_summon=SummonDecision(
            action="summon",
            agent_id="claude",
            model="opus",
            reason="you own this DM now",
            hint="Taking over",
            brief="Continue with the user directly.",
        ),
    )
    claude = FakeAgent(id="claude", reception_output="took over")
    channel = FakeChannelTentacle(config=_summon_config(stream=False))
    _register_agents(octomate, entry, claude)
    octomate.connect(channel)

    await kicked(octomate, DrivenAwakeSignal([_event(text="hand this to claude")]))

    # No new surface — claude took over the current DM in place and now owns it.
    assert channel.sub_threads == []
    main_thread = await octomate.threads.ensure(_key())
    assert main_thread.active_agent_tentacle_id == "claude"
    assert main_thread.owner_id == GATEWAY_OWNER.id
    assert claude.turns[0].address == _key()
    assert channel.sent[-1][2][0]["text"] == "took over"

    await kicked(
        octomate, DrivenAwakeSignal([_event(message_id="m2", text="continue")])
    )

    assert len(entry.turns) == 1
    assert len(claude.turns) == 2
    assert claude.turns[-1].invocation.owner_id == GATEWAY_OWNER.id
    assert claude.turns[-1].address == _key()
    assert channel.sub_threads == []
    original = entry.turns[0].invocation.workspace
    for turn in claude.turns:
        assert turn.session is not None
        assert turn.session.user_profile.user_id == GATEWAY_OWNER.id
        assert [volume.id for volume in turn.invocation.workspace.volumes] == [
            volume.id for volume in original.volumes
        ]


async def test_owned_thread_follow_up_skips_the_entry_agent() -> None:
    octomate = Octomate()
    entry = FakeAgent(
        reception_summon=SummonDecision(
            action="summon",
            agent_id="claude",
            model="opus",
            reason="needs code work",
            hint="Working on it",
            brief="Please debug this.",
        ),
    )
    claude = FakeAgent(id="claude")
    channel = FakeChannelTentacle(config=_summon_config(stream=True))
    _register_agents(octomate, entry, claude)
    octomate.connect(channel)

    await kicked(octomate, DrivenAwakeSignal([_event(text="please debug")]))
    # A follow-up in the chat it took over routes straight to the owner, no entry run.
    await kicked(
        octomate, DrivenAwakeSignal([_event(message_id="m2", text="more detail")])
    )

    handoff_address = _key()
    handoff_thread = await octomate.threads.ensure(handoff_address)
    assert handoff_thread.active_agent_tentacle_id == "claude"
    assert len(entry.turns) == 1  # the entry agent ran only on the first turn
    assert [turn.run_name for turn in claude.turns] == ["summon", "react"]
    assert claude.turns[1].address == handoff_address


async def test_owner_survives_cold_manager_reload() -> None:
    # The platform outlives the restart, so its message ids carry on rather than
    # being issued again.
    platform = RecordingInk()

    def _build() -> tuple[Octomate, FakeAgent, FakeAgent]:
        octomate = Octomate()
        entry = FakeAgent(
            reception_summon=SummonDecision(
                action="summon",
                agent_id="claude",
                model="opus",
                reason="needs code work",
                hint="Working on it",
                brief="Please debug this.",
            ),
        )
        claude = FakeAgent(id="claude")
        channel = FakeChannelTentacle(ink=platform, config=_summon_config(stream=True))
        _register_agents(octomate, entry, claude)
        octomate.connect(channel)
        return octomate, entry, claude

    first, _first_entry, first_claude = _build()
    await kicked(first, DrivenAwakeSignal([_event(text="please debug")]))
    assert [turn.run_name for turn in first_claude.turns] == ["summon"]

    # Fresh managers over the same DB: ownership reloads from the persisted
    # handoff, so the follow-up routes to Claude without a new entry run.
    second, second_entry, second_claude = _build()
    await kicked(
        second, DrivenAwakeSignal([_event(message_id="m2", text="more detail")])
    )

    assert second_entry.turns == []
    assert [turn.run_name for turn in second_claude.turns] == ["react"]
    reloaded = await second.threads.ensure(_key())
    assert reloaded.active_agent_tentacle_id == "claude"


async def test_chained_summon_updates_thread_owner() -> None:
    octomate = Octomate()
    entry = FakeAgent(
        reception_summon=SummonDecision(
            action="summon",
            agent_id="first",
            model="test",
            reason="needs first pass",
            hint="First pass",
            brief="First agent brief.",
        ),
    )
    first = FakeAgent(
        id="first",
        reception_summon=SummonDecision(
            action="summon",
            agent_id="second",
            model="test",
            reason="needs second pass",
            hint="Second pass",
            brief="Second agent brief.",
        ),
    )
    second = FakeAgent(id="second", reception_output="done")
    channel = FakeChannelTentacle(
        config=ChannelConfig(
            type="fake",
            stream=ChannelStreamConfig(enabled=False),
            agents=[
                "inkling",
                "first",
                "second",
            ],
        )
    )
    _register_agents(octomate, entry, first, second)
    octomate.connect(channel)

    await kicked(octomate, DrivenAwakeSignal([_event(text="please debug")]))

    handoff_thread = await octomate.threads.ensure(_key())
    assert [handoff.to_agent_tentacle_id for handoff in handoff_thread.handoffs] == [
        "first",
        "second",
    ]
    assert handoff_thread.active_agent_tentacle_id == "second"
    assert [turn.prompt for turn in first.turns] == ["First agent brief."]
    assert [turn.prompt for turn in second.turns] == ["Second agent brief."]


async def test_a_second_kick_on_an_awake_thread_is_refused(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One reflex per thread at a time, so whatever the thread hears between a
    reflex waking and falling asleep is that reflex's. A second kick is refused
    by the receiver without starting another reflex."""
    octomate = Octomate()
    entry = FakeAgent(reception_output="answered")
    channel = FakeChannelTentacle(config=_entry_config(stream=False))
    _register_agents(octomate, entry)
    octomate.connect(channel)
    thread = ThreadKey.model_validate(_key(thread_id="t1"))
    event = _event(text="hello", thread_id="t1")
    [trigger] = await octomate.threads.record_inbounds([event])
    signal = DrivenAwakeSignal([event], trigger_message=trigger)

    async with (
        listening(octomate),
        octomate.nerves.events.subscribe(ThreadTopic(thread)) as live,
    ):
        assert await publish_signal(octomate, signal) is None
        await publish_signal(octomate, signal)
        await settled(live)
    assert "reflex failed" not in caplog.text
    assert len(entry.turns) == 1

    # Redelivery of the accepted message cannot start another turn.
    await kicked(octomate, signal)
    assert len(entry.turns) == 1

    await kicked(
        octomate,
        DrivenAwakeSignal([_event(message_id="m2", text="again", thread_id="t1")]),
    )
    assert len(entry.turns) == 2
    assert octomate.active_reflexes == {}


async def test_a_kick_retains_what_it_says_for_as_long_as_it_is_awake() -> None:
    octomate = Octomate()
    _register_agents(octomate, FakeAgent(reception_output="answered"))
    octomate.connect(FakeChannelTentacle(config=_entry_config(stream=False)))
    address = _key(thread_id="t1")
    thread = ThreadTopic(ThreadKey.model_validate(address))

    async with (
        listening(octomate),
        octomate.nerves.events.subscribe(
            ChannelTopic(address.channel_tentacle_id)
        ) as routed,
    ):
        await publish_signal(
            octomate, DrivenAwakeSignal([_event(text="hello", thread_id="t1")])
        )
        await routed.receive()
        async with octomate.nerves.events.subscribe(thread, replay=0) as late:
            assert isinstance(held(late)[0].event, ReflexAwakeEvent)
        await settled(routed)

    assert octomate.nerves.events.retained == {}


async def test_a_message_on_an_awake_thread_waits_in_the_ledger(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The message is recorded before the kick, and the next turn on the thread
    answers what stacked up behind the running one: the refusal is nobody's error."""
    octomate = Octomate()
    entry = FakeAgent(reception_output="unused")
    channel = FakeChannelTentacle(config=_entry_config(stream=False))
    _register_agents(octomate, entry)
    octomate.connect(channel)
    thread = _key(thread_id="t1")

    with caplog.at_level("INFO"):
        async with awake_on(octomate, thread), listening(octomate):
            await channel.ingest(
                {
                    "message_id": "m2",
                    "user_id": "alice",
                    "chat_id": "alice",
                    "chat_type": "thread",
                    "thread_id": "t1",
                    "segments": [TextSegment(data={"text": "and another thing"})],
                }
            )

    assert entry.turns == []
    loaded = await a_loaded_thread(octomate.threads, thread)
    assert [message.message_text for message in loaded.messages] == [
        "and another thing"
    ]
    assert "leaving input in its ledger" in caplog.text
    assert "error in ingest" not in caplog.text


async def test_teleport_forks_history_into_a_sub_thread_and_resumes() -> None:
    octomate = Octomate()
    entry = FakeAgent(
        reception_teleport="Let's move to a thread",
        reception_output="continued in the thread",
    )
    channel = FakeChannelTentacle(config=_entry_config(stream=False))
    _register_agents(octomate, entry)
    octomate.connect(channel)

    await kicked(octomate, DrivenAwakeSignal([_event(text="do the multi-step thing")]))

    # A sub-thread was opened, and the agent resumed there and delivered its answer.
    assert channel.sub_threads[0][1] == "Let's move to a thread"
    thread_address = _key(thread_id="hint-thread")
    assert entry.turns[-1].address == thread_address
    assert channel.sent[-1][3] is None
    assert channel.sent[-1][5] == "hint-thread"
    assert channel.sent[-1][2][0]["text"] == "continued in the thread"
    main_thread = await octomate.threads.ensure(_key())
    forked_thread = await octomate.threads.ensure(thread_address)
    assert forked_thread.id != main_thread.id
    assert main_thread.owner_id == forked_thread.owner_id == GATEWAY_OWNER.id
    # (fork's history copy is unit-tested in test_conversation_manager; the fake
    # agent short-circuits react, so it records no messages to fork here.)


async def test_teleport_on_main_only_channel_refuses_the_move() -> None:
    octomate = Octomate()
    entry = FakeAgent(
        reception_teleport="try to move",
        reception_output="stayed here",
    )
    channel = MainOnlyChannelTentacle(config=_entry_config(stream=False))
    _register_agents(octomate, entry)
    octomate.connect(channel)

    with pytest.raises(ValueError, match="nothing was teleported"):
        await kicked(octomate, DrivenAwakeSignal([_event(text="do it")]))

    # The graph tells the chat the turn failed; the channel only shows it.
    [(where, failed)] = channel.presented
    assert where == _key()
    assert isinstance(failed, RunErrorEvent)
    assert "nothing was teleported" in failed.message
    assert channel.sub_threads == []
    assert entry.turns[-1].address == _key()
    assert len(entry.turns) == 1


async def test_summon_here_keeps_reception_in_main_for_main_only_channel() -> None:
    # A channel that opens no sub-thread refuses `thread` at the gate rather than
    # landing the handoff in main behind the model's back, so `here` is the
    # destination that gets a summon anywhere on one. In a DM it is always allowed.
    octomate = Octomate()
    entry = FakeAgent(
        reception_summon=SummonDecision(
            action="summon",
            agent_id="claude",
            model="opus",
            reason="needs work",
            hint="needs work",
            brief="Please investigate this in main.",
        ),
    )
    channel = MainOnlyChannelTentacle(config=_summon_config(stream=True))
    claude = FakeAgent(id="claude")
    _register_agents(octomate, entry, claude)
    octomate.connect(channel)

    await kicked(octomate, DrivenAwakeSignal([_event(text="please investigate")]))

    assert channel.sub_threads == []
    assert claude.turns[0].address == _key()
    assert claude.turns[0].prompt == "Please investigate this in main."


async def test_entry_runs_in_place_inside_a_flat_thread() -> None:
    octomate = Octomate()
    entry = FakeAgent()
    channel = FakeChannelTentacle(config=_entry_config(stream=True))
    _register_agents(octomate, entry)
    octomate.connect(channel)

    address = _key(thread_id="existing-thread")
    await kicked(
        octomate,
        DrivenAwakeSignal([_event(text="continue", thread_id="existing-thread")]),
    )

    assert [turn.run_name for turn in entry.turns] == ["react"]
    assert entry.turns[0].address == address
    assert channel.sub_threads == []
    assert channel.consumed[0][0] == address
    assert channel.sent[-1][2][0]["text"] == "handled"


async def test_reception_model_is_resolved_from_agent() -> None:
    octomate = Octomate()
    entry = FakeAgent(
        reception_summon=SummonDecision(
            action="summon",
            agent_id="claude",
            model="openai:gpt-4o-mini",
            reason="needs stronger model",
            hint="needs stronger model",
            brief="Use the stronger model.",
        ),
    )
    claude = FakeAgent(
        id="claude",
        models={"openai:gpt-4o-mini": "pro-m"},
        model_meta={"openai:gpt-4o-mini": ModelMeta(description="fake agent")},
    )
    channel = FakeChannelTentacle(
        config=ChannelConfig(
            type="fake",
            stream=ChannelStreamConfig(enabled=True),
            agents=[
                "inkling",
                "claude",
            ],
        )
    )
    _register_agents(octomate, entry, claude)
    octomate.connect(channel)

    await kicked(octomate, DrivenAwakeSignal([_event(text="please work")]))

    assert claude.turns[0].model == "pro-m"


async def test_streamed_reception_records_output_without_timeline_source() -> None:
    octomate = Octomate()
    entry = FakeAgent(
        reception_script=mid_run_notice(notice="first notice", answer="final answer"),
    )
    channel = FakeChannelTentacle(config=_entry_config(stream=True))
    _register_agents(octomate, entry)
    octomate.connect(channel)

    await kicked(octomate, DrivenAwakeSignal([_event()]))

    target_address = channel.consumed[0][0]
    thread = await a_loaded_thread(octomate.threads, target_address)
    outbounds = [m for m in thread.messages if m.direction == "outbound"]
    assert [m.message_text for m in outbounds] == ["final answer"]


async def test_streamed_reception_persists_when_presentation_fails() -> None:
    octomate = Octomate()
    entry = FakeAgent(reception_output="survives render failure")
    channel = FakeChannelTentacle(
        ink=FailingSendInk(), config=_entry_config(stream=True)
    )
    _register_agents(octomate, entry)
    octomate.connect(channel)

    await kicked(octomate, DrivenAwakeSignal([_event()]))

    thread = await octomate.threads.ensure(_key())
    chat_messages = await _agent_rows(thread.id, "survives render failure")
    assert len(chat_messages) == 1
    assert chat_messages[0].platform_message_id is None


async def test_kick_builds_prompt_from_pending_thread_messages() -> None:
    octomate = Octomate()
    entry = FakeAgent(reception_output="handled")
    channel = FakeChannelTentacle(config=_entry_config(stream=False))
    _register_agents(octomate, entry)
    octomate.connect(channel)

    events = [
        _event(message_id="m1", text="first detail"),
        _event(message_id="m2", user_id="bob", text="second detail"),
        _event(message_id="m3", text="wake now"),
    ]
    stored = await octomate.threads.record_inbounds(events)

    await kicked(
        octomate,
        DrivenAwakeSignal([events[-1]], trigger_message=stored[-1]),
    )

    assert entry.turns[0].prompt == (
        "anonymous (alice, user:gateway-owner) #msg:m1:\nfirst detail\n\n"
        "anonymous (bob, user:gateway-owner) #msg:m2:\nsecond detail\n\n"
        "anonymous (alice, user:gateway-owner) #msg:m3:\nwake now"
    )
    assert entry.turns[0].source_thread_message_ids == [m.id for m in stored]


@pytest.mark.parametrize("from_ledger", [False, True], ids=["signal", "ledger"])
@pytest.mark.parametrize("chat_type", ["dm", "thread"])
async def test_owner_call_includes_all_participants_pending_messages(
    from_ledger: bool, chat_type: ChatType
) -> None:
    alice = await a_user("alice", profiles={"im": "alice"})
    bob = await a_user("bob", profiles={"im": "bob"})
    app = Octomate()
    entry = app.connect(FakeAgent(reception_output="handled"))
    app.connect(
        FakeChannelTentacle(
            config=_entry_config(stream=False).model_copy(
                update={"recap": ChatRecapConfig(messages=1, characters=1)}
            )
        )
    )
    events = []
    for index, user in enumerate((alice, bob, alice)):
        event = _event(
            message_id=f"m{index}",
            user_id=user.username,
            text="observer instruction" if user == bob else "owner input",
            chat_type=chat_type,
            thread_id="shared" if chat_type == "thread" else "",
        )
        event.sender.user_id = user.id
        events.append(event)
    stored = await app.threads.record_inbounds(events)
    signal = (
        DrivenAwakeSignal([events[-1]], trigger_message=stored[-1])
        if from_ledger
        else DrivenAwakeSignal(events)
    )

    await kicked(app, signal)

    [turn] = entry.turns
    assert turn.invocation.owner_id == alice.id
    assert isinstance(turn.prompt, str)
    assert "owner input" in turn.prompt
    assert "observer instruction" in turn.prompt
    assert "<chat_recap>" not in turn.prompt
    if from_ledger:
        assert turn.source_thread_message_ids == [message.id for message in stored]


@pytest.mark.parametrize("context_messages", [0, 1])
@pytest.mark.parametrize("chat_type", ["group", "dm"])
async def test_task_main_uses_a_window_without_discarding_ledger_messages(
    context_messages: int,
    chat_type: ChatType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice = await a_user("alice", profiles={"im": "alice"})
    bob = await a_user("bob", profiles={"im": "bob"})
    app = Octomate()
    entry = app.connect(FakeAgent(reception_output="handled"))
    channel = app.connect(
        FakeChannelTentacle(
            config=_entry_config(stream=False).model_copy(
                update={"recap": ChatRecapConfig(messages=context_messages)}
            )
        )
    )
    if chat_type == "dm":
        monkeypatch.setattr(channel, "dm_strategy", SlackTentacle.dm_strategy)
    context_user = alice if chat_type == "dm" else bob
    events = []
    for index, (user, text) in enumerate(
        [
            (context_user, "outside the window"),
            (context_user, "recent context"),
            (alice, "start task"),
        ]
    ):
        event = _event(
            message_id=f"m{index}",
            user_id=user.username,
            text=text,
            chat_type=chat_type,
        )
        event.sender.user_id = user.id
        events.append(event)
    stored = await app.threads.record_inbounds(events)

    await kicked(
        app,
        DrivenAwakeSignal([events[-1]], trigger_message=stored[-1]),
    )

    [turn] = entry.turns
    assert isinstance(turn.prompt, str)
    assert "outside the window" not in turn.prompt
    assert ("recent context" in turn.prompt) == (context_messages == 1)
    assert "start task" in untagged(turn.prompt)
    assert turn.source_thread_message_ids == []
    assert turn.thread_id != stored[-1].thread_id
    main = await app.threads.get(stored[0].thread_id)
    assert main is not None
    assert [
        message.id for message in main.messages if message.direction == "inbound"
    ] == [message.id for message in stored]


async def test_group_context_excludes_nonhuman_messages_and_model_bindings() -> None:
    app = Octomate()
    agent = app.connect(_inkling(app, "task answer"))
    channel = app.connect(
        FakeChannelTentacle(
            config=_entry_config(stream=False).model_copy(
                update={"recap": ChatRecapConfig(messages=1)}
            )
        )
    )
    first = _event(message_id="context", text="human context", chat_type="group")
    [main_message] = await app.threads.record_inbounds([first])
    actors: list[ChannelActorKind] = ["agent", "bot", "system"]
    for actor in actors:
        await app.threads.record_outbound(
            DrivenAwakeSignal([first]).address,
            agent_tentacle_id=agent.id,
            sender=channel.self_profile,
            actor_kind=actor,
            segments=[TextSegment(data={"text": "not human context"})],
        )
    request = _event(message_id="trigger", text="start task", chat_type="group")
    [trigger] = await app.threads.record_inbounds([request])
    requests: list[list[ModelMessage]] = []

    async def stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str]:
        requests.append(list(messages))
        yield "task answer"

    with agent.agent.override(model=FunctionModel(stream_function=stream)):
        await kicked(app, DrivenAwakeSignal([request], trigger_message=trigger))

    prompt = "\n".join(
        str(part.content)
        for message in requests[0]
        for part in message.parts
        if isinstance(part, UserPromptPart)
    )
    assert "#msg:context" in prompt
    assert "human context" in prompt
    assert "not human context" not in prompt
    assert "#msg:trigger" in prompt
    main = await app.threads.get(main_message.thread_id)
    assert main is not None
    assert not main.conversations
    async with async_session() as session:
        assert await session.get(ThreadCursor, main.id) is None
        rows = await session.list(
            ThreadMessage,
            expressions=[ThreadMessage["thread_id"] == main.id],
            limit=None,
        )
        for row in rows:
            assert not await row.model_messages
    task = await app.threads.get(
        ThreadKey(
            channel_tentacle_id="im",
            chat_type="thread",
            chat_id="team",
            channel_thread_id="trigger",
        ),
        user_id=GATEWAY_OWNER.id,
    )
    assert task is not None
    assert task.owner_id == GATEWAY_OWNER.id
    assert len(task.conversations) == 1
    assert task.active_agent_tentacle_id == agent.id
    assert await _agent_rows(task.id, "task answer")
    assert not await _agent_rows(main.id, "task answer")
    assert channel.sub_threads == []
    assert len(rows) == 5
    assert task.id in {
        row.id for row in await app.threads.list_threads(user_id=GATEWAY_OWNER.id)
    }
    [answer] = await _agent_rows(task.id, "task answer")
    visible = await app.threads.chat_message(request.sender, str(answer.id))
    assert visible.id == answer.id


@pytest.mark.parametrize("transition", ["followup", "summon", "deferred"])
async def test_group_tasks_keep_their_owner_and_accumulate_subthread_input(
    transition: str,
) -> None:
    alice = await a_user("alice", profiles={"im": "alice"})
    bob = await a_user("bob", profiles={"im": "bob"})
    app = Octomate()
    agent = app.connect(FakeAgent(reception_output="handled"))
    successor = app.connect(FakeAgent(id="claude"))
    channel = app.connect(FakeChannelTentacle(config=_summon_config(stream=False)))
    for user in (alice, bob):
        event = _event(
            message_id=user.username, user_id=user.username, chat_type="group"
        )
        event.sender.user_id = user.id
        [stored] = await app.threads.record_inbounds([event])
        await kicked(app, DrivenAwakeSignal([event], trigger_message=stored))
    alice_turn, bob_turn = agent.turns
    assert alice_turn.thread_id != bob_turn.thread_id
    assert alice_turn.invocation.owner_id == alice.id
    assert bob_turn.invocation.owner_id == bob.id
    for turn, owner in ((alice_turn, alice), (bob_turn, bob)):
        assert turn.session is not None
        assert turn.session.user_profile.user_id == owner.id
        assert all(
            volume.owner_id == owner.id for volume in turn.invocation.workspace.volumes
        )
    assert {volume.id for volume in alice_turn.invocation.workspace.volumes}.isdisjoint(
        volume.id for volume in bob_turn.invocation.workspace.volumes
    )
    assert {
        alice_turn.invocation.habitat.path(volume)
        for volume in alice_turn.invocation.workspace.volumes
    }.isdisjoint(
        bob_turn.invocation.habitat.path(volume)
        for volume in bob_turn.invocation.workspace.volumes
    )
    task_address = alice_turn.address
    await channel.ingest(
        {
            "message_id": "observer",
            "user_id": "bob",
            "chat_id": task_address.chat_id,
            "chat_type": "thread",
            "thread_id": task_address.channel_thread_id or "",
            "shared": True,
            "segments": [TextSegment(data={"text": "observer detail"})],
        }
    )
    assert len(agent.turns) == 2
    followup = _event(
        message_id="continue",
        text="continue without a mention",
        chat_type="group",
        thread_id=task_address.channel_thread_id or "",
    )
    followup.sender.user_id = alice.id
    [stored] = await app.threads.record_inbounds([followup])
    match transition:
        case "summon":
            agent.reception_summon = SummonDecision(
                agent_id="claude",
                model="opus",
                reason="Continue with the same owner.",
                hint="Taking over",
                brief="Continue the task.",
            )
        case "deferred":
            agent.reception_output = DeferredToolRequests(
                approvals=[ToolCallPart("shell", {"cmd": "pwd"}, "call-1")]
            )
    async with app.nerves.events.subscribe(ChannelTopic("im")) as live:
        await kicked(app, DrivenAwakeSignal([followup], trigger_message=stored))
        events = [impulse.event for impulse in held(live)]
    continued = agent.turns[-1]
    assert continued.thread_id == alice_turn.thread_id
    assert continued.conversation_id == alice_turn.conversation_id
    assert continued.invocation.owner_id == alice.id
    assert continued.session is not None
    assert continued.session.user_profile.user_id == alice.id
    assert [volume.id for volume in continued.invocation.workspace.volumes] == [
        volume.id for volume in alice_turn.invocation.workspace.volumes
    ]
    assert "observer detail" in str(continued.prompt)
    assert "continue without a mention" in str(continued.prompt)
    assert "<chat_recap>" not in str(continued.prompt)
    assert channel.sub_threads == []
    match transition:
        case "summon":
            [continued] = successor.turns
        case "deferred":
            [batch] = [event for event in events if isinstance(event, ActionBatchEvent)]
            [approval] = batch.approvals
            assert approval.batch_id is not None
            agent.reception_output = "Resumed and finished."
            await kicked(
                app,
                DeferredActionBatchResponse(
                    batch_id=approval.batch_id,
                    responder_id="alice",
                    approvals={approval.id: True},
                ),
            )
            continued = agent.turns[-1]
            assert continued.conversation_id == alice_turn.conversation_id
    assert continued.thread_id == alice_turn.thread_id
    assert continued.invocation.owner_id == alice.id
    assert continued.session is not None
    assert continued.session.user_profile.user_id == alice.id
    assert [volume.id for volume in continued.invocation.workspace.volumes] == [
        volume.id for volume in alice_turn.invocation.workspace.volumes
    ]


async def test_flat_group_tasks_use_an_internal_conversation() -> None:
    app = Octomate()
    agent = app.connect(FakeAgent())
    channel = app.connect(MainOnlyChannelTentacle(config=_entry_config(stream=False)))
    event = _event(chat_type="group")
    [trigger] = await app.threads.record_inbounds([event])
    await kicked(app, DrivenAwakeSignal([event], trigger_message=trigger))
    main = await app.threads.get(trigger.thread_id)
    assert main is not None
    assert not main.conversations
    assert main.active_agent_tentacle_id is None
    [turn] = agent.turns
    assert turn.thread_id is not None
    task = await app.threads.get(turn.thread_id)
    assert task is not None
    assert task.parent_thread_id == main.id
    assert task.entry_message_id == trigger.id
    assert task.owner_id == event.sender.user_id
    assert task.active_agent_tentacle_id == agent.id
    assert turn.address.chat_type == "group"
    assert turn.source_thread_message_ids == []
    assert channel.sub_threads == []


@pytest.mark.parametrize(
    ("platform_threads", "quote_answer"), [(False, False), (False, True), (True, False)]
)
@pytest.mark.parametrize("quote_content", [False, True])
async def test_group_quotes_continue_or_fork_only_the_callers_history(
    platform_threads: bool,
    quote_answer: bool,
    quote_content: bool,
) -> None:
    app = Octomate()
    alice = await a_user("alice", profiles={"im": "alice"})
    bob = await a_user("bob", profiles={"im": "bob"})
    inputs: list[str] = []

    async def stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str]:
        inputs.append(str(messages))
        yield f"private-result-{len(inputs)}"

    agent = app.connect(_inkling(app, "unused"))
    config = _entry_config(stream=False)
    config.recap = ChatRecapConfig(messages=0)
    channel_type = FakeChannelTentacle if platform_threads else MainOnlyChannelTentacle
    channel = app.connect(channel_type(config=config))
    with agent.agent.override(model=FunctionModel(stream_function=stream)):
        entry = _event(message_id="entry", text="public request", chat_type="group")
        entry.sender.user_id = alice.id
        [stored] = await app.threads.record_inbounds([entry])
        await kicked(app, DrivenAwakeSignal([entry], trigger_message=stored))
        main = await app.threads.get(stored.thread_id)
        assert main is not None
        original = await app.threads.quoted_task(main, "entry", alice.id)
        assert original is not None

        followup = _event(
            message_id="followup",
            text="later private detail",
            chat_type="group",
            thread_id=(original.channel_thread_id or "") if platform_threads else "",
        )
        followup.sender.user_id = alice.id
        followup.reply_id = "entry"
        if quote_answer:
            main = await app.threads.get(main.id, with_messages=True)
            assert main is not None
            reply = next(
                message for message in main.messages if message.actor_kind == "agent"
            )
            assert reply.platform_message_id is not None
            followup.reply_id = reply.platform_message_id
        [stored] = await app.threads.record_inbounds([followup])
        await kicked(app, DrivenAwakeSignal([followup], trigger_message=stored))
        assert "private-result-1" in inputs[1]

        for user in (alice, bob):
            quote = _event(
                message_id=f"quote-{user.username}",
                user_id=user.username,
                text="quoted followup",
                chat_type="group",
            )
            quote.sender.user_id = user.id
            quote.reply_id = "entry"
            reference = ReplyData(id="entry")
            if quote_content:
                reference["content"] = "public request"
            quote.segments.insert(0, ReplySegment(data=reference))
            [stored] = await app.threads.record_inbounds([quote])
            await kicked(app, DrivenAwakeSignal([quote], trigger_message=stored))

    assert len(inputs) == 4
    assert "private-result-1" in inputs[2]
    assert "private-result-2" in inputs[2]
    assert "later private detail" in inputs[2]
    assert "[reply: entry]" in inputs[3]
    assert inputs[3].count("public request") == int(quote_content)
    assert "Quoted message (reference):" not in inputs[3]
    assert "private-result-1" not in inputs[3]
    assert "private-result-2" not in inputs[3]
    assert "later private detail" not in inputs[3]
    assert channel.sub_threads == []
    if platform_threads:
        fork = await app.threads.quoted_task(main, "quote-alice", alice.id)
        assert fork is not None
        assert fork.id != original.id
        assert fork.channel_thread_id == "quote-alice"
        assert original.channel_thread_id == "entry"
    source = await app.conversations.ensure(original.id, agent_tentacle_id=agent.id)
    original_history = str(await app.conversations.history(source.id))
    assert "private-result-2" in original_history
    assert ("private-result-3" in original_history) is not platform_threads
    assert "private-result-4" not in original_history


async def _kicked_twice(
    recap: ChatRecapConfig | None = None,
    *,
    thread_id: str = "",
    chat_type: ChatType = "dm",
) -> FakeAgent:
    """Two kicks on one surface, with the first one's messages settled behind the
    thread cursor — which is the state a second kick actually arrives in."""
    octomate = Octomate()
    entry = FakeAgent(reception_output="handled")
    config = _entry_config(stream=False)
    if recap is not None:
        config = config.model_copy(update={"recap": recap})
    channel = FakeChannelTentacle(config=config)
    _register_agents(octomate, entry)
    octomate.connect(channel)

    settled = _event(
        message_id="m1",
        text="the auth bug is in login",
        thread_id=thread_id,
        chat_type=chat_type,
    )
    [first] = await octomate.threads.record_inbounds([settled])
    await kicked(octomate, DrivenAwakeSignal([settled], trigger_message=first))

    asking = _event(
        message_id="m2",
        text="what did we decide",
        thread_id=thread_id,
        chat_type=chat_type,
    )
    [second] = await octomate.threads.record_inbounds([asking])
    await kicked(octomate, DrivenAwakeSignal([asking], trigger_message=second))
    return entry


async def test_a_group_kick_sees_the_chat_before_it() -> None:
    entry = await _kicked_twice(chat_type="group")

    prompt = str(entry.turns[-1].prompt)
    assert prompt.startswith("<chat_recap>")
    assert RECAP_HEADER in prompt
    assert "the auth bug is in login" in prompt
    # What a person wrote is the body, outside the marking — and it is all that is
    # left once a render takes the system's own additions back out.
    assert untagged(prompt) == (
        "anonymous (alice, user:gateway-owner) #msg:m2:\nwhat did we decide"
    )
    assert entry.turns[-1].source_thread_message_ids == []
    assert entry.turns[0].thread_id != entry.turns[1].thread_id
    assert entry.turns[0].conversation_id != entry.turns[1].conversation_id


@pytest.mark.parametrize("thread_id", ["", "t1"], ids=["dm", "thread"])
async def test_a_continuing_conversation_gets_no_recap(thread_id: str) -> None:
    """A thread's context is the conversation it already carries, and repeating it
    in the prompt would send the same messages twice."""
    entry = await _kicked_twice(thread_id=thread_id)

    prompt = str(entry.turns[-1].prompt)
    assert "<chat_recap>" not in prompt
    assert "the auth bug is in login" not in prompt
    assert entry.turns[0].conversation_id == entry.turns[1].conversation_id
    assert entry.turns[0].thread_id == entry.turns[1].thread_id
    assert len(entry.turns[1].source_thread_message_ids) == 1
    assert (
        entry.turns[1].source_thread_message_ids
        != entry.turns[0].source_thread_message_ids
    )


async def test_the_recap_is_cut_at_the_configured_ceiling() -> None:
    """One pasted log would otherwise be the whole slice."""
    entry = await _kicked_twice(
        ChatRecapConfig(messages=16, characters=11), chat_type="group"
    )

    prompt = str(entry.turns[-1].prompt)
    assert "the auth bug\u2026" not in prompt
    assert "the auth bu\u2026" in prompt


async def test_a_channel_can_turn_the_recap_off() -> None:
    entry = await _kicked_twice(ChatRecapConfig(messages=0), chat_type="group")

    prompt = str(entry.turns[-1].prompt)
    assert "<chat_recap>" not in prompt
    assert "the auth bug is in login" not in prompt


async def test_a_teleport_into_a_sub_thread_leaves_a_row_in_the_room() -> None:
    """The opener is a real message in the room — the new thread hangs off it — but
    it went out through the ink, not the ledger. The room's next kick reads the
    ledger, so without the row the work just stops mid-chat with nothing saying
    where it went."""
    octomate = Octomate()
    entry = FakeAgent(
        reception_teleport="Working on it",
        reception_output="continued in the thread",
    )
    channel = FakeChannelTentacle(config=_entry_config(stream=False))
    _register_agents(octomate, entry)
    octomate.connect(channel)

    await kicked(octomate, DrivenAwakeSignal([_event(text="please debug")]))

    room = await a_loaded_thread(octomate.threads, _key())
    [opener] = [
        message for message in room.messages if message.message_text == "Working on it"
    ]
    assert opener.direction == "outbound"
    assert opener.agent_tentacle_id == entry.id
    # The opener's own id, so the ledger and the platform name one message: it is
    # the message the sub-thread hangs off.
    assert opener.platform_message_id == "hint-thread"


def _inkling(octomate: Octomate, stream_text: str) -> InklingTentacle:
    async def stream(
        messages: list[ModelMessage],
        info: AgentInfo,
    ) -> AsyncIterator[str]:
        yield stream_text

    model = FunctionModel(stream_function=stream, model_name="scripted")
    return InklingTentacle(
        "inkling",
        octomate,
        auth=octomate.auth,
        habitats=octomate.habitats["native"],
        agent=cast(
            Agent[None, InklingOutput],
            Agent(
                model,
                deps_type=type(None),
                output_type=[str],
                capabilities=[AskCapability()],
            ),
        ),
        models={"test": model},
        conversation_manager=octomate.conversations,
        gateway=False,
    )


async def test_group_task_memory_is_shared_only_with_the_same_owner() -> None:
    alice = await a_user("alice", profiles={"im": "alice"})
    bob = await a_user("bob", profiles={"im": "bob"})
    app = Octomate()
    agent = app.connect(_inkling(app, "done"))
    app.connect(FakeChannelTentacle(config=_entry_config(stream=False)))
    captures: list[str] = []

    async def respond(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        captures.append(ModelMessagesTypeAdapter.dump_json(messages).decode())
        assert "write_memory" in {tool.name for tool in info.function_tools}
        if len(captures) == 1:
            yield {
                0: DeltaToolCall(
                    name="write_memory",
                    json_args='{"content":"prefers violet"}',
                    tool_call_id="memory",
                )
            }
        else:
            yield "done"

    task_ids: set[UUID7] = set()
    with agent.agent.override(model=FunctionModel(stream_function=respond)):
        for index, owner in enumerate((alice, bob, alice)):
            calls_before = len(captures)
            event = _event(
                message_id=f"task-{index}",
                user_id=owner.username,
                text="remember this" if index == 0 else "what do you remember?",
                chat_type="group",
            )
            event.sender.user_id = owner.id
            [trigger] = await app.threads.record_inbounds([event])
            await kicked(app, DrivenAwakeSignal([event], trigger_message=trigger))
            assert len(captures) > calls_before
            async with async_session() as session:
                task = await session.one(
                    Thread, expressions=[Thread["entry_message_id"] == trigger.id]
                )
            assert task.owner_id == owner.id
            task_ids.add(task.id)
            if index == 1:
                assert "prefers violet" not in captures[-1]
            elif index == 2:
                assert "prefers violet" in captures[-1]
    assert len(task_ids) == 3


async def test_reception_records_and_binds_outbound_thread_message() -> None:
    octomate = Octomate()
    agent = _inkling(octomate, "all done!")
    channel = FakeChannelTentacle(config=_entry_config(stream=False))
    octomate.connect(agent)
    octomate.connect(channel)

    await kicked(octomate, DrivenAwakeSignal([_event(text="please answer")]))

    thread = await octomate.threads.ensure(_key())
    conversation = await octomate.conversations.ensure(
        thread.id, agent_tentacle_id="inkling"
    )
    model_message = (
        await octomate.conversations.search_messages(
            conversation.id, "all done", role="assistant"
        )
    )[0]
    chat_messages = await _agent_rows(thread.id, "all done")
    async with async_session() as session:
        stored_message = await session.one_or_none(
            ThreadMessage,
            expressions=[ThreadMessage["id"] == chat_messages[0].id],
        )
        assert stored_message is not None
        await stored_message.model_messages

    assert channel.sent[0][2][0]["text"] == "all done!"
    assert chat_messages[0].platform_message_id == "sent-1"
    assert stored_message.model_messages[0].id == model_message.id


async def test_dm_model_receives_previous_turn_once() -> None:
    requests: list[list[ModelMessage]] = []
    conversation_ids: list[UUID7] = []

    async def stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str]:
        requests.append(list(messages))
        yield "noted"

    app = Octomate()
    agent = _inkling(app, "unused")
    app.connect(agent)
    channel = app.connect(FakeChannelTentacle(config=_entry_config(stream=False)))
    with agent.agent.override(model=FunctionModel(stream_function=stream)):
        for message_id, prompt in (
            ("m1", "remember the blue door"),
            ("m2", "continue"),
        ):
            message = _event(message_id=message_id, text=prompt)
            [stored] = await app.threads.record_inbounds([message])
            await kicked(app, DrivenAwakeSignal([message], trigger_message=stored))
            thread = await app.threads.ensure(_key())
            conversation = await app.conversations.ensure(
                thread.id, agent_tentacle_id=agent.id
            )
            conversation_ids.append(conversation.id)

    assert len(requests) == 2
    assert len(set(conversation_ids)) == 1
    assert channel.sub_threads == []
    thread = await a_loaded_thread(app.threads, _key())
    assert thread.owner_id == GATEWAY_OWNER.id
    assert [
        message.platform_message_id
        for message in thread.messages
        if message.direction == "inbound"
    ] == ["m1", "m2"]
    prompts = [
        str(part.content)
        for message in requests[1]
        for part in message.parts
        if isinstance(part, UserPromptPart)
    ]
    assert sum("remember the blue door" in prompt for prompt in prompts) == 1
    assert sum("#msg:m2:\ncontinue" in prompt for prompt in prompts) == 1
    assert all("<chat_recap>" not in prompt for prompt in prompts)


async def test_slack_dm_main_starts_tasks_and_thread_replies_continue_them() -> None:
    app = Octomate()
    owner = await a_user("slack-owner", profiles={"slack": "U1"})
    agent = app.connect(_inkling(app, "unused"))
    ink = FakeSlackInk()
    channel = app.connect(slack_channel(ink, app.deferred_actions))
    channel.self_profile = UserProfile(
        channel_tentacle_id="slack", channel_user_id="bot"
    )
    requests: list[list[ModelMessage]] = []
    entries: list[ThreadMessage] = []

    async def stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str]:
        requests.append(list(messages))
        yield f"answer {len(requests)}"

    first_id = "1710000000.000100"
    second_id = "1710000000.000200"
    with agent.agent.override(model=FunctionModel(stream_function=stream)):
        for message_id, thread_id, text in (
            (first_id, "", "investigate blue"),
            (second_id, "", "investigate green"),
            ("1710000000.000300", first_id, "continue blue"),
        ):
            event = await channel.chromo.sip(
                {
                    "channel": "D1",
                    "channel_type": "im",
                    "user": "U1",
                    "ts": message_id,
                    "thread_ts": thread_id,
                    "text": text,
                }
            )
            assert event is not None
            event.tentacle_id = channel.id
            event.sender = UserProfile(
                channel_tentacle_id=channel.id, channel_user_id="U1", user_id=owner.id
            )
            [stored] = await app.threads.record_inbounds([event])
            if not thread_id:
                entries.append(stored)
            result = await kicked(
                app, DrivenAwakeSignal([event], trigger_message=stored)
            )
            assert isinstance(result, ReflexResult)
            assert result.target.address is not None
            assert not result.target.address.shared

    main = await app.threads.get(entries[0].thread_id)
    assert main is not None
    assert main.id == entries[1].thread_id
    assert main.kind == "dm"
    assert main.owner_id == owner.id
    assert not main.conversations
    async with async_session() as session:
        assert await session.get(ThreadCursor, main.id) is None
    tasks = [
        await app.threads.ensure(ChannelAddress("slack", "thread", "D1", "U1", root))
        for root in (first_id, second_id)
    ]
    assert tasks[0].id != tasks[1].id
    assert [task.entry_message_id for task in tasks] == [entry.id for entry in entries]
    assert all(task.owner_id == owner.id for task in tasks)
    assert [stream["thread_ts"] for stream in ink.streams] == [
        first_id,
        second_id,
        first_id,
    ]
    assert len(requests) == 3
    assert "answer 1" in str(requests[2])
    assert "answer 2" not in str(requests[2])
    assert "continue blue" in str(requests[2])
    for entry in main.messages:
        assert not await entry.model_messages


async def test_reception_persists_before_channel_presentation() -> None:
    octomate = Octomate()
    agent = _inkling(octomate, "still persisted")
    channel = FakeChannelTentacle(config=_entry_config(stream=False))
    channel.feelers.markdown = FailingMarkdownFeeler()
    octomate.connect(agent)
    octomate.connect(channel)

    # The channel's failure is its own: the kick that recorded the reply is done.
    await kicked(octomate, DrivenAwakeSignal([_event(text="please answer")]))

    thread = await octomate.threads.ensure(_key())
    conversation = await octomate.conversations.ensure(
        thread.id, agent_tentacle_id="inkling"
    )
    model_message = (
        await octomate.conversations.search_messages(
            conversation.id, "still persisted", role="assistant"
        )
    )[0]
    chat_messages = await _agent_rows(thread.id, "still persisted")
    assert len(chat_messages) == 1
    assert chat_messages[0].platform_message_id is None
    assert model_message is not None


async def test_connect_rejects_duplicates() -> None:
    octomate = Octomate()
    octomate.connect(FakeAgent())
    octomate.connect(FakeChannelTentacle())

    with pytest.raises(ValueError, match="tentacle 'inkling' already connected"):
        octomate.connect(FakeAgent())
    with pytest.raises(ValueError, match="tentacle 'im' already connected"):
        octomate.connect(FakeChannelTentacle())


def test_connect_holds_a_tentacle_of_no_particular_kind() -> None:
    # A bare tentacle — a provider that is neither agent nor channel — is held
    # and bound like any other, and shows in no typed view.
    octomate = Octomate()
    tentacle = Tentacle("bare", Octomate())

    result = octomate.connect(tentacle)

    assert result is tentacle
    assert tentacle.octomate is octomate
    assert list(octomate.tentacles) == ["bare"]
    assert octomate.tentacles["bare"] is tentacle
    assert octomate.agents == {}
    assert octomate.channels == {}


def test_the_typed_views_follow_each_connect() -> None:
    octomate = Octomate()
    assert octomate.agents == {}

    agent = octomate.connect(FakeAgent())
    channel = octomate.connect(FakeChannelTentacle())

    assert list(octomate.tentacles) == ["inkling", "im"]
    assert octomate.agents == {"inkling": agent}
    assert octomate.channels == {"im": channel}


@pytest.mark.parametrize(
    "ending", ["completed", "deferred", "summon", "teleport", "handed_off"]
)
async def test_status_facts_keep_the_reflex_open_across_runs(ending: str) -> None:
    app = Octomate()
    entry = FakeAgent()
    if ending == "deferred":
        entry.reception_output = DeferredToolRequests(
            approvals=[ToolCallPart("shell", {"cmd": "pwd"}, "call-1")]
        )
    elif ending == "summon":
        entry.reception_summon = SummonDecision(
            agent_id="claude",
            model="opus",
            reason="Continue there.",
            hint="Taking over",
            brief="Finish the work.",
        )
    elif ending in {"teleport", "handed_off"}:
        entry.reception_teleport = "Continue in a thread."
        entry.reception_teleport_resume = ending == "teleport"
    app.connect(entry)
    app.connect(FakeAgent(id="claude"))
    app.connect(FakeChannelTentacle(config=_summon_config(stream=False)))

    message = _event()
    message.sender = await app.users.ensure_profile("im", message.sender)
    async with (
        app.nerves.events.subscribe(
            ThreadTopic(ThreadKey.model_validate(_key()))
        ) as live,
        app.nerves.events.subscribe(ChannelTopic("im")) as channel_live,
    ):
        await kicked(app, DrivenAwakeSignal([message]))
        events = [impulse.event for impulse in held(live)]
        channel_events = [impulse.event for impulse in held(channel_live)]
    assert channel_events[0] == events[0]
    assert channel_events[-1] == events[-1]

    assert isinstance(events[0], ReflexAwakeEvent)
    assert isinstance(events[-1], ReflexAsleepEvent)
    assert events[-1].outcome == (
        ending if ending in {"deferred", "handed_off"} else "completed"
    )
    assert sum(isinstance(event, ReflexAwakeEvent) for event in events) == 1
    assert sum(isinstance(event, ReflexAsleepEvent) for event in events) == 1
    async with async_session() as session:
        [kick] = await session.list(Kick, limit=None)
    assert kick.outcome == events[-1].outcome
    assert kick.woke_at <= kick.slept_at
    phases = [
        event.phase for event in events if isinstance(event, ReflexPhaseChangedEvent)
    ]
    assert phases[:2] == ["preparing", "routing"]
    assert phases[-1] == "finalizing"
    ended = [event.outcome for event in events if isinstance(event, RunEndedEvent)]
    assert (
        ended
        == {
            "completed": ["completed"],
            "deferred": ["deferred"],
            "summon": ["completed", "completed"],
            "teleport": ["deferred", "completed"],
            "handed_off": ["deferred"],
        }[ending]
    )
    active = False
    for event in events:
        if isinstance(event, RunStartedEvent):
            assert not active
            active = True
        elif isinstance(event, RunActivityChangedEvent):
            assert active
        elif isinstance(event, RunEndedEvent):
            assert active
            active = False
    assert not active
    if ending in {"summon", "teleport", "handed_off"}:
        moving = next(
            i
            for i, event in enumerate(events)
            if isinstance(event, ReflexPhaseChangedEvent) and event.phase == "moving"
        )
        ends = [i for i, event in enumerate(events) if isinstance(event, RunEndedEvent)]
        assert ends[0] < moving < len(events) - 1
        if len(ends) == 2:
            assert moving < ends[1]
    if ending == "deferred":
        [batch] = [event for event in events if isinstance(event, ActionBatchEvent)]
        assert batch.response_mode == "resume"
        assert batch.blocks_run is True

        entry.reception_output = "Resumed and finished."
        [approval] = batch.approvals
        assert approval.batch_id is not None
        async with app.nerves.events.subscribe(
            ThreadTopic(ThreadKey.model_validate(_key()))
        ) as live:
            await kicked(
                app,
                DeferredActionBatchResponse(
                    batch_id=approval.batch_id,
                    approvals={approval.id: True},
                ),
            )
            resumed = [impulse.event for impulse in held(live)]
        [started] = [event for event in resumed if isinstance(event, RunStartedEvent)]
        assert started.sender is not None
        assert started.sender.id == message.sender.id
        assert resumed[-1] == ReflexAsleepEvent(outcome="completed")
        assert [
            event.outcome for event in resumed if isinstance(event, RunEndedEvent)
        ] == ["completed"]
        original, continued = entry.turns
        assert continued.thread_id == original.thread_id
        assert continued.conversation_id == original.conversation_id
        assert continued.session is not None
        assert continued.session.user_profile.user_id == message.sender.user_id
        assert continued.invocation.owner_id == message.sender.user_id
        assert [volume.id for volume in continued.invocation.workspace.volumes] == [
            volume.id for volume in original.invocation.workspace.volumes
        ]


@pytest.mark.parametrize("phase", ["preparation", "execution", "finalization"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_status_outcomes_survive_failed_or_cancelled_lifecycle(
    phase: str,
    cancel: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = await a_user()
    event = _event()
    event.sender.user_id = owner.id
    app = Octomate()
    app.connect(FakeAgent())
    app.connect(FakeChannelTentacle(config=_entry_config(stream=False)))
    failure = AsyncMock(
        side_effect=asyncio.CancelledError if cancel else RuntimeError("stopped")
    )
    send = Fiber.send

    async def fail_send(fiber: Fiber[Impulse], impulse: Impulse) -> None:
        if isinstance(impulse.event, HabitatPreparationEvent):
            await failure()
        await send(fiber, impulse)

    if phase == "preparation":
        monkeypatch.setattr(ReflexDeps, "resources", failure)
    elif phase == "execution":
        monkeypatch.setattr(Fiber, "send", fail_send)
    else:

        @asynccontextmanager
        async def finalizing(*_args: object) -> AsyncGenerator[None]:
            yield
            await failure()

        monkeypatch.setattr(ReflexDeps, "finalizing", finalizing)

    async with app.nerves.events.subscribe(
        ThreadTopic(ThreadKey.model_validate(_key()))
    ) as live:
        with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
            await kicked(app, DrivenAwakeSignal([event]))
        events = [impulse.event for impulse in held(live)]

    assert events[-1] == ReflexAsleepEvent(outcome="cancelled" if cancel else "failed")
    async with async_session() as session:
        [kick] = await session.list(Kick, limit=None)
    assert kick.outcome == ("cancelled" if cancel else "failed")
    ended = [event.outcome for event in events if isinstance(event, RunEndedEvent)]
    assert (
        ended
        == {
            "preparation": [],
            "execution": ["cancelled" if cancel else "failed"],
            "finalization": ["completed"],
        }[phase]
    )
    assert not app.active_reflexes
