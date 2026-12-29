from __future__ import annotations

import asyncio
import json
from typing import Literal
from unittest.mock import AsyncMock

import pytest
from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTrigger
from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate.database import async_session
from octomate.schemas.deferred import DeferredActionBatch
from octomate.schemas.thread import Thread
from octomate.schemas.user import User, UserProfile
from tentacles.discord.feelers.actions import DiscordComponentRouter
from tentacles.lark.base import LarkTentacle
from tentacles.slack.base import SlackTentacle
from tentacles.slack.feelers.actions import SlackBlockAction
from tests.channels.discord.test_feelers import create_batch
from tests.channels.slack.test_feelers import (
    _slack_approval_body,
    _slack_question_body,
)
from tests.support.channels import FakeOctomate
from tests.support.managers import THREAD_OWNER_ID

type Responder = Literal["owner", "alias", "other", "visitor", "unknown", "collision"]
ResponderAdapter = TypeAdapter[Responder](Responder)


@pytest.fixture(
    params=[("live", False), ("live", True), ("resume", False), ("resume", True)],
    ids=["live-private", "live-public", "resume-private", "resume-public"],
)
async def owned_request(
    request: pytest.FixtureRequest, in_memory_engine: AsyncEngine
) -> tuple[FakeOctomate, DeferredActionBatch]:
    app = FakeOctomate()
    response_mode, shared = request.param
    batch = await create_batch(
        questions=[{"question": "Deploy?"}],
        approval=True,
        response_mode=response_mode,
        shared=shared,
    )
    other = User(username="other")
    async with async_session() as session:
        session.add(other)
        await session.flush()
        for channel in ("slack", "lark", "discord"):
            for responder, owner in (
                ("owner", THREAD_OWNER_ID),
                ("alias", THREAD_OWNER_ID),
                ("other", other.id),
                ("visitor", None),
            ):
                session.add(
                    UserProfile(
                        channel_tentacle_id=channel,
                        channel_user_id=responder,
                        user_id=owner,
                    )
                )
        session.add(
            UserProfile(
                channel_tentacle_id="another-channel",
                channel_user_id="collision",
                user_id=THREAD_OWNER_ID,
            )
        )
        await session.commit()
    return app, batch


@pytest.fixture(params=["owner", "alias", "other", "visitor", "unknown", "collision"])
def responder(request: pytest.FixtureRequest) -> Responder:
    return ResponderAdapter.validate_python(request.param)


@pytest.mark.parametrize("approval", [True, False], ids=["approval", "question"])
async def test_slack_admits_only_owner_callbacks(
    owned_request: tuple[FakeOctomate, DeferredActionBatch],
    responder: Responder,
    approval: bool,
) -> None:
    app, batch = owned_request
    channel = object.__new__(SlackTentacle)
    channel.id = "slack"
    channel.managers = app.managers
    ack = AsyncMock()
    if approval:
        body = _slack_approval_body(
            action_id=SlackBlockAction.APPROVAL_APPROVE,
            value=json.dumps(
                {
                    "batch_id": str(batch.id),
                    "approvals": [batch.approvals[0].model_dump(mode="json")],
                    "page": 0,
                    "decisions": {},
                }
            ),
        )
        body["user"]["id"] = responder
        submit = channel.on_approval_action(ack, body)
    else:
        question_body = _slack_question_body(
            action_id=SlackBlockAction.ASK_QUESTION_SUBMIT,
            value=json.dumps(
                {
                    "batch_id": str(batch.id),
                    "questions": [batch.questions[0].model_dump(mode="json")],
                }
            ),
            state={"values": {}},
        )
        question_body["user"]["id"] = responder
        submit = channel.on_question_submit(ack, question_body)
    if responder in {"owner", "alias"}:
        await submit
        assert len(app.kicks) == 1
    else:
        with pytest.raises(PermissionError, match="Only the thread owner"):
            await submit
        assert not app.kicks
    ack.assert_awaited_once()
    assert (await app.deferred_actions.get_batch(batch.id)).status == "pending"


@pytest.mark.parametrize("approval", [True, False], ids=["approval", "question"])
async def test_lark_admits_only_owner_callbacks(
    owned_request: tuple[FakeOctomate, DeferredActionBatch],
    responder: Responder,
    approval: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, batch = owned_request
    channel = object.__new__(LarkTentacle)
    channel.id = "lark"
    channel.managers = app.managers
    finished = asyncio.Event()
    errors: list[BaseException | None] = []

    def finish(channel_id: str, task: asyncio.Task[None]) -> None:
        errors.append(task.exception())
        finished.set()

    monkeypatch.setattr("tentacles.lark.base.log_card_action_result", finish)
    value = (
        {"action": "approval_approve", "action_id": str(batch.approvals[0].id)}
        if approval
        else {
            "action": "ask_question_submit",
            "questions": [batch.questions[0].model_dump(mode="json")],
        }
    )
    channel.on_card_action(
        P2CardActionTrigger(
            {
                "event": {
                    "operator": {"open_id": responder},
                    "action": {
                        "value": {**value, "batch_id": str(batch.id)},
                        "form_value": {"answer_0": "yes"},
                    },
                }
            }
        )
    )
    await asyncio.wait_for(finished.wait(), timeout=5)
    if responder in {"owner", "alias"}:
        assert errors == [None]
        assert len(app.kicks) == 1
    else:
        assert len(errors) == 1
        assert isinstance(errors[0], PermissionError)
        assert not app.kicks
    assert (await app.deferred_actions.get_batch(batch.id)).status == "pending"


@pytest.mark.parametrize("operation", ["approve", "draft", "submit", "open"])
async def test_discord_admits_only_owner_interactions(
    owned_request: tuple[FakeOctomate, DeferredActionBatch],
    responder: Responder,
    operation: str,
) -> None:
    app, batch = owned_request
    router = DiscordComponentRouter(
        deferred_actions=app.deferred_actions,
        nerves=app.nerves,
        channel_tentacle_id="discord",
    )
    question = batch.questions[0]
    router.question_answers[batch.id] = {question.id: "owner draft"}
    settle = AsyncMock()
    match operation:
        case "approve":
            submit = router.resolve_approval(
                batch_id=batch.id,
                action_id=batch.approvals[0].id,
                responder_id=responder,
                approved=True,
                settle_message=settle,
            )
        case "draft":
            submit = router.save_question_answer(
                batch_id=batch.id,
                action_id=question.id,
                responder_id=responder,
                answer="replacement",
            )
        case "submit":
            submit = router.submit_questions(batch_id=batch.id, responder_id=responder)
        case _:
            submit = router.load_questions(batch.id, responder_id=responder)
    if responder in {"owner", "alias"}:
        await submit
        if operation == "draft":
            assert router.question_answers[batch.id] == {question.id: "replacement"}
        return
    with pytest.raises(PermissionError, match="Only the thread owner"):
        await submit
    assert not app.kicks
    settle.assert_not_awaited()
    assert router.question_answers == {batch.id: {question.id: "owner draft"}}
    saved = await app.deferred_actions.get_batch(batch.id)
    assert saved.status == "pending"
    assert saved.questions[0].result is None
    assert saved.approvals[0].result is None


async def test_unowned_task_cannot_admit_a_response(
    owned_request: tuple[FakeOctomate, DeferredActionBatch],
) -> None:
    app, batch = owned_request
    conversation = await app.conversations.get(batch.conversation_id)
    async with async_session() as session:
        thread = await session.one(Thread, id=conversation.thread_id)
        thread.owner_id = None
        await session.commit()
    with pytest.raises(PermissionError, match="Only the thread owner"):
        await app.deferred_actions.get_batch(
            batch.id, channel_tentacle_id="discord", user_id="owner"
        )
