"""Unit tests for ConversationManager against an in-memory SQLite."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Literal
from unittest.mock import Mock

import pytest
import sqlalchemy.exc
from pydantic import UUID7, ValidationError
from pydantic_ai.messages import (
    ModelRequest as RawModelRequest,
)
from pydantic_ai.messages import (
    ModelRequestAttempt,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
    WorkspaceRef,
)
from pydantic_ai.messages import (
    ModelResponse as RawModelResponse,
)
from pydantic_ai.usage import RequestUsage
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.database import async_session
from octomate.managers import ConversationManager, UserManager
from octomate.managers.files import FileManager
from octomate.models.messages import ModelMessage as MessageModel
from octomate.nerve import Nerve
from octomate.schemas.conversation import Conversation, ConversationKey
from octomate.schemas.files import Jsonl
from octomate.schemas.messages import ModelResponse
from octomate.schemas.runs import AgentRun, ExternalAgentRun
from octomate.schemas.segments import TextSegment
from octomate.schemas.thread import ThreadKey
from octomate.schemas.user import UserProfile
from tests.support.managers import a_conversation_manager, a_thread, a_thread_manager


@pytest.fixture(autouse=True)
async def _db(in_memory_engine: AsyncEngine) -> None:
    return


async def _thread() -> UUID7:
    return await a_thread()


async def test_listing_returns_only_the_stored_subagent_name(
    in_memory_engine: AsyncEngine,
) -> None:
    manager = a_conversation_manager()
    thread = await a_thread()
    parent = await manager.ensure(thread, agent_tentacle_id="claude")
    child = await manager.ensure(
        thread,
        agent_tentacle_id="claude",
        subagent_id="child",
        parent_conversation_id=parent.id,
    )
    await manager.record_agent_run(
        parent,
        "parent-run",
        [
            RawModelResponse(
                parts=[
                    ToolCallPart(
                        "Agent", {"description": "Old title"}, tool_call_id="spawn"
                    )
                ]
            )
        ],
    )
    await manager.record_agent_run(
        child,
        "child-run",
        [RawModelResponse(parts=[TextPart("Done")])],
        parent_run_id="parent-run",
        parent_tool_call_id="spawn",
    )
    queries = Mock()
    event.listen(in_memory_engine.sync_engine, "before_cursor_execute", queries)
    try:
        listed = await manager.for_thread(thread)
    finally:
        event.remove(in_memory_engine.sync_engine, "before_cursor_execute", queries)
    assert next(row for row in listed if row.id == child.id).name is None
    assert all("model_messages" not in call.args[2] for call in queries.call_args_list)


@pytest.mark.parametrize("agent_tentacle_id", ["codex", "claude", "deepseek"])
async def test_native_ownership_preserves_uploaded_thread_and_history(
    agent_tentacle_id: str,
) -> None:
    threads = a_thread_manager(files=FileManager(), users=UserManager(), nerve=Nerve())
    thread = await threads.ensure(
        ThreadKey(
            channel_tentacle_id=agent_tentacle_id, chat_type="thread", chat_id="session"
        ),
        native=True,
    )
    manager = a_conversation_manager()
    owner = "coding"
    parent = await manager.ensure(thread.id, agent_tentacle_id=owner)
    child = await manager.ensure(
        thread.id,
        agent_tentacle_id=owner,
        subagent_id="child",
        parent_conversation_id=parent.id,
    )
    run_id = str(uuid7())
    await manager.record_external_run(
        parent,
        run_id=run_id,
        native_session_id="session",
        messages=[RawModelResponse(parts=[TextPart("Saved native answer")])],
        end_offset=120,
    )
    adopted = await manager.ensure(thread.id, agent_tentacle_id="coding", native=True)
    adopted_child = await manager.ensure(
        thread.id,
        agent_tentacle_id="coding",
        native=True,
        subagent_id="child",
        parent_conversation_id=parent.id,
    )
    reloaded = await a_conversation_manager().ensure(
        thread.id, agent_tentacle_id="coding", native=True
    )
    assert adopted.id == reloaded.id == parent.id
    assert adopted_child.id == child.id
    assert adopted_child.parent_conversation_id == parent.id
    assert adopted_child.agent_tentacle_id == reloaded.agent_tentacle_id == "coding"
    assert [run.id for run in reloaded.runs] == [run_id]
    assert reloaded.runs[0].kind == "external"
    assert reloaded.runs[0].native_session_id == "session"
    stored_thread = await threads.get(thread.id, with_messages=False)
    assert stored_thread is not None
    assert stored_thread.id == thread.id
    assert stored_thread.kind == "native_thread"
    assert stored_thread.active_agent_tentacle_id == "coding"
    async with async_session() as session:
        assert await session.count(Conversation) == 2
        assert await session.count(AgentRun) == 1
        assert await session.count(ModelResponse) == 1


@pytest.mark.parametrize(
    ("owner", "claimant"), [("coding", "reviewer"), ("codex", "coding")]
)
async def test_native_ownership_refuses_driven_threads_and_another_owner(
    owner: str, claimant: str
) -> None:
    manager = a_conversation_manager()
    with pytest.raises(ValueError, match="tailed thread"):
        await manager.ensure(await a_thread(), agent_tentacle_id="coding", native=True)
    threads = a_thread_manager(files=FileManager(), users=UserManager(), nerve=Nerve())
    thread = await threads.ensure(
        ThreadKey(channel_tentacle_id="codex", chat_type="thread", chat_id="session"),
        native=True,
    )
    original = await manager.ensure(thread.id, agent_tentacle_id=owner)
    with pytest.raises(ValueError, match="another agent"):
        await manager.ensure(thread.id, agent_tentacle_id=claimant, native=True)
    assert (await manager.get(original.id)).agent_tentacle_id == owner


async def test_native_claims_serialize_across_configured_agents() -> None:
    manager = a_conversation_manager()
    threads = a_thread_manager(files=FileManager(), users=UserManager(), nerve=Nerve())
    thread = await threads.ensure(
        ThreadKey(channel_tentacle_id="codex", chat_type="thread", chat_id="session"),
        native=True,
    )
    outcomes = await asyncio.gather(
        manager.ensure(thread.id, agent_tentacle_id="coding", native=True),
        manager.ensure(thread.id, agent_tentacle_id="reviewer", native=True),
        return_exceptions=True,
    )
    assert sum(isinstance(result, Conversation) for result in outcomes) == 1
    assert sum(isinstance(result, ValueError) for result in outcomes) == 1
    async with async_session() as session:
        assert await session.count(Conversation) == 1


@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize(("context_window", "context_used"), [(0, None), (None, -1)])
async def test_run_recording_rejects_invalid_context_without_persisting(
    external: bool, context_window: int | None, context_used: int | None
) -> None:
    manager = a_conversation_manager()
    conversation = await manager.ensure(await a_thread(), agent_tentacle_id="agent")
    run_id = str(uuid7())
    messages = [RawModelResponse(parts=[TextPart("done")])]
    record = (
        manager.record_external_run(
            conversation,
            run_id,
            messages,
            native_session_id="native",
            context_window=context_window,
            context_used=context_used,
        )
        if external
        else manager.record_agent_run(
            conversation,
            run_id,
            messages,
            context_window=context_window,
            context_used=context_used,
        )
    )
    with pytest.raises(ValidationError, match="greater_than"):
        await record
    async with async_session() as session:
        assert await session.get(AgentRun, run_id) is None


@pytest.mark.parametrize("external", [False, True])
async def test_context_snapshot_survives_reload_and_unknown_replaces_capacity(
    external: bool,
) -> None:
    manager = a_conversation_manager()
    conversation = await manager.ensure(await a_thread(), agent_tentacle_id="agent")
    assert await manager.latest_context_window(conversation.id) is None
    response = RawModelResponse(parts=[TextPart("done")])
    if external:
        await manager.record_external_run(
            conversation,
            run_id=str(uuid7()),
            messages=[response],
            native_session_id="native",
            end_offset=42,
            context_window=262144,
            context_used=12345,
        )
    else:
        await manager.record_agent_run(
            conversation,
            run_id=str(uuid7()),
            messages=[response],
            context_window=262144,
            context_used=12345,
        )

    reloaded = await a_conversation_manager().get(conversation.id)
    assert reloaded.runs[-1].context_window == 262144
    assert reloaded.runs[-1].context_used == 12345
    assert await manager.latest_context_window(conversation.id) == 262144
    await manager.record_agent_run(
        conversation, run_id=str(uuid7()), messages=[response]
    )
    assert await manager.latest_context_window(conversation.id) is None


@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize(
    "workspace_ref", [None, WorkspaceRef(provider="local", id="/work/project")]
)
async def test_response_workspace_reference_survives_persistence(
    external: bool, workspace_ref: WorkspaceRef | None
) -> None:
    manager = a_conversation_manager()
    conversation = await manager.ensure(await a_thread(), agent_tentacle_id="inkling")
    response = RawModelResponse(parts=[TextPart("done")], workspace_ref=workspace_ref)
    if external:
        await manager.record_external_run(
            conversation,
            run_id=str(uuid7()),
            messages=[response],
            native_session_id="session",
            end_offset=42,
        )
    else:
        await manager.record_agent_run(
            conversation, run_id=str(uuid7()), messages=[response]
        )

    stored = await manager.get(conversation.id)
    [message] = stored.runs[0].messages
    assert isinstance(message, ModelResponse)
    assert message.workspace_ref == workspace_ref


@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("with_attempt", [False, True])
async def test_response_continuation_and_failed_attempts_survive_persistence(
    external: bool, with_attempt: bool
) -> None:
    manager = a_conversation_manager()
    conversation = await manager.ensure(await a_thread(), agent_tentacle_id="inkling")
    attempts = (
        [
            ModelRequestAttempt(
                model_name="first-model",
                provider_name="first-provider",
                outcome="error",
                error="TimeoutError: request timed out",
                timestamp=datetime.now(UTC),
                duration=timedelta(seconds=2),
                usage=RequestUsage(input_tokens=10, output_tokens=2),
            )
        ]
        if with_attempt
        else None
    )
    digest = "stored-history-digest" if with_attempt else None
    response = RawModelResponse(
        parts=[TextPart("done")], history_digest=digest, failed_attempts=attempts
    )
    if external:
        await manager.record_external_run(
            conversation,
            run_id=str(uuid7()),
            messages=[response],
            native_session_id="session",
            end_offset=42,
        )
    else:
        await manager.record_agent_run(
            conversation, run_id=str(uuid7()), messages=[response]
        )

    stored = await manager.get(conversation.id)
    [message] = stored.runs[0].messages
    assert isinstance(message, ModelResponse)
    assert message.history_digest == digest
    assert message.failed_attempts == attempts


@pytest.mark.parametrize(
    ("model_name", "permission_mode"),
    [("selected-model", "auto_review"), (None, None)],
)
async def test_record_agent_run_persists_only_explicit_settings(
    model_name: str | None, permission_mode: str | None
) -> None:
    manager = a_conversation_manager()
    conversation = await manager.ensure(await _thread(), agent_tentacle_id="codex")
    conversation = await manager.set_permission_mode(conversation, "full_access")
    run = await manager.record_agent_run(
        conversation,
        run_id=str(uuid7()),
        messages=[
            RawModelResponse(parts=[TextPart("done")], model_name="message-model")
        ],
        model_name=model_name,
        permission_mode=permission_mode,
    )
    assert run is not None
    stored = await manager.get(conversation.id)
    assert stored.runs[-1].model_name == model_name
    assert stored.runs[-1].permission_mode == permission_mode
    assert stored.permission_mode == "full_access"


async def test_latest_model_selects_one_reported_run_in_its_conversation() -> None:
    manager = a_conversation_manager()
    thread_id = await _thread()
    conversation = await manager.ensure(thread_id, agent_tentacle_id="codex")
    assert await manager.latest_model(conversation.id) is None

    for model in ("earlier", "latest", None):
        await manager.record_agent_run(
            conversation,
            run_id=str(uuid7()),
            messages=[RawModelResponse(parts=[TextPart("done")])],
            model_name=model,
        )

    other = await manager.ensure(thread_id, agent_tentacle_id="claude")
    await manager.record_agent_run(
        other,
        run_id=str(uuid7()),
        messages=[RawModelResponse(parts=[TextPart("done")])],
        model_name="other",
    )
    assert await manager.latest_model(conversation.id) == "latest"


async def test_latest_run_uses_each_conversations_ordered_history(
    in_memory_engine: AsyncEngine,
) -> None:
    manager = a_conversation_manager()
    thread_id = await _thread()
    driven = await manager.ensure(thread_id, agent_tentacle_id="codex")
    external = await manager.ensure(thread_id, agent_tentacle_id="claude")
    empty = await manager.ensure(thread_id, agent_tentacle_id="inkling")
    same_time = datetime(2026, 1, 2, tzinfo=UTC)
    first_id, latest_id, backfill_id = (str(uuid7()) for _ in range(3))
    for run_id, timestamp in (
        (first_id, same_time),
        (latest_id, same_time),
        (backfill_id, datetime(2026, 1, 1, tzinfo=UTC)),
    ):
        await manager.record_agent_run(
            driven,
            run_id=run_id,
            messages=[RawModelResponse(parts=[TextPart(run_id)], timestamp=timestamp)],
        )
    external_run_id = str(uuid7())
    await manager.record_external_run(
        external,
        run_id=external_run_id,
        messages=[RawModelResponse(parts=[TextPart("native")])],
        native_session_id="session",
        end_offset=42,
    )

    queries = Mock()
    event.listen(in_memory_engine.sync_engine, "before_cursor_execute", queries)
    try:
        async with async_session() as session:
            rows = await session.list(
                Conversation,
                limit=None,
                options=[],
                expressions=[Conversation["thread_id"] == thread_id],
            )
        latest = {row.id: row.latest_run for row in rows}
        run = latest[driven.id]
        assert run is not None
        assert run.id == latest_id
        assert run.messages[0].parts == [TextPart(latest_id)]
        native = latest[external.id]
        assert isinstance(native, ExternalAgentRun)
        assert native.end_offset == 42
        assert native.messages[0].parts == [TextPart("native")]
        assert latest[empty.id] is None
    finally:
        event.remove(in_memory_engine.sync_engine, "before_cursor_execute", queries)

    assert queries.call_count == 3
    assert set(queries.call_args_list[-1].args[3]) == {
        first_id,
        latest_id,
        backfill_id,
        external_run_id,
    }


async def test_latest_run_follows_the_loaded_runs() -> None:
    manager = a_conversation_manager()
    conversation = await manager.ensure(await _thread(), agent_tentacle_id="codex")
    assert conversation.latest_run is None
    first_id, latest_id = (str(uuid7()) for _ in range(2))
    for run_id in (first_id, latest_id):
        await manager.record_agent_run(
            conversation,
            run_id=run_id,
            messages=[RawModelResponse(parts=[TextPart(run_id)])],
        )

    loaded = await manager.get(conversation.id)
    assert [run.id for run in loaded.runs] == [first_id, latest_id]
    assert loaded.latest_run is loaded.runs[-1]


async def test_ensure_is_idempotent() -> None:
    service = a_conversation_manager()
    a = await service.ensure(await _thread(), agent_tentacle_id="inkling")
    b = await service.ensure(await _thread(), agent_tentacle_id="inkling")
    assert a.id == b.id


async def test_concurrent_ensures_of_one_identity_insert_once() -> None:
    manager = a_conversation_manager()
    thread_id = await _thread()

    conversations = await asyncio.gather(
        *(manager.ensure(thread_id, agent_tentacle_id="inkling") for _ in range(4))
    )

    assert len({conversation.id for conversation in conversations}) == 1
    async with async_session() as session:
        assert await session.count(Conversation) == 1


@pytest.mark.parametrize(
    ("chat_id", "agent_tentacle_id", "subagent_id"),
    [("other", "inkling", ""), ("chat", "other", ""), ("chat", "inkling", "child")],
)
async def test_ensure_locks_only_the_matching_conversation(
    chat_id: str, agent_tentacle_id: str, subagent_id: str
) -> None:
    manager = a_conversation_manager()
    thread_id = await _thread()
    other_thread_id = await a_thread(chat_id)
    parent = await manager.ensure(thread_id, agent_tentacle_id="parent")

    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        async with manager.lock(ConversationKey(thread_id, "inkling")):
            duplicate = tasks.create_task(
                manager.ensure(thread_id, agent_tentacle_id="inkling")
            )
            await asyncio.sleep(0)
            other = await manager.ensure(
                other_thread_id,
                agent_tentacle_id=agent_tentacle_id,
                subagent_id=subagent_id,
                parent_conversation_id=parent.id if subagent_id else None,
            )
            assert not duplicate.done()
        assert (await duplicate).id != other.id


async def test_subagents_lists_only_the_parents_own_hands() -> None:
    service = a_conversation_manager()
    thread = await _thread()
    parent = await service.ensure(thread, agent_tentacle_id="inkling")
    other = await service.ensure(thread, agent_tentacle_id="claude")
    audit = await service.ensure(
        thread,
        agent_tentacle_id="claude",
        subagent_id="repo-audit",
        parent_conversation_id=parent.id,
    )
    docs = await service.ensure(
        thread,
        agent_tentacle_id="codex",
        subagent_id="docs",
        parent_conversation_id=parent.id,
    )
    await service.ensure(
        thread,
        agent_tentacle_id="codex",
        subagent_id="stray",
        parent_conversation_id=other.id,
    )

    hands = await service.subagents(parent.id)

    assert {hand.id for hand in hands} == {audit.id, docs.id}
    assert {hand.subagent_id for hand in hands} == {"repo-audit", "docs"}


async def test_metadata_updates_skip_run_history(in_memory_engine: AsyncEngine) -> None:
    manager = a_conversation_manager()
    conversation = await manager.ensure(await a_thread(), agent_tentacle_id="claude")
    await manager.record_agent_run(
        conversation, "turn", [RawModelResponse(parts=[TextPart("saved")])]
    )

    queries = Mock()
    event.listen(in_memory_engine.sync_engine, "before_cursor_execute", queries)
    try:
        await manager.set_external_id(conversation, "session")
        await manager.set_permission_mode(conversation, "plan")
        await manager.set_effort(conversation, "high")
        await manager.grant_session_tool(conversation, "Bash")
    finally:
        event.remove(in_memory_engine.sync_engine, "before_cursor_execute", queries)
    assert all("agent_runs" not in call.args[2] for call in queries.call_args_list)
    assert all("model_messages" not in call.args[2] for call in queries.call_args_list)
    stored = await manager.get(conversation.id)
    assert stored.external_id == "session"
    assert stored.permission_mode == "plan"
    assert stored.effort == "high"
    assert stored.allowed_tools == ["Bash"]
    assert stored.runs[0].messages[0].message_text == "saved"


async def test_permission_defaults_and_grant_round_trip() -> None:
    service = a_conversation_manager()
    convo = await service.ensure(await _thread(), agent_tentacle_id="claude")
    # No project, so nothing is declared and the agent's configured default decides.
    assert convo.permission_mode is None
    assert convo.allowed_tools == []

    await service.grant_session_tool(convo, "Bash")
    await service.grant_session_tool(convo, "Bash")  # idempotent
    await service.grant_session_tool(convo, "Write")

    # A fresh manager reads the persisted grants back from the database.
    fresh = a_conversation_manager()
    reloaded = await fresh.ensure(await _thread(), agent_tentacle_id="claude")
    assert reloaded.allowed_tools == ["Bash", "Write"]


@pytest.mark.parametrize("external", [False, True])
async def test_tool_results_link_only_unbound_children_of_their_conversation(
    external: bool,
) -> None:
    manager = a_conversation_manager()
    thread = await a_thread()
    parent = await manager.ensure(thread, agent_tentacle_id="inkling")
    other = await manager.ensure(thread, agent_tentacle_id="other")
    child_runs: list[AgentRun] = []
    existing_parent = str(uuid7())
    for name, owner, call_id, parent_run_id in (
        ("mine", parent, "same-call", None),
        ("foreign", other, "same-call", None),
        ("unrelated", parent, "another-call", None),
        ("linked", parent, "same-call", existing_parent),
    ):
        child = await manager.ensure(
            thread,
            agent_tentacle_id="helper",
            subagent_id=name,
            parent_conversation_id=owner.id,
        )
        run = await manager.record_agent_run(
            child,
            str(uuid7()),
            [RawModelResponse(parts=[TextPart("Report")])],
        )
        assert run is not None
        await manager.link_parent_run(
            run.id,
            parent_run_id=parent_run_id,
            parent_tool_call_id=call_id,
        )
        child_runs.append(run)

    result = RawModelRequest(
        parts=[ToolReturnPart("commission", "Report", tool_call_id="same-call")]
    )
    parent_run_id = str(uuid7())
    loaded_messages = Mock()
    event.listen(MessageModel, "load", loaded_messages, propagate=True)
    try:
        if external:
            await manager.record_external_run(
                parent,
                run_id=parent_run_id,
                messages=[result],
                native_session_id="native-session",
                end_offset=42,
            )
        else:
            await manager.record_agent_run(parent, parent_run_id, [result])
    finally:
        event.remove(MessageModel, "load", loaded_messages)
    loaded_messages.assert_not_called()

    async with async_session() as session:
        stored = [await session.get(AgentRun, run.id) for run in child_runs]
        assert [run.parent_run_id for run in stored if run is not None] == [
            parent_run_id,
            None,
            None,
            existing_parent,
        ]


async def test_ensure_loads_existing_conversation() -> None:
    first = a_conversation_manager()
    created = await first.ensure(await _thread(), agent_tentacle_id="inkling")

    fresh = a_conversation_manager()
    fetched = await fresh.ensure(await _thread(), agent_tentacle_id="inkling")
    assert fetched.id == created.id


async def test_ensure_is_per_agent() -> None:
    service = a_conversation_manager()
    inkling = await service.ensure(await _thread(), agent_tentacle_id="inkling")
    assert inkling.agent_tentacle_id == "inkling"

    # A different agent at the same location gets its own conversation; the
    # original agent's conversation is untouched, and re-ensuring the original
    # agent returns it.
    other = await a_conversation_manager().ensure(
        await _thread(), agent_tentacle_id="other"
    )
    assert other.id != inkling.id
    assert other.agent_tentacle_id == "other"

    again = await a_conversation_manager().ensure(
        await _thread(), agent_tentacle_id="inkling"
    )
    assert again.id == inkling.id


async def test_record_run_creates_run_and_persists_messages() -> None:
    service = a_conversation_manager()
    conversation = await service.ensure(await _thread(), agent_tentacle_id="inkling")

    run_id = "run-1"
    raw = [
        RawModelRequest(
            parts=[UserPromptPart(content="hi")],
            run_id=run_id,
            timestamp=datetime.now(UTC),
        ),
        RawModelResponse(
            parts=[TextPart(content="hello")],
            run_id=run_id,
            timestamp=datetime.now(UTC),
            finish_reason="stop",
        ),
    ]
    await service.record_agent_run(conversation, run_id=run_id, messages=raw)

    fresh = a_conversation_manager()
    reloaded = await fresh.ensure(await _thread(), agent_tentacle_id="inkling")
    runs = list(reloaded.runs)
    assert len(runs) == 1
    assert runs[0].id == run_id
    assert runs[0].name is None
    listed = list(runs[0].messages)
    assert len(listed) == 2
    kinds = {type(m).__name__ for m in listed}
    assert kinds == {"ModelRequest", "ModelResponse"}
    assert len(list(await a_conversation_manager().history(reloaded.id))) == 2


@pytest.mark.parametrize("lookup", ["ensure", "get"])
async def test_native_resume_reads_no_history_and_can_append_a_run(
    in_memory_engine: AsyncEngine, lookup: Literal["ensure", "get"]
) -> None:
    service = a_conversation_manager()
    thread_id = await _thread()
    conversation = await service.ensure(thread_id, agent_tentacle_id="claude")
    messages = [RawModelResponse(parts=[TextPart(content="previous answer")])]
    await service.record_agent_run(
        conversation, run_id="previous", messages=messages, external_id="native-session"
    )
    queries = Mock()
    event.listen(in_memory_engine.sync_engine, "before_cursor_execute", queries)
    try:
        if lookup == "ensure":
            resumed = await service.ensure(
                thread_id, agent_tentacle_id="claude", with_runs=False
            )
        else:
            resumed = await service.get(conversation.id, with_runs=False)
    finally:
        event.remove(in_memory_engine.sync_engine, "before_cursor_execute", queries)

    assert resumed.external_id == "native-session"
    assert queries.call_count == 1
    statement = queries.call_args_list[0].args[2]
    assert isinstance(statement, str)
    assert "FROM conversations" in statement
    assert "agent_runs" not in statement
    assert "model_messages" not in statement
    assert "conversations.messages" not in statement
    assert "conversations.usage" not in statement
    assert "conversations.deferred_tool_requests" not in statement

    await service.record_agent_run(resumed, run_id="next", messages=messages)
    reloaded = await service.get(resumed.id)
    assert {run.id for run in reloaded.runs} == {"previous", "next"}
    assert len(await a_conversation_manager().history(reloaded.id)) == 2


async def test_run_loading_leaves_the_conversation_creation_lock(
    in_memory_engine: AsyncEngine,
) -> None:
    service = a_conversation_manager()
    thread_id = await _thread()
    conversation = await service.ensure(thread_id, agent_tentacle_id="inkling")
    await service.record_agent_run(
        conversation,
        run_id="previous",
        messages=[RawModelResponse(parts=[TextPart(content="previous answer")])],
    )
    locked: list[bool] = []
    queries = Mock(
        side_effect=lambda *_args: locked.append(
            service.lock(conversation.key).locked()
        )
    )
    event.listen(in_memory_engine.sync_engine, "before_cursor_execute", queries)
    try:
        reloaded = await service.ensure(thread_id, agent_tentacle_id="inkling")
    finally:
        event.remove(in_memory_engine.sync_engine, "before_cursor_execute", queries)

    assert len(await a_conversation_manager().history(reloaded.id)) == 1
    assert locked[0] is True
    assert len(locked) > 1
    assert not any(locked[1:])


async def test_external_run_reads_back_as_its_variant() -> None:
    """record_external_run persists the `external` variant with its transcript
    coordinates; record_agent_run stays `octomate`. A fresh manager reads each back as
    its type from the one polymorphic table."""
    service = a_conversation_manager()
    conversation = await service.ensure(await _thread(), agent_tentacle_id="claude")

    def _msgs(run_id: str) -> list[RawModelRequest | RawModelResponse]:
        return [
            RawModelRequest(
                parts=[UserPromptPart(content="hi")],
                run_id=run_id,
                timestamp=datetime.now(UTC),
            ),
            RawModelResponse(
                parts=[TextPart(content="hello")],
                run_id=run_id,
                timestamp=datetime.now(UTC),
                finish_reason="stop",
            ),
        ]

    await service.record_agent_run(
        conversation, run_id="oct", messages=_msgs("oct"), name="inkling"
    )
    await service.record_external_run(
        conversation,
        run_id="ext",
        messages=_msgs("ext"),
        name="claude",
        native_session_id="sess-9",
        source="claude-vscode",
        start_offset=0,
        end_offset=42,
        last_line_uuid="u-last",
    )

    fresh = a_conversation_manager()
    reloaded = await fresh.ensure(await _thread(), agent_tentacle_id="claude")
    by_id = {run.id: run for run in reloaded.runs}

    octomate_run = by_id["oct"]
    assert isinstance(octomate_run, AgentRun)
    assert not isinstance(octomate_run, ExternalAgentRun)

    external_run = by_id["ext"]
    assert isinstance(external_run, ExternalAgentRun)
    assert external_run.native_session_id == "sess-9"
    assert external_run.source == "claude-vscode"
    assert (external_run.start_offset, external_run.end_offset) == (0, 42)
    assert external_run.last_line_uuid == "u-last"
    # session_id doubles as the conversation's resumable handle.
    assert reloaded.external_id == "sess-9"


async def test_record_run_preserves_finish_reason() -> None:
    """The blessed ModelResponse round-trips pydantic-ai's finish_reason."""
    service = a_conversation_manager()
    conversation = await service.ensure(await _thread(), agent_tentacle_id="inkling")
    run_id = "run-fr"

    await service.record_agent_run(
        conversation,
        run_id=run_id,
        messages=[
            RawModelResponse(
                parts=[TextPart(content="halt")],
                run_id=run_id,
                timestamp=datetime.now(UTC),
                finish_reason="tool_call",
            ),
        ],
    )

    fresh = a_conversation_manager()
    reloaded = await fresh.ensure(await _thread(), agent_tentacle_id="inkling")
    msgs = list(await a_conversation_manager().history(reloaded.id))
    assert len(msgs) == 1
    assert msgs[0].finish_reason == "tool_call"


async def test_record_run_persists_name() -> None:
    service = a_conversation_manager()
    conversation = await service.ensure(await _thread(), agent_tentacle_id="inkling")

    await service.record_agent_run(
        conversation,
        run_id="run-named",
        name="triage",
        messages=[
            RawModelResponse(
                parts=[TextPart(content="route")],
                run_id="run-named",
                timestamp=datetime.now(UTC),
                finish_reason="stop",
            ),
        ],
    )

    fresh = a_conversation_manager()
    reloaded = await fresh.ensure(await _thread(), agent_tentacle_id="inkling")
    runs = list(reloaded.runs)
    assert len(runs) == 1
    assert runs[0].name == "triage"


async def test_record_run_no_op_for_empty_list() -> None:
    service = a_conversation_manager()
    conversation = await service.ensure(await _thread(), agent_tentacle_id="inkling")
    await service.record_agent_run(conversation, run_id="empty", messages=[])
    fresh = a_conversation_manager()
    reloaded = await fresh.ensure(await _thread(), agent_tentacle_id="inkling")
    assert list(reloaded.runs) == []


async def test_record_run_persists_history() -> None:
    service = a_conversation_manager()
    conversation = await service.ensure(await _thread(), agent_tentacle_id="inkling")
    assert list(await a_conversation_manager().history(conversation.id)) == []

    await service.record_agent_run(
        conversation,
        run_id="run-1",
        messages=[
            RawModelRequest(
                parts=[UserPromptPart(content="hi")],
                run_id="run-1",
                timestamp=datetime.now(UTC),
            ),
            RawModelResponse(
                parts=[TextPart(content="hello")],
                run_id="run-1",
                timestamp=datetime.now(UTC),
                finish_reason="stop",
            ),
        ],
    )

    # record_agent_run persisted the turn; a re-ensure reads it back.
    hot = await service.ensure(await _thread(), agent_tentacle_id="inkling")
    assert len(list(await a_conversation_manager().history(hot.id))) == 2


async def test_record_second_run_keeps_prior_run_messages() -> None:
    # Recording a second run through the same live conversation reference persists
    # only the new run rather than re-merging the whole conversation graph (which
    # could null a NOT NULL run_id). Both runs and all their messages survive, and
    # the passed reference is never mutated.
    service = a_conversation_manager()
    first = await service.ensure(await _thread(), agent_tentacle_id="inkling")
    await service.record_agent_run(
        first,
        run_id="run-1",
        messages=[
            RawModelRequest(
                parts=[UserPromptPart(content="first")],
                run_id="run-1",
                timestamp=datetime.now(UTC),
            ),
            RawModelResponse(
                parts=[TextPart(content="one")],
                run_id="run-1",
                timestamp=datetime.now(UTC),
                finish_reason="stop",
            ),
        ],
    )

    # The next turn records again through the SAME conversation reference (as a
    # live tentacle holds it), whose run collection is stale vs the DB.
    await service.record_agent_run(
        first,
        run_id="run-2",
        messages=[
            RawModelRequest(
                parts=[UserPromptPart(content="second")],
                run_id="run-2",
                timestamp=datetime.now(UTC),
            ),
            RawModelResponse(
                parts=[TextPart(content="two")],
                run_id="run-2",
                timestamp=datetime.now(UTC),
                finish_reason="stop",
            ),
        ],
    )

    # The passed conversation reference is never mutated (no run appended to it),
    # so its collections can't go stale and drive a graph re-merge.
    assert list(first.runs) == []

    fresh = a_conversation_manager()
    reloaded = await fresh.ensure(await _thread(), agent_tentacle_id="inkling")
    assert {run.id for run in reloaded.runs} == {"run-1", "run-2"}
    assert len(list(await a_conversation_manager().history(reloaded.id))) == 4


async def test_record_tool_denial_preserves_the_original_call() -> None:
    service = a_conversation_manager()
    conversation = await service.ensure(await _thread(), agent_tentacle_id="inkling")
    await service.record_agent_run(
        conversation,
        run_id="run-defer",
        messages=[
            RawModelRequest(
                parts=[UserPromptPart(content="do it")],
                run_id="run-defer",
                timestamp=datetime.now(UTC),
            ),
            RawModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="ask_questions",
                        args={"questions": [{"question": "?"}]},
                        tool_call_id="call_1",
                    )
                ],
                run_id="run-defer",
                timestamp=datetime.now(UTC),
            ),
        ],
    )

    # ensure() re-reads the conversation record_agent_run persisted.
    conversation = await service.ensure(await _thread(), agent_tentacle_id="inkling")
    original_ids = [
        message.id
        for message in (await a_conversation_manager().history(conversation.id))
    ]
    denial = ToolReturnPart("ask_questions", "Not carried out", tool_call_id="call_1")
    prompt = UserPromptPart("never mind")
    await service.record_agent_run(
        conversation,
        run_id="run-followup",
        messages=[
            RawModelRequest(parts=[denial, prompt], timestamp=datetime.now(UTC)),
        ],
    )

    hot = await service.ensure(await _thread(), agent_tentacle_id="inkling")
    cold = await a_conversation_manager().ensure(
        await _thread(), agent_tentacle_id="inkling"
    )
    for reloaded in (hot, cold):
        assert [
            message.id
            for message in (await a_conversation_manager().history(reloaded.id))[:-1]
        ] == original_ids
        assert (await a_conversation_manager().history(reloaded.id))[-1].parts == [
            denial,
            prompt,
        ]


async def test_fork_copies_history_preserving_trailing_deferral() -> None:
    service = a_conversation_manager()
    source = await service.ensure(await _thread(), agent_tentacle_id="inkling")
    run_id = "run-src"
    await service.record_agent_run(
        source,
        run_id=run_id,
        messages=[
            RawModelRequest(
                parts=[UserPromptPart(content="hi")],
                run_id=run_id,
                timestamp=datetime.now(UTC),
            ),
            RawModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="teleport",
                        args={"hint": "let's take this to a thread"},
                        tool_call_id="call_tp",
                    )
                ],
                run_id=run_id,
                timestamp=datetime.now(UTC),
                model_name="scripted",
                finish_reason="tool_call",
            ),
        ],
    )
    source = await service.ensure(await _thread(), agent_tentacle_id="inkling")

    target_thread = await a_thread("fork-target")
    target = await service.ensure(target_thread, agent_tentacle_id="inkling")
    run = await service.fork(source, target)
    assert run is not None

    # The target holds the forked history, including the trailing teleport deferral,
    # so a resume against it is valid.
    cold = await a_conversation_manager().ensure(
        target_thread, agent_tentacle_id="inkling"
    )
    assert [
        type(m).__name__ for m in (await a_conversation_manager().history(cold.id))
    ] == [
        "ModelRequest",
        "ModelResponse",
    ]
    # Non-trivial columns copy verbatim, not just id/parts.
    assert (
        next(iter(await a_conversation_manager().history(cold.id))).message_text == "hi"
    )
    last = list(await a_conversation_manager().history(cold.id))[-1]
    assert any(
        isinstance(part, ToolCallPart) and part.tool_name == "teleport"
        for part in last.parts
    )
    assert last.model_name == "scripted"
    assert last.finish_reason == "tool_call"

    # The origin is untouched — a fork, not a move.
    origin = await a_conversation_manager().ensure(
        await _thread(), agent_tentacle_id="inkling"
    )
    assert len(list(await a_conversation_manager().history(origin.id))) == 2


async def test_fork_rejects_non_empty_target() -> None:
    service = a_conversation_manager()
    source = await service.ensure(await _thread(), agent_tentacle_id="inkling")
    await service.record_agent_run(
        source,
        run_id="run-src",
        messages=[
            RawModelResponse(
                parts=[TextPart(content="hello")],
                run_id="run-src",
                timestamp=datetime.now(UTC),
                finish_reason="stop",
            ),
        ],
    )
    source = await service.ensure(await _thread(), agent_tentacle_id="inkling")

    target_thread = await a_thread("fork-target")
    target = await service.ensure(target_thread, agent_tentacle_id="inkling")
    await service.record_agent_run(
        target,
        run_id="run-existing",
        messages=[
            RawModelResponse(
                parts=[TextPart(content="prior")],
                run_id="run-existing",
                timestamp=datetime.now(UTC),
                finish_reason="stop",
            ),
        ],
    )
    target = await service.ensure(target_thread, agent_tentacle_id="inkling")

    with pytest.raises(ValueError, match="splice histories"):
        await service.fork(source, target)


async def test_fork_empty_source_is_noop() -> None:
    service = a_conversation_manager()
    source = await service.ensure(await _thread(), agent_tentacle_id="inkling")
    target = await service.ensure(
        await a_thread("fork-target"), agent_tentacle_id="inkling"
    )
    assert await service.fork(source, target) is None


async def test_a_subagent_conversation_is_its_own_context() -> None:
    """A subagent's conversation is distinct from the agent's own, so a
    child's history can never flatten into the parent agent's model
    context."""
    service = a_conversation_manager()
    own = await service.ensure(await _thread(), agent_tentacle_id="claude")
    child = await service.ensure(
        await _thread(),
        agent_tentacle_id="claude",
        subagent_id="agent-abc123",
        parent_conversation_id=own.id,
    )
    assert child.id != own.id
    assert child.subagent_id == "agent-abc123"
    assert child.parent_conversation_id == own.id
    assert own.subagent_id == ""
    assert own.parent_conversation_id is None

    # Re-ensuring each identity returns its own conversation, not the other's.
    assert (
        await service.ensure(await _thread(), agent_tentacle_id="claude")
    ).id == own.id
    again = await service.ensure(
        await _thread(),
        agent_tentacle_id="claude",
        subagent_id="agent-abc123",
        parent_conversation_id=own.id,
    )
    assert again.id == child.id

    # And a fresh manager resolves both from the database the same way.
    fresh = a_conversation_manager()
    assert (
        await fresh.ensure(await _thread(), agent_tentacle_id="claude")
    ).id == own.id
    assert (
        await fresh.ensure(
            await _thread(),
            agent_tentacle_id="claude",
            subagent_id="agent-abc123",
            parent_conversation_id=own.id,
        )
    ).id == child.id


async def test_a_threads_model_messages_page_newest_first_across_its_conversations() -> (
    None
):
    """One stream across every conversation the thread has had, in the order it
    happened; a subagent's work is its own conversation's and stays out. A request
    carries the chat rows it was built from."""
    threads = a_thread_manager(files=FileManager(), nerve=Nerve(), users=UserManager())
    service = a_conversation_manager()
    thread_id = await _thread()
    first = await service.ensure(thread_id, agent_tentacle_id="inkling")
    child = await service.ensure(
        thread_id,
        agent_tentacle_id="inkling",
        subagent_id="explorer",
        parent_conversation_id=first.id,
    )
    second = await service.ensure(thread_id, agent_tentacle_id="claude")
    for conversation, run_id in ((first, "run-1"), (child, "run-2"), (second, "run-3")):
        last = await service.record_agent_run(
            conversation,
            run_id,
            [
                RawModelRequest(parts=[UserPromptPart(f"ask {run_id}")]),
                RawModelResponse(parts=[TextPart(f"answer {run_id}")]),
            ],
        )
    assert last is not None
    said = await threads.record_outbound(
        ThreadKey(channel_tentacle_id="test", chat_type="dm", chat_id="chat"),
        agent_tentacle_id="claude",
        segments=[TextSegment(data={"text": "answer run-3"})],
        sender=UserProfile(channel_user_id="bot", name="Bot"),
    )
    answer = next(m for m in last.messages if m.kind == "response")
    await threads.bind_messages(
        [said.id], answer.id, kind="assistant_reply", run_id="run-3"
    )

    newest = await service.messages_page(thread_id, limit=3)
    rest = await service.messages_page(thread_id, newest.next_cursor, limit=3)

    assert [m.message_text for m in (*newest, *rest)] == [
        "answer run-3",
        "ask run-3",
        "answer run-1",
        "ask run-1",
    ]
    assert (newest.total, newest.has_more, rest.has_more) == (4, True, False)
    assert [row.id for row in newest[0].thread_messages] == [said.id]
    child_page = await service.messages_page(
        thread_id, limit=1, conversation_id=child.id
    )
    child_rest = await service.messages_page(
        thread_id, child_page.next_cursor, limit=1, conversation_id=child.id
    )
    assert [m.message_text for m in (*child_page, *child_rest)] == [
        "answer run-2",
        "ask run-2",
    ]
    assert (child_page.total, child_page.has_more, child_rest.has_more) == (
        2,
        True,
        False,
    )
    unrelated = await service.messages_page(thread_id, limit=1, conversation_id=uuid7())
    assert unrelated.total == 0


async def test_a_threads_usage_is_its_own_responses_summed() -> None:
    """What a thread cost is its own conversations' — a subagent's spend is read
    off its own conversation, as its messages are."""
    service = a_conversation_manager()
    own = await service.ensure(await _thread(), agent_tentacle_id="claude")
    child = await service.ensure(
        await _thread(),
        agent_tentacle_id="claude",
        subagent_id="explorer",
        parent_conversation_id=own.id,
    )
    for run_id, tokens in (("run-1", 10), ("run-2", 5)):
        await service.record_agent_run(
            own,
            run_id,
            [
                RawModelRequest(parts=[UserPromptPart("go")]),
                RawModelResponse(
                    parts=[TextPart("done")],
                    usage=RequestUsage(input_tokens=tokens, cache_read_tokens=1),
                ),
            ],
        )
    await service.record_agent_run(
        child,
        "run-3",
        [
            RawModelResponse(
                parts=[TextPart("looked")], usage=RequestUsage(input_tokens=99)
            )
        ],
    )

    usage = await service.usage(await _thread())

    assert (usage.input_tokens, usage.cache_read_tokens) == (15, 2)
    child_usage = await service.usage(await _thread(), conversation_id=child.id)
    assert child_usage.input_tokens == 99


async def test_a_subagent_names_its_parent_or_neither() -> None:
    """The is-subagent fact is encoded once: a child names the conversation
    that spawned it, a bare conversation names nothing. Half-set states are
    refused rather than stored."""
    service = a_conversation_manager()
    own = await service.ensure(await _thread(), agent_tentacle_id="inkling")
    with pytest.raises(ValueError, match="requires both subagent_id and"):
        await service.ensure(
            await _thread(), agent_tentacle_id="codex", subagent_id="repo-audit"
        )
    with pytest.raises(ValueError, match="a bare conversation takes neither"):
        await service.ensure(
            await _thread(), agent_tentacle_id="codex", parent_conversation_id=own.id
        )


async def test_one_bare_conversation_per_agent_is_enforced() -> None:
    """The empty subagent_id is a value, not a NULL, exactly so the plain
    unique constraint can catch a duplicate bare (thread, agent) row — NULLs
    are distinct in a unique constraint and would wave it through. If this
    raises nothing, the invariant `ensure` rests on is gone."""
    await a_conversation_manager().ensure(await _thread(), agent_tentacle_id="inkling")
    async with async_session() as session:
        session.add(
            Conversation(thread_id=await _thread(), agent_tentacle_id="inkling")
        )
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            await session.commit()


async def test_one_conversation_per_subagent_is_enforced() -> None:
    service = a_conversation_manager()
    parent = await service.ensure(await _thread(), agent_tentacle_id="inkling")
    await service.ensure(
        await _thread(),
        agent_tentacle_id="codex",
        subagent_id="repo-audit",
        parent_conversation_id=parent.id,
    )
    async with async_session() as session:
        session.add(
            Conversation(
                thread_id=await _thread(),
                agent_tentacle_id="codex",
                subagent_id="repo-audit",
            )
        )
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            await session.commit()


async def test_a_run_remembers_which_call_spawned_it() -> None:
    """The run tree: a child run names its parent run and the tool call it
    answers, and both survive a round trip through a fresh manager."""
    service = a_conversation_manager()
    parent = await service.ensure(await _thread(), agent_tentacle_id="inkling")
    parent_run = await service.record_agent_run(
        parent,
        str(uuid7()),
        [
            RawModelRequest(parts=[UserPromptPart(content="audit the repo")]),
            RawModelResponse(parts=[TextPart(content="commissioning codex")]),
        ],
    )
    assert parent_run is not None

    child = await service.ensure(
        await _thread(),
        agent_tentacle_id="codex",
        subagent_id="repo-audit",
        parent_conversation_id=parent.id,
    )
    recorded = await service.record_agent_run(
        child,
        str(uuid7()),
        [
            RawModelRequest(parts=[UserPromptPart(content="audit these files")]),
            RawModelResponse(parts=[TextPart(content="two findings")]),
        ],
        parent_run_id=parent_run.id,
        parent_tool_call_id="call-1",
    )
    assert recorded is not None

    fresh = await a_conversation_manager().ensure(
        await _thread(),
        agent_tentacle_id="codex",
        subagent_id="repo-audit",
        parent_conversation_id=parent.id,
    )
    [reloaded] = fresh.runs
    assert reloaded.parent_run_id == parent_run.id
    assert reloaded.parent_tool_call_id == "call-1"
    # The parent agent's own conversation never sees the child's messages.
    parent_fresh = await a_conversation_manager().ensure(
        await _thread(), agent_tentacle_id="inkling"
    )
    assert [
        m.message_text
        for m in (await a_conversation_manager().history(parent_fresh.id))
    ] == [
        "audit the repo",
        "commissioning codex",
    ]


async def test_a_posture_written_on_a_conversation_survives_every_later_ensure() -> (
    None
):
    """The conversation is the executor and remembers what its permission is now, so
    nothing re-derives it: a cold manager reads the row back rather than resetting it."""
    thread = await _thread()
    seeded = await a_conversation_manager().ensure(thread, agent_tentacle_id="claude")
    assert seeded.permission_mode is None

    async with async_session() as session:
        stored = await session.get(Conversation, seeded.id)
        assert stored is not None
        stored.permission_mode = "bypassPermissions"
        await session.commit()

    reloaded = await a_conversation_manager().ensure(thread, agent_tentacle_id="claude")
    assert reloaded.permission_mode == "bypassPermissions"


async def test_setting_a_posture_persists_it_and_clearing_it_hands_the_default_back() -> (
    None
):
    service = a_conversation_manager()
    thread = await _thread()
    convo = await service.ensure(thread, agent_tentacle_id="claude")

    await service.set_permission_mode(convo, "bypassPermissions")
    assert convo.permission_mode == "bypassPermissions"
    reloaded = await a_conversation_manager().ensure(thread, agent_tentacle_id="claude")
    assert reloaded.permission_mode == "bypassPermissions"

    # None is a real answer: the conversation declares nothing again, and the
    # agent's configured default decides as it did before anyone switched.
    await service.set_permission_mode(convo, None)
    cleared = await a_conversation_manager().ensure(thread, agent_tentacle_id="claude")
    assert cleared.permission_mode is None


async def test_observed_permission_names_survive_without_a_running_catalog() -> None:
    service = a_conversation_manager()
    thread = await _thread()
    conversation = await service.ensure(thread, agent_tentacle_id="custom-native")
    await service.set_permission_mode(conversation, "audit-only")
    reloaded = await service.get(conversation.id)
    assert reloaded.permission_mode == "audit-only"


async def test_native_handle_is_saved_before_any_run() -> None:
    manager = a_conversation_manager()
    conversation = await manager.ensure(await _thread(), agent_tentacle_id="codex")
    await manager.set_external_id(conversation, "native-thread")
    assert conversation.external_id is None
    stored = await a_conversation_manager().get(conversation.id)
    assert stored.external_id == "native-thread"
    assert not await stored.runs


@pytest.mark.parametrize("external_id", ["original", "replacement"])
async def test_session_binding_keeps_only_the_matching_transcript(
    external_id: str,
) -> None:
    manager = a_conversation_manager()
    conversation = await manager.ensure(await _thread(), agent_tentacle_id="claude")
    await manager.set_external_id(conversation, "original")
    transcript = Jsonl(
        name="session.jsonl", size=0, provider="filesystem", key=str(uuid7())
    )
    async with async_session() as session:
        session.add(transcript)
        stored = await session.get(Conversation, conversation.id)
        assert stored is not None
        stored.transcript_file_id = transcript.id
        await session.commit()
    conversation = await manager.get(conversation.id)

    await manager.set_external_id(conversation, external_id)

    expected = transcript.id if external_id == "original" else None
    assert conversation.external_id == "original"
    assert conversation.transcript_file_id == transcript.id
    reloaded = await manager.get(conversation.id)
    assert reloaded.external_id == external_id
    assert reloaded.transcript_file_id == expected
    async with async_session() as session:
        retained = await session.get(Jsonl, transcript.id)
        assert retained is not None
        assert (retained.expires_at is None) == (external_id == "original")


async def _carry_pair(
    tag: str,
) -> tuple[ConversationManager, UUID7, UUID7, Conversation, Conversation]:
    """A source conversation holding one recorded run with a resumable handle, and
    a fresh target beside it."""
    service = a_conversation_manager()
    source_thread = await a_thread(f"{tag}-source")
    target_thread = await a_thread(f"{tag}-target")
    source = await service.ensure(source_thread, agent_tentacle_id="claude")
    run_id = f"run-{tag}"
    await service.record_agent_run(
        source,
        run_id=run_id,
        messages=[
            RawModelRequest(
                parts=[UserPromptPart(content="hi")],
                run_id=run_id,
                timestamp=datetime.now(UTC),
            )
        ],
        external_id="sess-1",
    )
    source = await service.ensure(source_thread, agent_tentacle_id="claude")
    target = await service.ensure(target_thread, agent_tentacle_id="claude")
    return service, source_thread, target_thread, source, target


async def test_fork_carries_the_external_handle_when_asked() -> None:
    service, source_thread, target_thread, source, target = await _carry_pair("carry")

    assert await service.fork(source, target, carry_external_id=True) is not None
    assert source.external_id is None

    cold = a_conversation_manager()
    moved = await cold.ensure(target_thread, agent_tentacle_id="claude")
    assert moved.external_id == "sess-1"
    left = await cold.ensure(source_thread, agent_tentacle_id="claude")
    assert left.external_id is None


async def test_fork_leaves_the_external_handle_by_default() -> None:
    service, source_thread, target_thread, source, target = await _carry_pair("keep")

    assert await service.fork(source, target) is not None

    cold = a_conversation_manager()
    assert (
        await cold.ensure(source_thread, agent_tentacle_id="claude")
    ).external_id == "sess-1"
    assert (
        await cold.ensure(target_thread, agent_tentacle_id="claude")
    ).external_id is None


@pytest.mark.parametrize("empty", [False, True])
async def test_fork_attaches_an_independent_runtime_without_changing_source(
    empty: bool,
) -> None:
    service, _, _, source, target = await _carry_pair("fork-id")
    if empty:
        source = await service.ensure(
            await a_thread("empty-fork-source"), agent_tentacle_id="codex"
        )
        await service.set_external_id(source, "sess-1")
        source = await service.get(source.id)

    run = await service.fork(source, target, external_id="sess-fork")

    assert (run is None) == empty
    assert source.external_id == "sess-1"
    assert target.external_id == "sess-fork"
    assert (await service.get(source.id)).external_id == "sess-1"
    assert (await service.get(target.id)).external_id == "sess-fork"


async def test_fork_rejects_reusing_the_source_runtime_id() -> None:
    service, _, _, source, target = await _carry_pair("duplicate-id")

    with pytest.raises(ValueError, match="new external id"):
        await service.fork(source, target, external_id=source.external_id)

    assert (await service.get(source.id)).external_id == "sess-1"
    unchanged = await service.get(target.id)
    assert unchanged.external_id is None
    assert list(await a_conversation_manager().history(unchanged.id)) == []


async def test_fork_carries_the_handle_even_with_nothing_to_copy() -> None:
    # The runtime holds its own transcript; the handle is what resumes it, so the
    # move matters even when there is no mirror history to fork.
    service = a_conversation_manager()
    source_thread = await a_thread("carry-empty-source")
    target_thread = await a_thread("carry-empty-target")
    source = await service.ensure(source_thread, agent_tentacle_id="claude")
    async with async_session() as session:
        row = await session.get(Conversation, source.id)
        assert row is not None
        row.external_id = "sess-2"
        await session.commit()
    service = a_conversation_manager()
    source = await service.ensure(source_thread, agent_tentacle_id="claude")
    target = await service.ensure(target_thread, agent_tentacle_id="claude")

    assert await service.fork(source, target, carry_external_id=True) is None

    cold = a_conversation_manager()
    assert (
        await cold.ensure(target_thread, agent_tentacle_id="claude")
    ).external_id == "sess-2"
    assert (
        await cold.ensure(source_thread, agent_tentacle_id="claude")
    ).external_id is None


async def test_native_message_pages_preserve_transcript_order() -> None:
    manager = a_conversation_manager()
    conversation = await manager.ensure(await _thread(), agent_tentacle_id="claude")
    # Turns commit serially even when the transcript's clocks go backwards.
    for run_id, offset, day in (("earlier", 0, 2), ("later", 100, 1)):
        await manager.record_external_run(
            conversation,
            run_id=run_id,
            native_session_id="session",
            start_offset=offset,
            end_offset=offset + 100,
            messages=[
                RawModelRequest(
                    parts=[UserPromptPart(run_id)],
                    timestamp=datetime(2026, 1, day, 12, tzinfo=UTC),
                ),
                RawModelResponse(
                    parts=[TextPart(run_id)],
                    timestamp=datetime(2026, 1, day, 11, tzinfo=UTC),
                ),
            ],
        )
    page = await manager.messages_page(conversation.thread_id, limit=1)
    found = list(page.items)
    while page.has_more:
        page = await manager.messages_page(
            conversation.thread_id, page.next_cursor, limit=1
        )
        found.extend(page.items)
    assert [(m.run_id, m.kind) for m in found] == [
        ("later", "response"),
        ("later", "request"),
        ("earlier", "response"),
        ("earlier", "request"),
    ]
    assert [m.id for m in found] == sorted((m.id for m in found), reverse=True)


async def test_empty_run_reservation_never_replaces_transcript_messages() -> None:
    manager = a_conversation_manager()
    conversation = await manager.ensure(await _thread(), agent_tentacle_id="claude")
    placeholder = await manager.record_external_run(
        conversation,
        run_id="turn",
        native_session_id="session",
    )
    assert placeholder is not None
    assert list(placeholder.messages) == []
    run = await manager.record_external_run(
        conversation,
        run_id="turn",
        native_session_id="session",
        messages=[RawModelResponse(parts=[TextPart("recorded")])],
        start_offset=0,
        end_offset=100,
    )
    assert run is not None
    message_ids = [m.id for m in run.messages]
    await manager.record_external_run(
        conversation,
        run_id="turn",
        native_session_id="session",
    )
    stored = await manager.get(conversation.id)
    assert len(stored.runs) == 1
    assert [
        m.id for m in (await a_conversation_manager().history(stored.id))
    ] == message_ids
    assert stored.runs[0].end_offset == 100


@pytest.mark.parametrize("count", [1, 100])
@pytest.mark.parametrize("provisional", [False, True])
async def test_completing_native_runs_does_not_query_each_new_message(
    in_memory_engine: AsyncEngine, count: int, provisional: bool
) -> None:
    manager = a_conversation_manager()
    conversation = await manager.ensure(await a_thread(), agent_tentacle_id="claude")
    reserved = await manager.record_external_run(
        conversation,
        "turn",
        [
            RawModelRequest(parts=[UserPromptPart(f"provisional {index}")])
            for index in range(count)
        ]
        if provisional
        else [],
        native_session_id="session",
    )
    assert reserved is not None
    untouched = await manager.record_external_run(
        conversation,
        "untouched",
        [RawModelRequest(parts=[UserPromptPart("another run")])],
        native_session_id="session",
        end_offset=50,
    )
    assert untouched is not None
    queries = Mock()
    event.listen(in_memory_engine.sync_engine, "before_cursor_execute", queries)
    try:
        completed = await manager.record_external_run(
            conversation,
            "turn",
            [RawModelResponse(parts=[TextPart(str(index))]) for index in range(count)],
            native_session_id="session",
            end_offset=100,
            model_name="completed-model",
            context_used=42,
        )
    finally:
        event.remove(in_memory_engine.sync_engine, "before_cursor_execute", queries)
    assert (
        sum(call.args[2].startswith("SELECT") for call in queries.call_args_list) == 4
    )
    deletes = [
        call for call in queries.call_args_list if call.args[2].startswith("DELETE")
    ]
    assert len(deletes) == int(provisional)
    if provisional:
        assert not deletes[0].args[5]  # One set-based DELETE, not per-row executemany.
    assert completed is not None
    assert completed.id == reserved.id
    restored = await manager.get(conversation.id)
    runs = {run.id: run for run in restored.runs}
    assert [message.id for message in runs[untouched.id].messages] == [
        message.id for message in untouched.messages
    ]
    run = runs[reserved.id]
    assert run.model_name == "completed-model"
    assert run.context_used == 42
    assert [message.message_text for message in run.messages] == [
        str(index) for index in range(count)
    ]
    assert all(message.run_id == reserved.id for message in run.messages)
    assert not {message.id for message in reserved.messages}.intersection(
        message.id for message in run.messages
    )
