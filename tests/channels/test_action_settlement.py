"""Answers from another surface redraw the persisted IM cards through the nerve."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from typing import Literal
from unittest.mock import AsyncMock

import discord
import httpx2
import pytest
from pydantic import SecretStr
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import DeferredToolRequests

from octomate.database import async_session
from octomate.events import (
    ActionBatchAnsweredEvent,
    ActionBatchEvent,
    ActionBatchUpdatedEvent,
    RunEndedEvent,
    RunStartedEvent,
)
from octomate.nerve import ChannelTopic, Impulse
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.deferred import DeferredActionBatch
from octomate.schemas.user import UserProfile
from octomate.signals import DeferredActionBatchResponse
from octomate.tentacles.feelers.output import DefaultTimelineFeeler
from octomate.types.deferred import DeferredBatchStatus
from octomate.types.json import JsonObject
from tentacles.discord.feelers.actions import DiscordComponentRouter
from tentacles.discord.feelers.approvals import DiscordApprovalFeeler
from tentacles.discord.feelers.questions import DiscordAskQuestionFeeler
from tentacles.discord.ink import DiscordInk
from tentacles.lark.feelers.approvals import LarkApprovalFeeler
from tentacles.lark.feelers.questions import LarkAskQuestionFeeler
from tentacles.lark.ink import LarkInk
from tentacles.slack.feelers.approvals import SlackApprovalFeeler
from tentacles.slack.feelers.questions import SlackAskQuestionFeeler
from tentacles.slack.ink import SlackInk
from tentacles.slack.schema import SlackBlock
from tests.support.channels import FakeChannelTentacle
from tests.support.deferred import CardUpdateScenario, replay_card_updates
from tests.support.managers import THREAD_OWNER_ID, a_conversation_manager, a_thread
from tests.support.nerve import drawing

Mode = Literal["outside", "streaming", "quiet"]


@pytest.fixture(params=["slack", "discord", "lark", "plaintext"])
async def surface(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[FakeChannelTentacle, AsyncMock]]:
    channel = FakeChannelTentacle(id=request.param)
    edits = AsyncMock()
    sends = AsyncMock(side_effect=["701", "702", "703"])
    async with httpx2.AsyncClient() as http:
        if channel.id == "slack":
            ink = SlackInk(SecretStr("unused"))
            monkeypatch.setattr(ink, "send_message", sends)
            monkeypatch.setattr(ink, "update_message", edits)
            channel.feelers.approvals = SlackApprovalFeeler(ink)
            channel.feelers.ask_questions = SlackAskQuestionFeeler(ink)
        elif channel.id == "discord":
            ink = DiscordInk(discord.Client(intents=discord.Intents.none()), http=http)
            monkeypatch.setattr(ink, "send_message", sends)
            monkeypatch.setattr(ink, "edit_message", edits)
            channel.feelers.approvals = DiscordApprovalFeeler(ink)
            channel.feelers.ask_questions = DiscordAskQuestionFeeler(ink)
        elif channel.id == "lark":
            ink = LarkInk("unused", SecretStr("unused"))
            monkeypatch.setattr(ink, "send_message", sends)
            monkeypatch.setattr(ink, "patch_card", edits)
            channel.feelers.approvals = LarkApprovalFeeler(ink)
            channel.feelers.ask_questions = LarkAskQuestionFeeler(ink)
        channel.feelers.timeline = DefaultTimelineFeeler(
            ink=channel.ink,
            chromo=channel.chromo,
            approvals=channel.feelers.approvals,
            ask_questions=channel.feelers.ask_questions,
            oauth=channel.feelers.oauth,
            deferred_actions=channel.managers.deferred_actions,
            files=channel.managers.files,
            workspaces=channel.managers.workspaces,
        )
        yield channel, edits


@pytest.fixture
async def batch(
    surface: tuple[FakeChannelTentacle, AsyncMock], in_memory_engine
) -> DeferredActionBatch:
    channel, _ = surface
    address = ChannelAddress(channel.id, "thread", "400", "100", "500")
    conversation = await a_conversation_manager().ensure(
        await a_thread(), agent_tentacle_id="inkling"
    )
    async with async_session() as session:
        session.add(
            UserProfile(
                channel_tentacle_id=channel.id,
                channel_user_id="100",
                user_id=THREAD_OWNER_ID,
            )
        )
        await session.commit()
    manager = channel.octomate.deferred_actions
    batch = await manager.create_batch(
        conversation=conversation,
        agent_tentacle_id="inkling",
        run_name="react",
        source_address=address,
        target_address=address,
        target_mode="main",
        decision=None,
        response_mode="resume",
        requests=DeferredToolRequests(
            approvals=[
                ToolCallPart("shell", {"cmd": "pwd"}, "approve-one"),
                ToolCallPart("shell", {"cmd": "ls"}, "approve-two"),
            ],
            calls=[
                ToolCallPart(
                    "ask_questions",
                    {
                        "questions": [
                            {
                                "question": "Region?",
                                "choices": ["us", "eu"],
                                "multi_select": True,
                            },
                            {"question": "Anything else?"},
                        ]
                    },
                    "questions",
                )
            ],
        ),
    )
    await channel.feelers.present_actions(
        address, ActionBatchEvent.from_batch(batch), action_manager=manager
    )
    return await manager.get_batch(batch.id)


async def publish(
    channel: FakeChannelTentacle,
    address: ChannelAddress,
    event: ActionBatchAnsweredEvent | ActionBatchUpdatedEvent,
    mode: Mode,
) -> None:
    channel.config.stream.enabled = mode == "streaming"
    topic = ChannelTopic(channel.id)
    async with drawing(channel):
        if mode != "outside":
            channel.octomate.nerves.events.deliver(
                topic, Impulse(RunStartedEvent(address=address), address)
            )
        channel.octomate.nerves.events.deliver(topic, Impulse(event, address))
        if mode != "outside":
            channel.octomate.nerves.events.deliver(
                topic, Impulse(RunEndedEvent(), address)
            )


def rendered(channel: FakeChannelTentacle, edits: AsyncMock) -> list[str]:
    payloads: list[str] = []
    for call in edits.await_args_list:
        if channel.id == "discord":
            payloads.append(
                json.dumps([call.args[2], call.kwargs["view"].to_components()])
            )
        elif channel.id == "slack":
            payloads.append(json.dumps(call.kwargs["blocks"]))
        else:
            payloads.append(call.args[1])
    return payloads


@pytest.mark.parametrize("surface", ["slack", "discord", "lark"], indirect=True)
@pytest.mark.parametrize("scenario", ["answered", "corrected", "expired"])
async def test_scripted_card_updates_reach_every_posted_card(
    surface: tuple[FakeChannelTentacle, AsyncMock],
    in_memory_engine,
    scenario: CardUpdateScenario,
    caplog: pytest.LogCaptureFixture,
) -> None:
    channel, edits = surface
    address = ChannelAddress(channel.id, "thread", "400", "100", "500")
    async with AsyncExitStack() as stack:
        if channel.id == "discord":
            await stack.enter_async_context(drawing(channel))
        batch = await replay_card_updates(channel, address, scenario)
        if channel.id == "discord":
            assert channel.siphon.reading is not None
            assert not channel.siphon.reading.done()

    assert {
        call.args[0 if channel.id == "lark" else 1] for call in edits.await_args_list
    } == {action.platform_message_id for action in [*batch.questions, *batch.approvals]}
    payloads = rendered(channel, edits)
    if scenario == "expired":
        assert batch.status == "expired"
        assert {action.status for action in batch.questions} == {"expired"}
        assert {action.status for action in batch.approvals} == {"expired"}
        assert "Request expired" in payloads[-1]
    else:
        assert batch.status == "resolved"
        assert [action.status for action in batch.approvals] == ["approved", "denied"]
        assert [action.result for action in sorted(batch.questions)] == [
            ["us" if scenario == "corrected" else "eu"],
            "Submit",
        ]
        assert "Approved" in " ".join(payloads)
        assert "Denied" in " ".join(payloads)
    if scenario == "corrected":
        assert "Scripted validation" in " ".join(payloads[:-1])
        assert "Scripted validation" not in payloads[-1]
        assert all("error" not in action.args for action in batch.questions)
    assert "custom_id" not in payloads[-1]
    assert '"button"' not in payloads[-1]
    assert '"form"' not in payloads[-1]
    assert not [r for r in caplog.records if r.name.startswith("octomate")]


@pytest.mark.parametrize("surface", ["slack"], indirect=True)
async def test_scripted_correction_waits_for_a_slow_card_update(
    surface: tuple[FakeChannelTentacle, AsyncMock],
    in_memory_engine,
) -> None:
    channel, edits = surface
    started = asyncio.Event()
    release = asyncio.Event()

    async def update_message(
        channel_id: str, message_id: str, *, text: str, blocks: list[SlackBlock]
    ) -> bool:
        assert channel_id == "400"
        assert message_id
        assert text
        assert blocks
        if not started.is_set():
            started.set()
            await release.wait()
        return True

    edits.side_effect = update_message
    address = ChannelAddress(channel.id, "thread", "400", "100", "500")
    async with asyncio.TaskGroup() as tasks:
        replay = tasks.create_task(replay_card_updates(channel, address, "corrected"))
        await started.wait()
        try:
            # A platform response can exceed the unit-test drain budget.
            await asyncio.sleep(6)
            assert edits.await_count == 1
        finally:
            release.set()

    batch = replay.result()
    assert batch.status == "resolved"
    assert sorted(batch.questions)[0].result == ["us"]
    assert edits.await_count == 4


@pytest.mark.parametrize("mode", ["outside", "streaming", "quiet"])
@pytest.mark.parametrize("status", ["expired", "failed", "superseded", "completed"])
async def test_closure_settles_every_card_and_preserves_accepted_decisions(
    surface: tuple[FakeChannelTentacle, AsyncMock],
    batch: DeferredActionBatch,
    mode: Mode,
    status: DeferredBatchStatus,
) -> None:
    channel, edits = surface
    manager = channel.octomate.deferred_actions
    approved, pending = batch.approvals
    await manager.resolve_batch(
        DeferredActionBatchResponse(batch_id=batch.id, approvals={approved.id: True})
    )
    channel.config.stream.enabled = mode == "streaming"
    topic = ChannelTopic(channel.id)
    async with drawing(channel):
        if mode != "outside":
            channel.octomate.nerves.events.deliver(
                topic,
                Impulse(
                    RunStartedEvent(address=batch.target_address), batch.target_address
                ),
            )
        await manager.mark_batch(batch.id, status)
        if mode != "outside":
            channel.octomate.nerves.events.deliver(
                topic, Impulse(RunEndedEvent(), batch.target_address)
            )
    stored = await manager.get_batch(batch.id)
    assert stored.closed
    assert [action.status for action in stored.approvals] == [
        "approved",
        "failed" if status == "failed" else "expired",
    ]
    if status != "completed":
        with pytest.raises(ValueError, match="batch already"):
            await manager.resolve_batch(
                DeferredActionBatchResponse(
                    batch_id=batch.id, approvals={pending.id: True}
                )
            )
    if channel.id == "plaintext":
        edits.assert_not_awaited()
        return
    payloads = rendered(channel, edits)
    assert len(payloads) == (2 if channel.id == "slack" else 3)
    assert "Approved" in " ".join(payloads)
    assert "Denied" not in " ".join(payloads)
    assert "Request" in payloads[-1]
    assert "custom_id" not in payloads[-1]
    assert '"button"' not in payloads[-1]
    assert '"form"' not in payloads[-1]
    if channel.id == "discord":
        assert all(
            item.item.disabled
            for call in edits.await_args_list[:2]
            for item in call.kwargs["view"].children
        )


async def test_the_last_approval_closes_previously_answered_questions(
    surface: tuple[FakeChannelTentacle, AsyncMock],
    batch: DeferredActionBatch,
) -> None:
    channel, edits = surface
    first, last = batch.approvals
    manager = channel.octomate.deferred_actions
    await manager.resolve_batch(
        DeferredActionBatchResponse(
            batch_id=batch.id,
            answers={action.id: "done" for action in batch.questions},
            approvals={first.id: True},
        )
    )
    async with drawing(channel):
        await manager.resolve_batch(
            DeferredActionBatchResponse(batch_id=batch.id, approvals={last.id: True})
        )
    if channel.id == "plaintext":
        edits.assert_not_awaited()
        return
    questions = rendered(channel, edits)[-1]
    assert "done" in questions
    assert "custom_id" not in questions
    assert '"button"' not in questions
    assert '"form"' not in questions


async def test_invalid_drafts_stay_editable_with_values_and_feedback(
    surface: tuple[FakeChannelTentacle, AsyncMock],
    batch: DeferredActionBatch,
) -> None:
    channel, edits = surface
    region, other = sorted(batch.questions)
    manager = channel.octomate.deferred_actions
    await manager.resolve_batch(
        DeferredActionBatchResponse(
            batch_id=batch.id, answers={region.id: ["eu"], other.id: "draft"}
        ),
        finalize=False,
    )
    async with drawing(channel):
        await manager.review_questions(
            batch.id, errors={region.id: "Choose another region"}, reset=other.id
        )
    if channel.id == "plaintext":
        edits.assert_not_awaited()
        return
    payloads = rendered(channel, edits)
    assert len(payloads) == (2 if channel.id == "slack" else 1)
    text = payloads[-1]
    assert "Choose another region" in text
    if channel.id == "slack":
        assert '"initial_options"' in text
    elif channel.id == "lark":
        assert '"selected_values":["eu"]' in text
    else:
        assert '"default": true' in text
        _, answers = await DiscordComponentRouter(
            deferred_actions=channel.managers.deferred_actions,
            nerves=channel.managers.nerves,
            channel_tentacle_id=channel.id,
        ).load_questions(batch.id, responder_id="100")
        assert answers == {region.id: ["eu"]}


async def test_a_card_sent_after_closure_is_settled_when_its_id_arrives(
    surface: tuple[FakeChannelTentacle, AsyncMock],
    batch: DeferredActionBatch,
) -> None:
    channel, edits = surface
    manager = channel.octomate.deferred_actions
    await manager.mark_batch(batch.id, "expired")
    async with drawing(channel):
        await manager.mark_action_presented(batch.approvals[0].id, "late-card")
    if channel.id == "plaintext":
        edits.assert_not_awaited()
        return
    assert "late-card" in [
        call.args[0 if channel.id == "lark" else 1] for call in edits.await_args_list
    ]
    assert "Request expired" in " ".join(rendered(channel, edits))


@pytest.mark.parametrize("mode", ["outside", "streaming", "quiet"])
async def test_answers_settle_cards_in_and_out_of_a_run(
    surface: tuple[FakeChannelTentacle, AsyncMock],
    batch: DeferredActionBatch,
    mode: Mode,
) -> None:
    channel, edits = surface
    first, second = batch.approvals
    region, other = sorted(batch.questions)
    response = DeferredActionBatchResponse(
        batch_id=batch.id,
        approvals={first.id: True, second.id: False},
        answers={region.id: ["us", "eu"], other.id: ""},
    )
    await channel.octomate.deferred_actions.resolve_batch(response)
    event = ActionBatchAnsweredEvent.of(response)
    await publish(channel, batch.target_address, event, mode)

    if channel.id == "plaintext":
        edits.assert_not_awaited()
        assert len(channel.sent) == 4
        return
    payloads = rendered(channel, edits)
    assert len(payloads) == (2 if channel.id == "slack" else 3)
    text = " ".join(payloads)
    assert "Approved" in text
    assert "Denied" in text
    assert "Region?" in text
    assert "us, eu" in text
    assert "No answer provided" in text
    if channel.id == "discord":
        assert all(call.args[0] == "500" for call in edits.await_args_list)
        for call in edits.await_args_list[:2]:
            assert all(item.item.disabled for item in call.kwargs["view"].children)
        assert "custom_id" not in payloads[-1]
    else:
        assert '"button"' not in text
        if channel.id == "slack":
            assert all(call.args[0] == "400" for call in edits.await_args_list)
    saved_ids = {
        action.platform_message_id for action in [*batch.approvals, *batch.questions]
    }
    assert {
        call.args[0 if channel.id == "lark" else 1] for call in edits.await_args_list
    } == saved_ids

    # Redelivery and a stale decision must display the accepted, persisted result.
    edits.reset_mock()
    event.approvals[first.id] = False
    await publish(channel, batch.target_address, event, mode)
    assert rendered(channel, edits) == payloads


async def test_partial_answers_keep_the_remaining_controls(
    surface: tuple[FakeChannelTentacle, AsyncMock], batch: DeferredActionBatch
) -> None:
    channel, edits = surface
    first, second = batch.approvals
    region, other = sorted(batch.questions)
    response = DeferredActionBatchResponse(
        batch_id=batch.id, approvals={first.id: True}, answers={region.id: ["eu"]}
    )
    await channel.octomate.deferred_actions.resolve_batch(response)
    await publish(
        channel, batch.target_address, ActionBatchAnsweredEvent.of(response), "outside"
    )
    if channel.id == "plaintext":
        edits.assert_not_awaited()
        return
    payloads = rendered(channel, edits)
    assert len(payloads) == 2
    assert "Region?" in payloads[1]
    assert "eu" in payloads[1]
    if channel.id == "slack":
        assert "Anything else?" in payloads[1]
        blocks = edits.await_args_list[0].kwargs["blocks"]
        value = json.loads(blocks[-1]["elements"][0]["value"])
        assert value["page"] == 1
        assert value["decisions"] == {str(first.id): True}
        assert '"button"' in payloads[1]
    elif channel.id == "discord":
        assert "Question 1 of 2" in payloads[1]
        assert region.id.hex in payloads[1]
        actions, _ = await DiscordComponentRouter(
            deferred_actions=channel.managers.deferred_actions,
            nerves=channel.managers.nerves,
            channel_tentacle_id=channel.id,
        ).load_questions(batch.id, responder_id="100")
        assert [action.id for action in actions] == [region.id, other.id]
    else:
        assert "Anything else?" in payloads[1]
        assert '"tag":"form"' in payloads[1]

    edits.reset_mock()
    response = DeferredActionBatchResponse(
        batch_id=batch.id, approvals={second.id: False}, answers={other.id: "done"}
    )
    await channel.octomate.deferred_actions.resolve_batch(response)
    await publish(
        channel, batch.target_address, ActionBatchAnsweredEvent.of(response), "quiet"
    )
    payloads = rendered(channel, edits)
    assert "Denied" in payloads[0]
    if channel.id == "slack":
        assert "Approved" in payloads[0]
    assert "eu" in payloads[1]
    assert "done" in payloads[1]
    assert "custom_id" not in payloads[1]
    assert '"button"' not in payloads[1]


async def test_unpresented_actions_do_not_edit_a_message(
    surface: tuple[FakeChannelTentacle, AsyncMock], batch: DeferredActionBatch
) -> None:
    channel, edits = surface
    manager = channel.octomate.deferred_actions
    unseen = await manager.create_batch(
        conversation=await a_conversation_manager().get(batch.conversation_id),
        agent_tentacle_id="inkling",
        run_name="react",
        source_address=batch.source_address,
        target_address=batch.target_address,
        target_mode="main",
        decision=None,
        response_mode="resume",
        requests=batch.requests,
    )
    response = DeferredActionBatchResponse(
        batch_id=unseen.id,
        approvals={action.id: True for action in unseen.approvals},
        answers={action.id: "elsewhere" for action in unseen.questions},
    )
    await manager.resolve_batch(response)
    await publish(
        channel,
        batch.target_address,
        ActionBatchAnsweredEvent.of(response),
        "streaming",
    )
    edits.assert_not_awaited()


@pytest.mark.parametrize("surface", ["slack", "discord", "lark"], indirect=True)
@pytest.mark.parametrize("kind", ["approval", "question"])
async def test_settlement_updates_distinct_cards_concurrently_and_waits_for_them(
    surface: tuple[FakeChannelTentacle, AsyncMock],
    batch: DeferredActionBatch,
    kind: Literal["approval", "question"],
) -> None:
    channel, edits = surface
    manager = channel.octomate.deferred_actions
    actions = batch.approvals if kind == "approval" else batch.questions
    for index, action in enumerate(actions):
        await manager.mark_action_presented(action.id, str(800 + index))
    response = DeferredActionBatchResponse(
        batch_id=batch.id,
        approvals={action.id: True for action in batch.approvals},
        answers={action.id: "done" for action in batch.questions},
    )
    await manager.resolve_batch(response)
    started = asyncio.Event()
    release = asyncio.Event()
    entered = 0
    completed = 0

    async def edit(
        *args: str | None,
        **kwargs: str | list[JsonObject] | discord.ui.View | discord.ui.LayoutView,
    ) -> None:
        nonlocal entered, completed
        entered += 1
        if entered == 2:
            started.set()
        await release.wait()
        completed += 1

    edits.side_effect = edit
    feeler = (
        channel.feelers.approvals
        if kind == "approval"
        else channel.feelers.ask_questions
    )
    async with asyncio.TaskGroup() as tasks:
        settlement = tasks.create_task(
            feeler.settle(
                batch.target_address,
                ActionBatchAnsweredEvent.of(response),
                action_manager=manager,
            )
        )
        async with asyncio.timeout(2):
            await started.wait()
        assert not settlement.done()
        release.set()
    assert completed == 2
