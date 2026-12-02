from __future__ import annotations

from typing import Literal
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from arcanus import RelationCollection
from pydantic import UUID7, ValidationError
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import DeferredToolRequests
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.database import async_session
from octomate.managers.conversation import ConversationManager
from octomate.managers.deferred import DeferredActionManager
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.deferred import (
    DeferredActionBatch,
    DeferredActionCollection,
    DeferredApproval,
    DeferredQuestion,
)
from octomate.schemas.triage import SummonDecision
from octomate.schemas.user import UserProfile
from octomate.signals import DeferredActionBatchResponse
from octomate.types.deferred import DeferredResponseMode
from tests.support.managers import THREAD_OWNER_ID, a_thread


def _key() -> ChannelAddress:
    return ChannelAddress(
        channel_tentacle_id="slack",
        chat_type="dm",
        chat_id="alice",
        user_id="alice",
    )


def _requests() -> DeferredToolRequests:
    return DeferredToolRequests(
        calls=[
            ToolCallPart(
                tool_name="ask_questions",
                args={"questions": [{"question": "Deploy window?"}]},
                tool_call_id="call_question",
            )
        ],
        approvals=[
            ToolCallPart(
                tool_name="shell",
                args={"cmd": "git status"},
                tool_call_id="call_approval",
            )
        ],
    )


async def _create_batch(
    response_mode: DeferredResponseMode = "resume",
    *,
    batch_id: UUID | None = None,
    requests: DeferredToolRequests | None = None,
) -> DeferredActionBatch:
    address = _key()
    conversation = await ConversationManager().ensure(
        await a_thread(), agent_tentacle_id="inkling"
    )
    return await DeferredActionManager().create_batch(
        batch_id=batch_id,
        response_mode=response_mode,
        conversation=conversation,
        agent_tentacle_id="inkling",
        run_name="react",
        source_address=address,
        target_address=address,
        target_mode="main",
        decision=SummonDecision(
            action="summon",
            agent_id="inkling",
            model="test",
            reason="needs input",
            hint="needs input",
            brief="needs input",
        )
        if response_mode == "resume"
        else None,
        requests=requests if requests is not None else _requests(),
    )


@pytest.mark.parametrize("batch_id", [None, uuid7()], ids=["generated", "supplied"])
async def test_create_batch_uses_uuid7(
    in_memory_engine: AsyncEngine,
    batch_id: UUID7 | None,
) -> None:
    created = await _create_batch(batch_id=batch_id)

    assert created.id.version == 7
    if batch_id is not None:
        assert created.id == batch_id
    reloaded = await DeferredActionManager().get_batch(created.id)
    assert reloaded.id == created.id


@pytest.mark.parametrize(
    ("reader", "channel_tentacle_id", "user_id"),
    [
        ("internal", None, None),
        ("owner", "slack", "owner"),
        ("other", "slack", "other"),
        ("channel-only", "slack", None),
        ("responder-only", None, "owner"),
        ("missing", "slack", "owner"),
    ],
)
async def test_get_batch_loads_actions_only_after_owner_check(
    in_memory_engine: AsyncEngine,
    reader: Literal[
        "internal", "owner", "other", "channel-only", "responder-only", "missing"
    ],
    channel_tentacle_id: str | None,
    user_id: str | None,
) -> None:
    created = await _create_batch(
        requests=DeferredToolRequests(
            calls=[
                ToolCallPart(
                    tool_name="ask_questions",
                    args={
                        "questions": [{"question": "Region?"}, {"question": "When?"}]
                    },
                    tool_call_id="questions",
                )
            ],
            approvals=[
                ToolCallPart("shell", {"cmd": "pwd"}, "pwd"),
                ToolCallPart("shell", {"cmd": "git status"}, "status"),
            ],
        )
    )
    async with async_session() as session:
        session.add(
            UserProfile(
                channel_tentacle_id="slack",
                channel_user_id="owner",
                user_id=THREAD_OWNER_ID,
            )
        )
        await session.commit()
    queries = Mock()
    event.listen(in_memory_engine.sync_engine, "before_cursor_execute", queries)
    try:
        manager = DeferredActionManager()
        lookup = manager.get_batch(
            uuid7() if reader == "missing" else created.id,
            channel_tentacle_id=channel_tentacle_id,
            user_id=user_id,
        )
        match reader:
            case "missing":
                with pytest.raises(ValueError, match="unknown deferred action batch"):
                    await lookup
            case "other" | "channel-only" | "responder-only":
                with pytest.raises(PermissionError, match="Only the thread owner"):
                    await lookup
            case _:
                batch = await lookup
                assert isinstance(batch, DeferredActionBatch)
                assert {action.id for action in await batch.questions} == {
                    action.id for action in created.questions
                }
                assert {action.id for action in await batch.approvals} == {
                    action.id for action in created.approvals
                }
    finally:
        event.remove(in_memory_engine.sync_engine, "before_cursor_execute", queries)
    assert queries.call_count == (3 if reader in {"internal", "owner"} else 1)


@pytest.mark.parametrize(
    "batch_id",
    [UUID(int=0), UUID(int=0, version=1), uuid4()],
    ids=["nil", "uuid1", "uuid4"],
)
async def test_create_batch_rejects_non_uuid7_before_persistence(
    in_memory_engine: AsyncEngine,
    batch_id: UUID,
) -> None:
    with pytest.raises(ValidationError) as error:
        await _create_batch(batch_id=batch_id)

    assert error.value.errors()[0]["type"] == "uuid_version"
    async with async_session() as session:
        assert not await session.list(DeferredActionBatch)


def test_deferred_reply_rejects_non_uuid7_batch_id() -> None:
    with pytest.raises(ValidationError) as error:
        DeferredActionBatchResponse.model_validate({"batch_id": str(uuid4())})

    assert error.value.errors()[0]["type"] == "uuid_version"


def test_deferred_action_rejects_non_uuid7_id() -> None:
    with pytest.raises(ValidationError) as error:
        DeferredQuestion(
            id=uuid4(),
            tool_name="ask_questions",
            tool_call_id="call_question",
            args={"question": "Deploy window?"},
        )

    assert error.value.errors()[0]["loc"] == ("id",)
    assert error.value.errors()[0]["type"] == "uuid_version"


def test_deferred_batch_rejects_non_uuid7_conversation_id() -> None:
    address = _key()
    with pytest.raises(ValidationError) as error:
        DeferredActionBatch(
            response_mode="live",
            conversation_id=uuid4(),
            agent_tentacle_id="deepseek",
            source_address=address,
            target_address=address,
            requests=DeferredToolRequests(),
        )

    assert error.value.errors()[0]["loc"] == ("conversation_id",)
    assert error.value.errors()[0]["type"] == "uuid_version"


def test_deferred_action_batch_accepts_validated_actions() -> None:
    requests = _requests()
    actions = DeferredActionCollection.validate_python(requests)
    questions = [action for action in actions if isinstance(action, DeferredQuestion)]
    approvals = [action for action in actions if isinstance(action, DeferredApproval)]
    address = _key()

    batch = DeferredActionBatch(
        response_mode="resume",
        conversation_id=uuid7(),
        agent_tentacle_id="inkling",
        run_name="react",
        source_address=address,
        target_address=address,
        target_mode="main",
        decision=SummonDecision(
            action="summon",
            agent_id="inkling",
            model="test",
            reason="needs input",
            hint="needs input",
            brief="needs input",
        ),
        requests=requests,
        questions=RelationCollection(questions),
        approvals=RelationCollection(approvals),
    )

    assert [action.kind for action in batch.questions] == ["question"]
    assert [action.kind for action in batch.approvals] == ["approval"]


@pytest.mark.parametrize("response_mode", ["live", "resume"])
async def test_deferred_action_batch_relationships_filter_by_kind(
    in_memory_engine: AsyncEngine,
    response_mode: DeferredResponseMode,
) -> None:
    created = await _create_batch(response_mode)

    assert [action.batch_id for action in created.questions] == [created.id]
    assert [action.batch_id for action in created.approvals] == [created.id]

    reloaded = await DeferredActionManager().get_batch(created.id)
    assert reloaded.response_mode == response_mode

    assert [action.kind for action in reloaded.questions] == ["question"]
    assert [action.kind for action in reloaded.approvals] == ["approval"]
    assert [action.batch_id for action in reloaded.questions] == [created.id]
    assert [action.batch_id for action in reloaded.approvals] == [created.id]


def test_deferred_questions_sort_by_position() -> None:
    first = DeferredQuestion(
        tool_name="ask_questions",
        tool_call_id="call_question",
        position=1,
        args={"question": "First?"},
    )
    second = DeferredQuestion(
        tool_name="ask_questions",
        tool_call_id="call_question",
        position=2,
        args={"question": "Second?"},
    )

    assert sorted([second, first]) == [first, second]
    assert first < second
    assert second > first


def test_deferred_question_choices_are_limited_to_five() -> None:
    with pytest.raises(ValidationError):
        DeferredQuestion(
            tool_name="ask_questions",
            tool_call_id="call_question",
            args={
                "question": "Ocean zone?",
                "choices": [
                    "Coral Reef",
                    "Kelp Forest",
                    "Open Ocean",
                    "Twilight Zone",
                    "Abyssal Plain",
                    "Deep Sea Trench",
                ],
            },
        )


async def test_resolve_batch_applies_answers_and_approvals(
    in_memory_engine: AsyncEngine,
) -> None:
    created = await _create_batch()
    question = next(iter(created.questions))
    approval = next(iter(created.approvals))

    resolved = await DeferredActionManager().resolve_batch(
        DeferredActionBatchResponse(
            batch_id=created.id,
            answers={question.id: "tonight"},
            approvals={approval.id: True},
            responder_id="alice",
        )
    )

    assert [action.status for action in resolved.questions] == ["answered"]
    assert [action.status for action in resolved.approvals] == ["approved"]
    assert [action.responder_id for action in resolved.questions] == ["alice"]
    assert resolved.status == "resolved"

    results = resolved.build_results()
    assert results.calls["call_question"] == ["tonight"]
    assert results.approvals["call_approval"] is True


async def test_question_answers_can_change_until_the_batch_closes(
    in_memory_engine: AsyncEngine,
) -> None:
    manager = DeferredActionManager()
    created = await _create_batch()
    [question] = created.questions
    [approval] = created.approvals

    for answer in ("tonight", "tomorrow"):
        saved = await manager.resolve_batch(
            DeferredActionBatchResponse(
                batch_id=created.id, answers={question.id: answer}
            )
        )
        assert not saved.closed
        assert saved.questions[0].status == "answered"
        assert saved.questions[0].result == answer

    resolved = await manager.resolve_batch(
        DeferredActionBatchResponse(batch_id=created.id, approvals={approval.id: True})
    )
    assert resolved.closed
    unchanged = await manager.resolve_batch(
        DeferredActionBatchResponse(
            batch_id=created.id, answers={question.id: "next week"}
        )
    )
    assert unchanged.questions[0].result == "tomorrow"


async def test_draft_answers_wait_for_the_owner_to_finalize_them(
    in_memory_engine: AsyncEngine,
) -> None:
    manager = DeferredActionManager()
    created = await _create_batch("live")
    [question] = created.questions
    [approval] = created.approvals

    draft = await manager.resolve_batch(
        DeferredActionBatchResponse(
            batch_id=created.id,
            answers={question.id: "tonight"},
            approvals={approval.id: True},
        ),
        finalize=False,
    )
    assert not draft.closed
    assert draft.questions[0].status == "pending"
    assert draft.questions[0].result == "tonight"
    assert draft.questions[0].resolved_at is None
    assert draft.approvals[0].status == "approved"

    resolved = await manager.submit_questions(created.id)
    assert resolved.closed
    assert resolved.questions[0].status == "answered"
    assert resolved.questions[0].result == "tonight"
    assert resolved.questions[0].resolved_at is not None


async def test_a_restart_expires_live_requests_and_keeps_suspended_ones(
    in_memory_engine: AsyncEngine,
) -> None:
    manager = DeferredActionManager()
    waiting = await _create_batch("live")
    answered = await _create_batch("live")
    await manager.mark_batch(answered.id, "resolved")
    suspended = await _create_batch("resume")

    await manager.expire_live()

    assert (await manager.get_batch(waiting.id)).status == "expired"
    assert (await manager.get_batch(answered.id)).status == "resolved"
    # A suspended run's batch resumes through the graph, which outlives a restart.
    assert (await manager.get_batch(suspended.id)).status == "pending"


async def test_a_multi_select_answer_is_kept_as_its_picks(
    in_memory_engine: AsyncEngine,
) -> None:
    created = await _create_batch()
    question = next(iter(created.questions))

    resolved = await DeferredActionManager().resolve_batch(
        DeferredActionBatchResponse(
            batch_id=created.id, answers={question.id: ["tonight", "tomorrow"]}
        )
    )

    # Stored and handed back as a list, never as text to split again.
    assert [action.result for action in resolved.questions] == [["tonight", "tomorrow"]]
    assert resolved.build_results().calls["call_question"] == [["tonight", "tomorrow"]]


async def test_mark_batch_sets_status_and_completed_at(
    in_memory_engine: AsyncEngine,
) -> None:
    created = await _create_batch()
    assert created.completed_at is None

    await DeferredActionManager().mark_batch(created.id, "completed", completed=True)

    reloaded = await DeferredActionManager().get_batch(created.id)
    assert reloaded.status == "completed"
    assert reloaded.completed_at is not None


async def test_mark_action_presented_noops_for_unknown_action(
    in_memory_engine: AsyncEngine,
) -> None:
    await DeferredActionManager().mark_action_presented(uuid7(), "msg-1")


async def test_an_approvals_card_description_comes_from_its_metadata(
    in_memory_engine: AsyncEngine,
) -> None:
    conversation = await ConversationManager().ensure(
        await a_thread(), agent_tentacle_id="inkling"
    )

    batch = await DeferredActionManager().create_batch(
        response_mode="resume",
        conversation=conversation,
        agent_tentacle_id="inkling",
        run_name="react",
        source_address=_key(),
        target_address=_key(),
        target_mode="main",
        decision=None,
        requests=DeferredToolRequests(
            approvals=[
                ToolCallPart(tool_name="teleport", args={}, tool_call_id="moved"),
                ToolCallPart(tool_name="shell", args={}, tool_call_id="ran"),
            ],
            metadata={"moved": {"description": "Everyone there can read it."}},
        ),
    )

    descriptions = {
        approval.tool_call_id: approval.args.description for approval in batch.approvals
    }
    assert descriptions == {"moved": "Everyone there can read it.", "ran": ""}
