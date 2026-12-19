"""Awake signals retain their shape through the nerve's serialization boundary."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from arcanus import Relation
from pydantic import ValidationError
from uuid_utils.compat import uuid7

from octomate.nerve import InvocationTopic, Nerves
from octomate.schemas.commands import CommandContext, CommandIntent
from octomate.schemas.conversation import ChannelAddress, Conversation
from octomate.schemas.events import MessageEvent
from octomate.schemas.segments import TextSegment
from octomate.schemas.thread import ThreadMessage
from octomate.schemas.triage import SchemeDecision, SummonDecision, TeleportDecision
from octomate.schemas.user import UserProfile
from octomate.signals import (
    AsleepSignal,
    AwakeSignal,
    BaseSignal,
    CommandSignal,
    ContinueSignal,
    DeferredActionBatchResponse,
    DrivenAwakeSignal,
    DrivenGatewaySignal,
    NativeAwakeSignal,
    NativeGatewaySignal,
    NudgeSignal,
    Signal,
    SummonSignal,
    signal_adapter,
)
from tests.support.nerve import held

ADDRESS = ChannelAddress("web", "dm", "user", "user")


@pytest.fixture(
    params=[
        "message",
        "command",
        "new_command",
        "deferred",
        "native",
        "native_awake",
        "driven",
        "summon",
        "continue",
    ]
)
def awake(request: pytest.FixtureRequest) -> Signal:
    owner_id = uuid7()
    profile = UserProfile(
        channel_tentacle_id="web",
        channel_user_id="user",
        name="Caller",
        user_id=owner_id,
    )
    decision = SummonDecision(
        agent_id="agent",
        model=None,
        reason="Selected",
        hint="Starting",
        brief="The task",
    )
    match request.param:
        case "message":
            return DrivenAwakeSignal(
                messages=[
                    MessageEvent(
                        tentacle_id="web",
                        chat_id="user",
                        user_id="user",
                        sender=profile,
                    )
                ],
                trigger_message=ThreadMessage(
                    thread_id=uuid7(),
                    sender_id=profile.id,
                    direction="inbound",
                    actor_kind="human",
                    platform_message_id="entry",
                    reply_id="quoted",
                ),
                agent_id="agent",
            )
        case "command" | "new_command":
            return CommandSignal(
                context=CommandContext(
                    agent_id="agent",
                    user_id=uuid7(),
                    address=ADDRESS,
                    cwd=Path("/habitat/workspace"),
                    conversation=Conversation(
                        thread_id=uuid7(), agent_tentacle_id="agent"
                    )
                    if request.param == "command"
                    else None,
                    model="selected-model",
                    permission_mode="plan",
                ),
                intent=CommandIntent(command_id="compact", arguments="keep this"),
                delivery_id="delivery",
            )
        case "deferred":
            return DeferredActionBatchResponse(
                batch_id=uuid7(),
                answers={uuid7(): ["one", "two"]},
                approvals={uuid7(): True},
                allow_session=True,
            )
        case "native_awake":
            return NativeAwakeSignal(
                agent_id="agent",
                conversation_id=uuid7(),
                address=ADDRESS,
                user_profile=profile,
            )
        case "native":
            return NativeGatewaySignal(
                decision=SchemeDecision(
                    hint="Continue privately", brief="The task", destination=ADDRESS
                ),
                agent_id="agent",
                user_profile=profile,
                owner_id=owner_id,
                source=ADDRESS,
            )
        case "driven":
            return DrivenGatewaySignal(
                thread_id=uuid7(),
                decision=TeleportDecision(
                    agent_id="agent", hint="Move", destination=ADDRESS
                ),
                agent_id="agent",
                user_profile=profile,
                owner_id=owner_id,
                source=ADDRESS,
            )
        case "summon":
            return SummonSignal(
                decision=decision,
                destination=ADDRESS,
                agent_id="requester",
                user_profile=profile,
                owner_id=owner_id,
                source_conversation_id=uuid7(),
                project="project",
            )
        case "continue":
            return ContinueSignal(
                decision=decision,
                destination=ADDRESS,
                agent_id="requester",
                user_profile=UserProfile(
                    channel_tentacle_id="web", channel_user_id="user"
                ),
                thread_id=uuid7(),
                origin=ADDRESS,
                source_address=ADDRESS,
            )
        case _:
            raise ValueError(f"Unknown test variant: {request.param}")


def test_existing_awakes_round_trip_without_translation(awake: Signal) -> None:
    assert isinstance(awake, AwakeSignal)
    assert isinstance(awake, BaseSignal)
    encoded = signal_adapter.dump_json(awake)
    received = signal_adapter.validate_json(encoded)
    assert type(received) is type(awake)
    assert signal_adapter.dump_json(received) == encoded
    if isinstance(received, DrivenAwakeSignal):
        assert received.address == ADDRESS
        assert received.trigger_message is not None
        assert received.trigger_message.platform_message_id == "entry"
        assert received.trigger_message.reply_id == "quoted"
        assert received
    if isinstance(received, CommandSignal):
        assert received.context.cwd == Path("/habitat/workspace")
        assert received.intent.arguments == "keep this"
    if isinstance(received, NativeGatewaySignal | DrivenGatewaySignal | SummonSignal):
        assert received.owner_id == received.user_profile.user_id
    if isinstance(received, ContinueSignal):
        assert received.user_profile.user_id is None


@pytest.mark.parametrize("awake", ["native", "driven", "summon"], indirect=True)
def test_gateway_signals_reject_a_missing_owner_at_construction(awake: Signal) -> None:
    assert isinstance(awake, NativeGatewaySignal | DrivenGatewaySignal | SummonSignal)
    with pytest.raises(ValidationError, match="owner_id"):
        replace(awake, owner_id=None)


@pytest.mark.parametrize("awake", ["native", "driven", "summon"], indirect=True)
@pytest.mark.parametrize("registered", [False, True])
def test_gateway_signals_require_the_profiles_own_owner(
    awake: Signal, registered: bool
) -> None:
    assert isinstance(awake, NativeGatewaySignal | DrivenGatewaySignal | SummonSignal)
    profile = UserProfile(user_id=uuid7() if registered else None)
    with pytest.raises(ValidationError, match="owner does not match"):
        replace(awake, user_profile=profile)


@pytest.mark.parametrize("awake", ["native", "driven", "summon"], indirect=True)
@pytest.mark.parametrize("missing", [False, True])
def test_gateway_signals_reject_ownerless_serialized_input(
    awake: Signal, missing: bool
) -> None:
    payload = signal_adapter.dump_python(awake, mode="json")
    if missing:
        del payload["owner_id"]
    else:
        payload["owner_id"] = None
    with pytest.raises(ValidationError, match="owner_id"):
        signal_adapter.validate_python(payload)


async def test_awakes_use_the_same_signal_nerve(awake: Signal) -> None:
    nerves = Nerves()
    topic = InvocationTopic(uuid7())
    async with (
        nerves.signals.subscribe(topic) as incoming,
        nerves.events.subscribe(topic) as events,
    ):
        nerves.signals.dispatch(topic, awake)
        assert await incoming.receive() is awake
        assert held(events) == []
    assert not nerves.signals.subscribers


def test_nudge_carries_messages_without_waking_a_reflex() -> None:
    sender = UserProfile(channel_user_id="alice", name="Alice")
    message = ThreadMessage(
        thread_id=uuid7(),
        direction="inbound",
        actor_kind="human",
        user_id="alice",
        sender_id=sender.id,
        sender=Relation(sender),
        segments=[TextSegment(data={"text": "Change course"})],
    )
    signal = signal_adapter.validate_json(
        signal_adapter.dump_json(NudgeSignal([message]))
    )
    assert isinstance(signal, NudgeSignal)
    assert not isinstance(signal, AwakeSignal)
    [received] = signal.messages
    assert received.id == message.id
    assert received.render_prompt() == "Alice (alice):\nChange course"
    with pytest.raises(ValidationError, match="at least 1"):
        NudgeSignal([])


def test_interrupt_remains_a_control_not_a_second_run_request() -> None:
    signal = AsleepSignal(invocation_id=uuid7())
    assert isinstance(signal, BaseSignal)
    assert not isinstance(signal, AwakeSignal)
    assert signal_adapter.validate_json(signal_adapter.dump_json(signal)) == signal
    with pytest.raises(ValidationError, match="exactly one invocation or thread"):
        signal_adapter.validate_python({"event_kind": "asleep_signal"})


@pytest.mark.parametrize(
    "kind",
    [
        "run_agent_signal",
        "deferred_response_signal",
        "message_reflex_signal",
        "command_reflex_signal",
        "resume_reflex_signal",
        "native_gateway_reflex_signal",
        "driven_gateway_reflex_signal",
        "summon_reflex_signal",
    ],
)
def test_superseded_signal_tags_are_not_accepted(kind: str) -> None:
    with pytest.raises(ValidationError, match="union_tag_invalid"):
        signal_adapter.validate_python({"event_kind": kind})


def test_message_dispatch_rejects_invented_execution_fields() -> None:
    with pytest.raises(ValidationError, match="Unexpected keyword argument"):
        signal_adapter.validate_python(
            {"event_kind": "driven_awake_signal", "messages": [], "priming": {}}
        )
