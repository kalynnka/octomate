"""Explicit skills share Codex's driven turn and command receipt paths."""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock

import pytest
from arcanus.materia.sqlalchemy import selectinload
from openai_codex import (
    AsyncThread,
    AsyncTurnHandle,
    ImageInput,
    SkillInput,
    TextInput,
    TurnResult,
)
from openai_codex._run import _collect_async_turn_result
from openai_codex.api import ApprovalMode, Sandbox
from openai_codex.errors import CodexError, InvalidRequestError
from openai_codex.generated.v2_all import (
    Account,
    ApiKeyAccount,
    ConfigReadResponse,
    GetAccountRateLimitsResponse,
    GetAccountResponse,
    ItemCompletedNotification,
    ItemStartedNotification,
    ListMcpServerStatusResponse,
    ReasoningEffort,
    ReviewTarget,
    SkillsListEntry,
    ThreadItem,
    ThreadTokenUsage,
    ThreadTokenUsageUpdatedNotification,
    TurnCompletedNotification,
    TurnStatus,
)
from openai_codex.models import Notification
from pydantic_ai import AgentRunResultEvent, BinaryContent
from pydantic_ai.exceptions import AgentRunError
from pydantic_ai.messages import ModelRequest, UserPromptPart
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import ChannelConfig
from octomate.config.agents import CodexConfig
from octomate.config.agents.codex import CodexReasoningEffort
from octomate.database import async_session
from octomate.events import RunReadyEvent
from octomate.managers.invocation import RunInterrupted
from octomate.schemas.commands import (
    CommandContext,
    CommandError,
    CommandIntent,
    CommandResult,
)
from octomate.schemas.compactions import Compaction
from octomate.schemas.conversation import Conversation
from octomate.schemas.events import MessageEvent
from octomate.schemas.messages import ModelRequest as StoredModelRequest
from octomate.schemas.thread import ThreadCommand
from octomate.schemas.user import UserProfile
from octomate.signals import CommandSignal
from octomate.types.json import JsonObject
from octomate.types.model import ModelCatalog, ModelMeta
from tentacles.codex import CodexTentacle
from tentacles.codex import ink as codex_ink
from tentacles.codex import pool as codex_pool
from tentacles.codex.schemas import (
    ThreadSettingsUpdateResponse,
    ThreadStartParams,
    TurnStartParams,
)
from tests.agent.codex.test_adapter import token_breakdown
from tests.agent.codex.test_tentacle import (
    KEY,
    FakeCodex,
    FakeThread,
    FakeTurn,
    failed_script,
    reset_fake_codex,
    text_script,
    turn_started,
)
from tests.support.agents import override_model
from tests.support.channels import FakeChannelTentacle
from tests.support.invocations import invocation_for
from tests.support.managers import a_conversation_manager
from tests.support.nerve import interrupt_and_wait, kick_and_wait
from tests.support.users import a_user


@pytest.fixture
async def execution(
    monkeypatch: pytest.MonkeyPatch, in_memory_engine: AsyncEngine
) -> AsyncGenerator[tuple[CodexTentacle, CommandContext, AsyncMock]]:
    monkeypatch.setattr(codex_pool, "SharedCodex", FakeCodex)
    monkeypatch.setattr(codex_ink, "AsyncThread", lambda client, id: FakeThread(id))
    monkeypatch.setattr(
        codex_ink.CodexInk, "generate_thread_title", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        codex_ink,
        "AsyncTurnHandle",
        lambda client, thread_id, turn_id, *, _subscription: _subscription,
    )
    reset_fake_codex(text_script("reviewed", thread_id="thread-new"))
    app = Octomate()
    app.connect(
        FakeChannelTentacle(
            octomate=app, config=ChannelConfig(type="fake", agents=["codex"])
        )
    )
    agent = app.connect(
        CodexTentacle(
            app, config=CodexConfig(permission_mode="auto_review"), deps=app.managers
        )
    )
    user = await a_user("alice", profiles={KEY.channel_tentacle_id: KEY.user_id})
    thread = await app.threads.ensure(KEY, owner_id=user.id)
    await app.threads.record_inbounds(
        [
            MessageEvent(
                tentacle_id=KEY.channel_tentacle_id,
                chat_type=KEY.chat_type,
                chat_id=KEY.chat_id,
                user_id=KEY.user_id,
                sender=UserProfile(channel_user_id=KEY.user_id, user_id=user.id),
            )
        ]
    )
    await app.threads.record_handoff(thread, to_agent_tentacle_id=agent.id)
    conversation = await app.conversations.ensure(thread.id, agent_tentacle_id=agent.id)
    async with app.workspaces.open(thread.id, None, user.id) as workspace:
        context = CommandContext(
            agent_id=agent.id,
            user_id=user.id,
            address=KEY,
            cwd=workspace.path,
            conversation=conversation,
            permission_mode=agent.default_permission_mode,
        )
        skills = AsyncMock(
            return_value=SkillsListEntry.model_validate(
                {
                    "cwd": str(workspace.path),
                    "errors": [],
                    "skills": [
                        {
                            "name": "review",
                            "path": str(workspace.path / "review/SKILL.md"),
                            "description": "Review this workspace",
                            "enabled": True,
                            "scope": "repo",
                        }
                    ],
                }
            )
        )
        monkeypatch.setattr(agent.ink, "skills", skills)
        async with agent:
            try:
                yield agent, context, skills
            finally:
                await app.commands.close()


async def deliver(
    agent: CodexTentacle,
    context: CommandContext,
    command: str,
    *,
    arguments: str = "",
    delivery_id: str = "delivery-1",
) -> CommandResult | CommandError:
    intent = CommandIntent(command_id=f"builtin:{command}", arguments=arguments)
    async with agent.deps.commands.validate(
        agent, context, intent, delivery_id=delivery_id
    ) as validated:
        if isinstance(validated, CommandResult | CommandError):
            return validated
        async with agent.deps.commands.execute(
            agent, intent, validated, delivery_id=delivery_id
        ) as result:
            if isinstance(result, CommandResult | CommandError):
                return result
            events = [event async for event in result]
            assert isinstance(events[-1], AgentRunResultEvent)
    assert context.conversation is not None
    receipt = await agent.deps.threads.find_message(
        context.conversation.thread_id, delivery_id, "inbound"
    )
    assert isinstance(receipt, ThreadCommand)
    assert receipt.outcome is not None
    return receipt.outcome


async def request_for(agent: CodexTentacle, context: CommandContext) -> AsyncMock:
    """Select the same owner-scoped runtime used by native command execution."""
    assert context.conversation is not None
    async with invocation_for(
        agent,
        conversation_address=context.address,
        thread_id=context.conversation.thread_id,
        conversation_id=context.conversation.id,
        owner_id=context.user_id,
    ) as invocation:
        client = await agent.ink.pool.acquire(
            invocation.habitat,
            home=invocation.home,
            env=invocation.habitat.environment,
        )
    request = client._client.request
    assert isinstance(request, AsyncMock)
    return request


@pytest.mark.parametrize("command", [False, True])
@pytest.mark.parametrize("model_selection", ["qualified", "bare", "default"])
@pytest.mark.parametrize(
    "effort", [None, "high", "none", "max", "ultra", "future-effort"]
)
async def test_runs_apply_saved_effort(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    command: bool,
    model_selection: str,
    effort: str | None,
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    model = next(iter(agent.catalog.models))
    override_model(
        agent,
        model,
        meta=ModelMeta(
            description="Test model",
            efforts=("high", "none", "max", "ultra", "future-effort"),
        ),
    )
    selected = (
        model
        if model_selection == "qualified"
        else model.partition(":")[2]
        if model_selection == "bare"
        else None
    )
    context = replace(context, model=selected)
    await agent.deps.conversations.set_effort(conversation, "high")
    await agent.deps.conversations.set_effort(conversation, effort)
    if command:
        catalog = await agent.discover_commands(context)
        intent = CommandIntent(
            command_id=next(
                item for item in catalog.descriptors if item.id.startswith("skill:")
            ).id
        )
        async with invocation_for(
            agent,
            conversation_address=context.address,
            thread_id=conversation.thread_id,
            conversation_id=conversation.id,
            model=context.model,
            owner_id=context.user_id,
        ) as prepared:
            async for _ in agent.execute_command(context, intent, invocation=prepared):
                pass
    else:
        async with invocation_for(
            agent,
            conversation_address=context.address,
            thread_id=conversation.thread_id,
            conversation_id=conversation.id,
            owner_id=context.user_id,
            model=selected,
        ) as invocation:
            await agent.run(
                "review",
                conversation_address=context.address,
                invocation=invocation,
            )
    assert FakeCodex.turn_calls[-1].effort == (
        ReasoningEffort(effort) if effort is not None else None
    )
    if model_selection == "default":
        assert FakeCodex.turn_calls[-1].model is None
    else:
        assert FakeCodex.turn_calls[-1].model == model.partition(":")[2]


async def test_turn_keeps_the_effort_selected_before_the_conversation_changes(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    model = next(iter(agent.catalog.models))
    override_model(agent, model, meta=ModelMeta("Test model", efforts=("high",)))
    async with invocation_for(
        agent,
        conversation_address=context.address,
        thread_id=conversation.thread_id,
        conversation_id=conversation.id,
        owner_id=context.user_id,
        model=model,
    ) as invocation:
        assert invocation.effort is None
        await agent.deps.conversations.set_effort(conversation, "high")
        await agent.run(
            "review", conversation_address=context.address, invocation=invocation
        )
    assert FakeCodex.turn_calls[-1].effort is None


async def test_status_and_reasoning_use_the_selected_provider_catalog(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent, context, _ = execution
    monkeypatch.setattr(agent.ink, "account_status", AsyncMock(return_value=""))
    catalog = ModelCatalog(
        {"lab:pro": ModelMeta("Pro", efforts=("high",), default_effort="high")},
        default_model="lab:pro",
        requires_model=True,
        namespace="lab",
    )
    agent.deps.providers.register_models(agent.id, catalog)
    agent.deps.invocations.register(agent)
    context = replace(context, model="lab:pro")
    status = await deliver(agent, context, "status")
    assert isinstance(status, CommandResult)
    assert "Model: lab:pro" in status.model_dump_json()
    assert "Effort: high" in status.model_dump_json()

    result = await deliver(
        agent, context, "reasoning", arguments="high", delivery_id="effort"
    )
    assert isinstance(result, CommandResult)


@pytest.mark.parametrize("preferred", [None, "high"])
async def test_status_and_turn_use_only_supported_effort_defaults(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
    preferred: str | None,
) -> None:
    agent, context, _ = execution
    monkeypatch.setattr(agent.ink, "account_status", AsyncMock(return_value=""))
    conversation = context.conversation
    assert conversation is not None
    agent.config.effort = CodexReasoningEffort.xhigh
    monkeypatch.setattr(FakeCodex, "supported_efforts", ("high",))
    await agent.discover_models()
    model = next(iter(agent.catalog.models))
    agent.octomate.invocations.register(agent)
    if preferred:
        await agent.octomate.users.update_preferences(
            context.user_id, {"agents": {agent.id: {"efforts": {model: preferred}}}}
        )
    async with invocation_for(
        agent,
        conversation_address=context.address,
        thread_id=conversation.thread_id,
        conversation_id=conversation.id,
        owner_id=context.user_id,
        model=model,
    ) as invocation:
        status = await deliver(agent, context, "status")
        await agent.run(
            "review",
            conversation_address=context.address,
            invocation=invocation,
        )
    assert FakeCodex.turn_calls[-1].effort == (
        ReasoningEffort(preferred) if preferred is not None else None
    )
    assert isinstance(status, CommandResult)
    assert f"Effort: {preferred or 'runtime default'}" in status.model_dump_json()


async def test_effort_uses_last_reported_model_instead_of_new_session_default(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    agent.deps.providers.register_models(
        agent.id,
        ModelCatalog(
            {
                "openai:test-model": ModelMeta("Default", efforts=("low",)),
                "openai:previous": ModelMeta("Previous", efforts=("high",)),
            },
            default_model="openai:test-model",
        ),
    )
    await agent.deps.conversations.record_agent_run(
        conversation,
        str(uuid7()),
        [ModelRequest(parts=[UserPromptPart("previous")])],
        model_name="previous",
    )
    await agent.deps.conversations.record_agent_run(
        conversation, str(uuid7()), [ModelRequest(parts=[UserPromptPart("unknown")])]
    )
    result = await deliver(agent, context, "reasoning", arguments="high")
    assert isinstance(result, CommandResult)
    conversation = await agent.deps.conversations.get(conversation.id)
    assert conversation.effort == "high"
    assert await agent.deps.invocations.resolve_effort(agent, conversation) == "high"
    with pytest.raises(ValueError, match="does not take effort 'high'"):
        await agent.deps.invocations.resolve_effort(
            agent, conversation, model="openai:test-model"
        )


async def test_command_rejects_effort_unsupported_by_current_model(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    model = next(iter(agent.catalog.models))
    override_model(
        agent, model, meta=ModelMeta(description="Test model", efforts=("low",))
    )
    await agent.deps.conversations.set_effort(conversation, "high")
    async with AsyncExitStack() as stack:
        with pytest.raises(ValueError, match="does not take effort 'high'"):
            await stack.enter_async_context(
                invocation_for(
                    agent,
                    conversation_address=context.address,
                    thread_id=conversation.thread_id,
                    conversation_id=conversation.id,
                    owner_id=context.user_id,
                    model=model,
                )
            )
    assert not FakeCodex.thread_calls
    assert not FakeCodex.turn_calls


@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("arguments", ["", "  inspect $HOME\n--detail  "])
async def test_skill_turn_preserves_input_context_and_records_outcome(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    resumed: bool,
    arguments: str,
) -> None:
    agent, context, skills = execution
    conversation = context.conversation
    assert conversation is not None
    if resumed:
        await agent.octomate.conversations.set_external_id(conversation, "prior-thread")
        conversation = await agent.deps.conversations.get(conversation.id)
        context = replace(context, conversation=conversation)
        FakeCodex.script = text_script("reviewed", thread_id="prior-thread")
    catalog = await agent.discover_commands(context)
    descriptor = next(
        item for item in catalog.descriptors if item.id.startswith("skill:")
    )
    intent = CommandIntent(command_id=descriptor.id, arguments=arguments)
    async with AsyncExitStack() as stack:
        validated = await stack.enter_async_context(
            agent.octomate.commands.validate(
                agent, context, intent, delivery_id="command-1"
            )
        )
        assert isinstance(validated, tuple)
        stream = await stack.enter_async_context(
            agent.octomate.commands.execute(
                agent, intent, validated, delivery_id="command-1"
            )
        )
        assert isinstance(stream, AsyncGenerator)
        events = [event async for event in stream]
    assert isinstance(events[-1], AgentRunResultEvent)
    assert events[-1].result.output == "reviewed"
    [call] = FakeCodex.turn_calls
    assert context.cwd is not None
    expected = [SkillInput("review", str(context.cwd / "review/SKILL.md"))]
    assert call.prompt == ([*expected, TextInput(arguments)] if arguments else expected)
    assert call.cwd == str(context.cwd)
    assert FakeCodex.thread_calls[0].kind == ("resume" if resumed else "start")
    assert FakeCodex.thread_calls[0].thread_id == ("prior-thread" if resumed else None)
    assert skills.await_count == 2
    skills.assert_awaited_with(context.cwd)
    stored = await agent.octomate.conversations.get(conversation.id)
    [run] = await stored.runs
    assert run.native_session_id == ("prior-thread" if resumed else "thread-new")
    prompt = "/review" + (f" {arguments}" if arguments else "")
    assert any(
        isinstance(part, UserPromptPart) and part.content == prompt
        for message in await run.messages
        for part in message.parts
    )
    receipt = await agent.octomate.threads.find_message(
        conversation.thread_id, "command-1", "inbound"
    )
    assert isinstance(receipt, ThreadCommand)
    assert receipt.intent == intent
    assert receipt.outcome is not None
    assert receipt.outcome.status == "completed"


@pytest.mark.parametrize("change", ["disabled", "removed", "other_workspace", "forged"])
async def test_skill_execution_rejects_stale_or_undiscovered_paths(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock], change: str
) -> None:
    agent, context, skills = execution
    catalog = await agent.discover_commands(context)
    descriptor = next(
        item for item in catalog.descriptors if item.id.startswith("skill:")
    )
    entry = skills.return_value
    assert isinstance(entry, SkillsListEntry)
    command_id = descriptor.id
    if change == "disabled":
        entry.skills[0].enabled = False
    elif change == "removed":
        entry.skills.clear()
    elif change == "other_workspace":
        entry.skills[0].path.root = "/different/workspace/review/SKILL.md"
    else:
        command_id = "skill:/client/supplied/SKILL.md"
    async with agent.octomate.commands.validate(
        agent, context, CommandIntent(command_id=command_id), delivery_id="stale"
    ) as outcome:
        assert isinstance(outcome, CommandError)
        assert outcome.status == "unknown"
    assert FakeCodex.thread_calls == []
    assert FakeCodex.turn_calls == []


@pytest.mark.parametrize("cancel", [False, True])
async def test_detached_skill_stream_drains_before_releasing_the_command_guard(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
    cancel: bool,
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    catalog = await agent.discover_commands(context)
    descriptor = next(
        item for item in catalog.descriptors if item.id.startswith("skill:")
    )
    observed, detach, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def gated_stream(turn: FakeTurn) -> AsyncIterator[Notification]:
        yield turn_started(turn)
        yield FakeCodex.script[0]
        await finish.wait()
        for event in FakeCodex.script[1:]:
            yield event

    async def consume() -> None:
        intent = CommandIntent(command_id=descriptor.id)
        async with AsyncExitStack() as stack:
            validated = await stack.enter_async_context(
                agent.octomate.commands.validate(
                    agent, context, intent, delivery_id="detached"
                )
            )
            assert isinstance(validated, tuple)
            stream = await stack.enter_async_context(
                agent.octomate.commands.execute(
                    agent, intent, validated, delivery_id="detached"
                )
            )
            assert isinstance(stream, AsyncGenerator)
            async for _ in stream:
                observed.set()
                await detach.wait()
                break

    monkeypatch.setattr(FakeTurn, "stream", gated_stream)
    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(observed.wait(), timeout=5)
        if cancel:
            task.cancel()
        else:
            detach.set()
        await asyncio.sleep(0)
        assert not task.done()
        assert conversation.id in agent.octomate.gateway.sessions
        assert len(agent.live_turns) == 1
    finally:
        finish.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
        else:
            await asyncio.wait_for(task, timeout=5)
    assert conversation.id not in agent.octomate.gateway.sessions
    assert agent.live_turns == {}
    assert agent.deferrals.contexts == {}
    assert not FakeCodex.turns[0].interrupted
    stored = await agent.octomate.conversations.get(conversation.id)
    assert len(await stored.runs) == 1
    receipt = await agent.octomate.threads.find_message(
        conversation.thread_id, "detached", "inbound"
    )
    assert isinstance(receipt, ThreadCommand)
    assert receipt.outcome is not None
    assert receipt.outcome.status == "failed"


async def test_permission_update_applies_to_next_turn_on_the_same_thread(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    finish = asyncio.Event()

    async def stream(turn: FakeTurn) -> AsyncIterator[Notification]:
        yield turn_started(turn)
        for notification in FakeCodex.script:
            if isinstance(notification.payload, TurnCompletedNotification):
                await finish.wait()
            yield notification

    monkeypatch.setattr(FakeTurn, "stream", stream)
    async with (
        invocation_for(
            agent,
            conversation_address=context.address,
            thread_id=conversation.thread_id,
            conversation_id=conversation.id,
            owner_id=context.user_id,
        ) as invocation,
        agent.run_stream_events(
            "work", conversation_address=context.address, invocation=invocation
        ) as events,
    ):
        try:
            await anext(events)
            assert invocation.id in agent.live_turns
            await agent.set_permission_mode(conversation, "full_access")
            request = await request_for(agent, context)
            assert isinstance(request, AsyncMock)
            request.assert_awaited_with(
                "thread/settings/update",
                {
                    "threadId": "thread-new",
                    "approvalPolicy": "never",
                    "approvalsReviewer": None,
                    "permissions": ":danger-full-access",
                },
                response_model=ThreadSettingsUpdateResponse,
            )
            assert not FakeCodex.turns[0].interrupted
        finally:
            finish.set()
        async for _ in events:
            pass
    assert len(FakeCodex.turn_calls) == 1
    async with invocation_for(
        agent,
        conversation_address=context.address,
        thread_id=conversation.thread_id,
        conversation_id=conversation.id,
        owner_id=context.user_id,
    ) as invocation:
        await agent.run(
            "continue",
            conversation_address=context.address,
            invocation=invocation,
        )
    stored = await agent.deps.conversations.get(conversation.id)
    assert stored.permission_mode == "full_access"
    assert [run.permission_mode for run in await stored.runs] == [
        "auto_review",
        "full_access",
    ]
    assert len(FakeCodex.thread_calls) == 1
    assert FakeCodex.turn_calls[-1].sandbox is Sandbox.full_access
    assert FakeCodex.turn_calls[-1].approval_mode is ApprovalMode.deny_all


@pytest.mark.parametrize(
    ("mode", "reviewer"),
    [("user_review", "user"), ("auto_review", "auto_review"), (None, "auto_review")],
)
async def test_permission_update_resets_native_reviewer_on_an_idle_thread(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    mode: str | None,
    reviewer: str,
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    await agent.set_permission_mode(conversation, "full_access")
    async with invocation_for(
        agent,
        conversation_address=context.address,
        thread_id=conversation.thread_id,
        conversation_id=conversation.id,
        owner_id=context.user_id,
    ) as invocation:
        await agent.run(
            "work",
            conversation_address=context.address,
            invocation=invocation,
        )
    request = await request_for(agent, context)
    assert isinstance(request, AsyncMock)
    request.reset_mock()
    await agent.set_permission_mode(conversation, mode)
    request.assert_awaited_once_with(
        "thread/settings/update",
        {
            "threadId": "thread-new",
            "approvalPolicy": "on-request",
            "approvalsReviewer": reviewer,
            "permissions": "octomate-workspace",
        },
        response_model=ThreadSettingsUpdateResponse,
    )
    assert len(FakeCodex.turn_calls) == 1
    stored = await agent.deps.conversations.get(conversation.id)
    assert stored.permission_mode == mode


@pytest.mark.parametrize("native_thread", [False, True])
async def test_unloaded_permission_selection_does_not_open_a_native_thread(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    native_thread: bool,
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    if native_thread:
        await agent.deps.conversations.set_external_id(conversation, "unloaded-thread")
        conversation = await agent.deps.conversations.get(conversation.id)
        context = replace(context, conversation=conversation)
    request = await request_for(agent, context)
    assert isinstance(request, AsyncMock)
    request.reset_mock()
    await agent.set_permission_mode(conversation, "full_access")
    request.assert_not_awaited()
    assert not FakeCodex.thread_calls
    assert not FakeCodex.turn_calls
    stored = await agent.deps.conversations.get(conversation.id)
    assert stored.permission_mode == "full_access"


async def test_rejected_codex_permission_update_does_not_save_the_selection(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    async with invocation_for(
        agent,
        conversation_address=context.address,
        thread_id=conversation.thread_id,
        conversation_id=conversation.id,
        owner_id=context.user_id,
    ) as invocation:
        await agent.run(
            "work",
            conversation_address=context.address,
            invocation=invocation,
        )
    request = await request_for(agent, context)
    assert isinstance(request, AsyncMock)
    request.side_effect = CodexError("permission update rejected")
    with pytest.raises(CodexError, match="permission update rejected"):
        await agent.set_permission_mode(conversation, "full_access")
    stored = await agent.deps.conversations.get(conversation.id)
    assert stored.permission_mode is None


@pytest.mark.parametrize("account", [None, Account(ApiKeyAccount(type="apiKey"))])
async def test_status_before_a_conversation_does_not_start_codex(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    account: Account | None,
) -> None:
    agent, context, _ = execution
    context = replace(context, conversation=None, cwd=None)
    request = agent.ink.pool.core_client._client.request
    assert isinstance(request, AsyncMock)
    request.reset_mock()
    request.side_effect = [
        GetAccountResponse(account=account, requires_openai_auth=True)
    ]
    events = [
        event
        async for event in agent.execute_command(
            context, CommandIntent(command_id="builtin:status"), invocation=None
        )
    ]
    assert len(events) == 1
    assert isinstance(events[0], CommandResult)
    text = events[0].model_dump_json()
    assert "Conversation: not created" in text
    assert "Token usage: not reported yet." in text
    assert "Account limits: unavailable (not signed in with ChatGPT)." in text
    request.assert_awaited_once_with(
        "account/read", {"refreshToken": False}, response_model=GetAccountResponse
    )
    assert not FakeCodex.thread_calls
    assert not FakeCodex.turn_calls


@pytest.mark.parametrize("multiple_buckets", [False, True])
async def test_status_reads_account_limits_without_a_conversation(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock], multiple_buckets: bool
) -> None:
    agent, context, _ = execution
    request = agent.ink.pool.core_client._client.request
    assert isinstance(request, AsyncMock)
    request.reset_mock()
    response = GetAccountRateLimitsResponse.model_validate(
        {
            "rateLimits": {
                "primary": {
                    "usedPercent": 25,
                    "windowDurationMins": 300,
                    "resetsAt": 0,
                },
                "secondary": {"usedPercent": 100, "windowDurationMins": 10080},
            },
            "rateLimitsByLimitId": {
                "other": {
                    "limitName": "Other model",
                    "primary": {"usedPercent": 42, "windowDurationMins": 15},
                    "secondary": {"usedPercent": 0},
                }
            }
            if multiple_buckets
            else None,
        }
    )
    request.side_effect = [
        GetAccountResponse.model_validate(
            {
                "account": {"type": "chatgpt", "email": None, "planType": "pro"},
                "requiresOpenaiAuth": True,
            }
        ),
        response,
    ]
    result = await agent.commands.control(
        replace(context, conversation=None, cwd=None),
        CommandIntent(command_id="builtin:status"),
        invocation=None,
    )
    assert isinstance(result, CommandResult)
    text = result.model_dump_json()
    assert "Account plan: pro" in text
    if multiple_buckets:
        assert "Other model 15m limit: 58% left; resets not reported" in text
        assert "Other model secondary limit: 100% left; resets not reported" in text
        assert "codex 5h limit" not in text
    else:
        assert "codex 5h limit: 75% left; resets 1970-01-01 00:00 UTC" in text
        assert "codex 7d limit: 0% left; resets not reported" in text
    assert [call.args for call in request.await_args_list] == [
        ("account/read", {"refreshToken": False}),
        ("account/rateLimits/read", None),
    ]
    assert not FakeCodex.thread_calls
    assert not FakeCodex.turn_calls


@pytest.mark.parametrize("context_window", [None, 200_000])
@pytest.mark.parametrize("copied_history", [False, True])
async def test_status_uses_latest_recorded_native_usage(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    context_window: int | None,
    copied_history: bool,
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    for input_tokens in (1_200, 2_400):
        FakeCodex.script.insert(
            -1,
            Notification(
                "thread/tokenUsage/updated",
                ThreadTokenUsageUpdatedNotification(
                    thread_id="thread-new",
                    turn_id="turn-1",
                    token_usage=ThreadTokenUsage(
                        last=token_breakdown(input_tokens=110, output_tokens=10),
                        total=token_breakdown(
                            input_tokens=input_tokens,
                            output_tokens=600,
                            cached_input_tokens=1_000,
                        ),
                        model_context_window=context_window,
                    ),
                ),
            ),
        )
    async with invocation_for(
        agent,
        conversation_address=context.address,
        thread_id=conversation.thread_id,
        conversation_id=conversation.id,
        owner_id=context.user_id,
    ) as invocation:
        await agent.run(
            "review",
            conversation_address=context.address,
            invocation=invocation,
        )
    conversation = await agent.deps.conversations.get(conversation.id, with_runs=False)
    if copied_history:
        await agent.deps.conversations.set_external_id(conversation, "forked-thread")
        conversation = await agent.deps.conversations.get(conversation.id)
        context = replace(context, conversation=conversation)
    request = agent.ink.pool.core_client._client.request
    assert isinstance(request, AsyncMock)
    request.side_effect = [GetAccountResponse(account=None, requires_openai_auth=True)]
    result = await agent.commands.control(
        replace(context, conversation=conversation),
        CommandIntent(command_id="builtin:status"),
        invocation=None,
    )
    assert isinstance(result, CommandResult)
    text = result.model_dump_json()
    if copied_history:
        assert "Token usage: not reported yet." in text
        assert "3,000 total" not in text
    else:
        assert (
            "Token usage: 3,000 total (2,400 input, 600 output; 1,000 cached input, 3 reasoning output)"
            in text
        )
        assert "Last request: 120 tokens" in text
        assert (
            "Context window: 200,000 tokens"
            if context_window
            else "Context window: not reported"
        ) in text
    assert len(FakeCodex.thread_calls) == 1
    assert len(FakeCodex.turn_calls) == 1


@pytest.mark.parametrize("reported", [False, True])
async def test_status_does_not_invent_missing_quota_windows(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock], reported: bool
) -> None:
    agent, context, _ = execution
    request = agent.ink.pool.core_client._client.request
    assert isinstance(request, AsyncMock)
    request.side_effect = [
        GetAccountResponse.model_validate(
            {
                "account": {"type": "chatgpt", "email": None, "planType": "pro"},
                "requiresOpenaiAuth": True,
            }
        ),
        GetAccountRateLimitsResponse.model_validate(
            {"rateLimits": {}, "rateLimitsByLimitId": {} if reported else None}
        ),
    ]
    result = await agent.commands.control(
        context, CommandIntent(command_id="builtin:status"), invocation=None
    )
    assert isinstance(result, CommandResult)
    assert "Account limits: not reported." in result.model_dump_json()


async def test_status_rejects_arguments_before_reading_account(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
) -> None:
    agent, context, _ = execution
    request = agent.ink.pool.core_client._client.request
    assert isinstance(request, AsyncMock)
    request.reset_mock()
    result = await agent.commands.control(
        context,
        CommandIntent(command_id="builtin:status", arguments="extra"),
        invocation=None,
    )
    assert isinstance(result, CommandError)
    assert result.status == "unsupported"
    request.assert_not_awaited()


@pytest.mark.parametrize("argument", ["", "high", "invalid"])
async def test_reasoning_saves_host_effort_without_a_run(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock], argument: str
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    model = next(iter(agent.catalog.models))
    override_model(agent, model, meta=ModelMeta(description="Test", efforts=("high",)))
    await agent.deps.conversations.set_effort(conversation, "high")
    result = await deliver(agent, context, "reasoning", arguments=argument)
    stored = await agent.deps.conversations.get(conversation.id)
    assert stored.effort == (argument or None if argument != "invalid" else "high")
    assert isinstance(result, CommandError if argument == "invalid" else CommandResult)
    assert not FakeCodex.turn_calls
    assert not FakeCodex.thread_calls
    assert not await stored.runs


@pytest.mark.parametrize(
    ("argument", "mode", "effort"),
    [
        ("", "plan", "high"),
        ("on", "plan", "high"),
        ("off", "default", "high"),
        ("on", "plan", None),
    ],
)
async def test_plan_uses_native_preset_preserving_model_and_effort(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    argument: str,
    mode: str,
    effort: str | None,
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    model = next(iter(agent.catalog.models))
    agent.config.effort = CodexReasoningEffort.xhigh
    override_model(agent, model, meta=ModelMeta(description="Test", efforts=("high",)))
    await agent.deps.conversations.set_effort(conversation, effort)
    await agent.deps.conversations.set_external_id(conversation, "existing")
    conversation = await agent.deps.conversations.get(conversation.id)
    context = replace(context, conversation=conversation)
    FakeCodex.loaded_threads.add("existing")
    request = await request_for(agent, context)
    assert isinstance(request, AsyncMock)
    request.reset_mock()
    async with invocation_for(
        agent,
        conversation_address=context.address,
        thread_id=conversation.thread_id,
        model=model,
        conversation_id=conversation.id,
        owner_id=context.user_id,
    ) as prepared:
        agent.ink.thread_bindings["existing"] = codex_ink.ThreadBinding(
            conversation.id,
            environment_dir=prepared.habitat.environment.get(
                "OCTOMATE_ENVIRONMENTS_DIR"
            ),
            cwd=str(prepared.cwd),
            additional_dirs=tuple(map(str, prepared.writable_dirs)),
            developer_instructions=prepared.habitat.environment_instruction,
        )
        events = [
            event
            async for event in agent.execute_command(
                replace(context, model=model),
                CommandIntent(command_id="builtin:plan", arguments=argument),
                invocation=prepared,
            )
        ]
    assert isinstance(events[0], CommandResult)
    assert [call.args[0] for call in request.await_args_list] == [
        "config/read",
        "thread/settings/update",
    ]
    request.assert_awaited_with(
        "thread/settings/update",
        {
            "threadId": "existing",
            "collaborationMode": {
                "mode": mode,
                "settings": {
                    "model": "test-model",
                    "reasoning_effort": effort,
                    "developer_instructions": None,
                },
            },
        },
        response_model=ThreadSettingsUpdateResponse,
    )
    assert not FakeCodex.turn_calls
    stored = await agent.deps.conversations.get(conversation.id)
    assert stored.effort == effort
    assert stored.permission_mode is None
    assert not await stored.runs


@pytest.mark.parametrize("command", ["plan", "mcp", "compact"])
async def test_native_controls_are_disabled_without_a_saved_runtime_thread(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock], command: str
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    intent = CommandIntent(command_id=f"builtin:{command}")
    async with agent.deps.commands.validate(
        agent, context, intent, delivery_id="unbound"
    ) as outcome:
        assert isinstance(outcome, CommandError)
        assert outcome.status == "unavailable"
    assert (
        await agent.deps.threads.find_message(
            conversation.thread_id, "unbound", "inbound"
        )
        is None
    )
    assert not FakeCodex.thread_calls
    assert not FakeCodex.turn_calls


async def test_control_uses_and_persists_the_replacement_thread(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    await agent.deps.conversations.set_external_id(conversation, "source")
    conversation = await agent.deps.conversations.get(conversation.id)
    context = replace(
        context, conversation=conversation, model=next(iter(agent.catalog.models))
    )
    monkeypatch.setattr(
        agent.ink,
        "open_thread",
        AsyncMock(return_value=(FakeThread("forked"), FakeThread("forked"))),
    )
    plan = AsyncMock()
    monkeypatch.setattr(agent.ink, "set_plan_mode", plan)
    async with invocation_for(
        agent,
        conversation_address=context.address,
        thread_id=conversation.thread_id,
        conversation_id=conversation.id,
    ) as prepared:
        [result] = [
            event
            async for event in agent.execute_command(
                context, CommandIntent(command_id="builtin:plan"), invocation=prepared
            )
        ]
    assert isinstance(result, CommandResult)
    plan.assert_awaited_once()
    assert plan.call_args.args[0] == "forked"
    stored = await agent.deps.conversations.get(conversation.id)
    assert stored.external_id == "forked"


@pytest.mark.parametrize("command", ["plan", "mcp", "compact"])
@pytest.mark.parametrize("binding", ["missing", "foreign", "unloaded"])
async def test_native_controls_resume_saved_threads_without_an_agent_run(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    binding: str,
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    await agent.deps.conversations.set_external_id(conversation, "existing")
    conversation = await agent.deps.conversations.get(conversation.id)
    context = replace(context, conversation=conversation)
    if binding == "foreign":
        FakeCodex.loaded_threads.add("existing")
        agent.ink.thread_bindings["existing"] = codex_ink.ThreadBinding(uuid7())
    elif binding == "unloaded":
        agent.ink.thread_bindings["existing"] = codex_ink.ThreadBinding(conversation.id)
    handle = AsyncMock(spec=AsyncTurnHandle)
    handle.run.return_value = await _collect_async_turn_result(
        FakeTurn().stream(), turn_id="turn-1"
    )
    monkeypatch.setattr(agent.ink, "start_command", AsyncMock(return_value=handle))
    monkeypatch.setattr(agent.ink, "mcp_status", AsyncMock(return_value="MCP ready"))

    catalog = await agent.discover_commands(context)
    descriptor = next(item for item in catalog.descriptors if item.name == command)
    assert descriptor.unavailable_reason is None
    assert not FakeCodex.read_calls
    assert not FakeCodex.thread_calls
    intent = CommandIntent(command_id=descriptor.id)
    async with agent.deps.commands.validate(
        agent, context, intent, delivery_id="resumed-control"
    ) as validated:
        assert isinstance(validated, tuple)
        async with agent.deps.commands.execute(
            agent, intent, validated, delivery_id="resumed-control"
        ) as outcome:
            assert isinstance(outcome, CommandResult)
    [resumed] = FakeCodex.thread_calls
    assert resumed.kind == "resume"
    assert resumed.thread_id == "existing"
    assert resumed.cwd == str(context.cwd)
    assert resumed.model == "test-model"
    assert resumed.approval_mode == ApprovalMode.auto_review
    assert resumed.sandbox == Sandbox.workspace_write
    applied = agent.ink.thread_bindings["existing"]
    assert applied.conversation_id == conversation.id
    assert applied.mcp_identity is None
    assert applied.environment_dir is not None
    assert not FakeCodex.turn_calls
    stored = await agent.deps.conversations.get(conversation.id)
    assert stored.external_id == "existing"
    assert not await stored.runs
    receipt = await agent.deps.threads.find_message(
        conversation.thread_id, "resumed-control", "inbound"
    )
    assert isinstance(receipt, ThreadCommand)
    assert receipt.outcome == outcome


@pytest.mark.parametrize("completed_at", [None, 1784196000])
@pytest.mark.parametrize("content_available", [False, True])
async def test_compact_command_persists_completed_items_without_creating_a_run(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
    completed_at: int | None,
    content_available: bool,
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    await agent.deps.conversations.set_external_id(conversation, "existing")
    conversation = await agent.deps.conversations.get(conversation.id)
    context = replace(context, conversation=conversation)
    runtime_config = FakeCodex.last_config
    if content_available:
        monkeypatch.setattr(
            agent.ink,
            "compaction_messages",
            AsyncMock(
                return_value=[
                    StoredModelRequest(
                        parts=[UserPromptPart("Recovered Codex summary")]
                    )
                ]
            ),
        )
    reset_fake_codex(text_script("", thread_id="existing"))
    terminal = FakeCodex.script[-1].payload
    assert isinstance(terminal, TurnCompletedNotification)
    terminal.turn.completed_at = completed_at
    checkpoint = Notification(
        method="item/completed",
        payload=ItemCompletedNotification.model_validate(
            {
                "threadId": "existing",
                "turnId": "turn-1",
                "completedAtMs": 1784196000000,
                "item": {"type": "contextCompaction", "id": "manual-compaction"},
            }
        ),
    )
    FakeCodex.script[:0] = [checkpoint, checkpoint]
    handle = AsyncMock(spec=AsyncTurnHandle)
    handle.run.return_value = await _collect_async_turn_result(
        FakeTurn().stream(), turn_id="turn-1"
    )
    monkeypatch.setattr(agent.ink, "start_command", AsyncMock(return_value=handle))
    async with invocation_for(
        agent,
        conversation_address=context.address,
        thread_id=conversation.thread_id,
        conversation_id=conversation.id,
    ) as prepared:
        [outcome] = [
            event
            async for event in agent.execute_command(
                context,
                CommandIntent(command_id="builtin:compact"),
                invocation=prepared,
            )
        ]
    assert isinstance(outcome, CommandResult)
    async with async_session() as session:
        rows = await session.list(
            Compaction, options=[selectinload(Compaction["messages"])]
        )
    assert len(rows) == 1
    compaction = rows[0]
    assert type(compaction) is Compaction
    assert compaction.conversation_id == conversation.id
    assert compaction.native_session_id == "existing"
    assert compaction.native_compaction_id == "manual-compaction"
    assert compaction.trigger == "manual"
    assert compaction.happened_at == (
        datetime.fromtimestamp(completed_at, UTC) if completed_at is not None else None
    )
    assert [message.message_text for message in compaction.messages] == (
        ["Recovered Codex summary"] if content_available else []
    )
    assert not (await agent.deps.conversations.get(conversation.id)).runs
    assert runtime_config is not None
    assert "features.hooks=false" in runtime_config.config_overrides


@pytest.mark.parametrize("completed", [False, True])
@pytest.mark.parametrize("failed", [False, True])
async def test_automatic_compactions_persist_independently_of_the_run_outcome(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    completed: bool,
    failed: bool,
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    script = (
        failed_script("model failed", thread_id="thread-new")
        if failed
        else text_script("answer", thread_id="thread-new")
    )
    checkpoint = Notification(
        method="item/completed" if completed else "item/started",
        payload=(
            ItemCompletedNotification if completed else ItemStartedNotification
        ).model_validate(
            {
                "threadId": "thread-new",
                "turnId": "turn-1",
                "completedAtMs": 1784196000000,
                "startedAtMs": 1784195999000,
                "item": {"type": "contextCompaction", "id": "auto-compaction"},
            }
        ),
    )
    reset_fake_codex([checkpoint, checkpoint, *script])
    if failed:
        with pytest.raises(AgentRunError, match="model failed"):
            async with invocation_for(
                agent, conversation_address=KEY, thread_id=conversation.thread_id
            ) as invocation:
                await agent.run(
                    "ask",
                    conversation_address=KEY,
                    invocation=invocation,
                )
    else:
        async with invocation_for(
            agent, conversation_address=KEY, thread_id=conversation.thread_id
        ) as invocation:
            await agent.run(
                "ask",
                conversation_address=KEY,
                invocation=invocation,
            )
    async with async_session() as session:
        rows = await session.list(
            Compaction, options=[selectinload(Compaction["messages"])]
        )
    assert len(rows) == int(completed)
    if completed:
        assert rows[0].native_session_id == "thread-new"
        assert rows[0].native_compaction_id == "auto-compaction"
        assert rows[0].trigger == "auto"
        assert rows[0].happened_at == datetime.fromtimestamp(1784196000, UTC)
        assert not rows[0].messages
    stored = await agent.deps.conversations.get(conversation.id)
    assert len(stored.runs) == 1
    assert [
        message.message_text
        for message in (await a_conversation_manager().history(stored.id))
    ] == (["ask", "model failed"] if failed else ["ask", "answer"])


@pytest.mark.parametrize("failed", [False, True])
async def test_compaction_content_flushed_at_turn_end_enriches_the_same_record(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
    failed: bool,
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    summary = StoredModelRequest(parts=[UserPromptPart("Late compaction summary")])
    read = AsyncMock(side_effect=[[], [summary]])
    monkeypatch.setattr(agent.ink, "compaction_messages", read)
    completed = Notification(
        method="item/completed",
        payload=ItemCompletedNotification.model_validate(
            {
                "threadId": "thread-new",
                "turnId": "turn-1",
                "completedAtMs": 1784196000000,
                "item": {"type": "contextCompaction", "id": "completed-compaction"},
            }
        ),
    )
    terminal = (
        failed_script("model failed", thread_id="thread-new")
        if failed
        else text_script("answer", thread_id="thread-new")
    )
    reset_fake_codex([completed, *terminal])
    if failed:
        with pytest.raises(AgentRunError, match="model failed"):
            async with invocation_for(
                agent, conversation_address=KEY, thread_id=conversation.thread_id
            ) as invocation:
                await agent.run(
                    "ask",
                    conversation_address=KEY,
                    invocation=invocation,
                )
    else:
        async with invocation_for(
            agent, conversation_address=KEY, thread_id=conversation.thread_id
        ) as invocation:
            await agent.run(
                "ask",
                conversation_address=KEY,
                invocation=invocation,
            )
    async with async_session() as session:
        [stored] = await session.list(
            Compaction, options=[selectinload(Compaction["messages"])]
        )
    assert [message.id for message in stored.messages] == [summary.id]
    assert stored.happened_at == datetime.fromtimestamp(1784196000, UTC)
    assert read.await_count == 2


@pytest.mark.parametrize("failed", [False, True])
async def test_mcp_inspection_is_thread_scoped_and_reads_all_pages(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    failed: bool,
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    await agent.deps.conversations.set_external_id(conversation, "existing")
    conversation = await agent.deps.conversations.get(conversation.id)
    context = replace(context, conversation=conversation)
    FakeCodex.loaded_threads.add("existing")
    request = await request_for(agent, context)
    assert isinstance(request, AsyncMock)
    request.reset_mock()
    request.side_effect = [
        ConfigReadResponse.model_validate(
            {
                "config": {
                    "permissions": {"octomate-workspace": codex_ink.WORKSPACE_PROFILE}
                },
                "origins": {},
            }
        ),
        ListMcpServerStatusResponse.model_validate(
            {
                "data": [
                    {
                        "name": "gateway",
                        "authStatus": "bearerToken",
                        "tools": {},
                        "resources": [],
                        "resourceTemplates": [],
                        "runtimeStatus": "failed" if failed else None,
                        "toolsError": "MCP HTTP redirect to a different origin is not allowed"
                        if failed
                        else None,
                    }
                ],
                "nextCursor": "page-2",
            }
        ),
        ListMcpServerStatusResponse(data=[]),
    ]
    async with invocation_for(
        agent,
        conversation_address=context.address,
        thread_id=conversation.thread_id,
        conversation_id=conversation.id,
        owner_id=context.user_id,
    ) as prepared:
        agent.ink.thread_bindings["existing"] = codex_ink.ThreadBinding(
            conversation.id,
            environment_dir=prepared.habitat.environment.get(
                "OCTOMATE_ENVIRONMENTS_DIR"
            ),
            cwd=str(prepared.cwd),
            additional_dirs=tuple(map(str, prepared.writable_dirs)),
            developer_instructions=prepared.habitat.environment_instruction,
        )
        events = [
            event
            async for event in agent.execute_command(
                context,
                CommandIntent(command_id="builtin:mcp"),
                invocation=prepared,
            )
        ]
    assert isinstance(events[0], CommandResult)
    assert "gateway: 0 tools" in events[0].model_dump_json()
    if failed:
        assert "state failed" in events[0].model_dump_json()
        assert "redirect to a different origin" in events[0].model_dump_json()
    assert [call.args[1] for call in request.await_args_list] == [
        {"cwd": str(prepared.cwd), "includeLayers": False},
        {"threadId": "existing", "cursor": None},
        {"threadId": "existing", "cursor": "page-2"},
    ]
    assert not FakeCodex.turn_calls


async def test_init_streams_and_records_one_real_run(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    async with invocation_for(
        agent,
        conversation_address=context.address,
        thread_id=conversation.thread_id,
        conversation_id=conversation.id,
        owner_id=context.user_id,
    ) as prepared:
        events = [
            event
            async for event in agent.execute_command(
                context,
                CommandIntent(command_id="builtin:init"),
                invocation=prepared,
            )
        ]
    assert isinstance(events[-1], AgentRunResultEvent)
    [call] = FakeCodex.turn_calls
    assert isinstance(call.prompt, str)
    assert "AGENTS.md" in call.prompt
    stored = await agent.deps.conversations.get(conversation.id)
    assert len(await stored.runs) == 1


@pytest.mark.parametrize("command", ["status", "mcp", "plan", "init", "compact"])
async def test_builtin_arguments_are_rejected_without_native_effects(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock], command: str
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    await agent.deps.conversations.set_external_id(conversation, "existing")
    conversation = await agent.deps.conversations.get(conversation.id)
    context = replace(context, conversation=conversation)
    agent.ink.thread_bindings["existing"] = codex_ink.ThreadBinding(conversation.id)
    request = await request_for(agent, context)
    assert isinstance(request, AsyncMock)
    request.reset_mock()
    events = [
        event
        async for event in agent.execute_command(
            context,
            CommandIntent(command_id=f"builtin:{command}", arguments="unexpected"),
            invocation=None,
        )
    ]
    assert isinstance(events[0], CommandError)
    assert events[0].status == "unsupported"
    request.assert_not_awaited()
    assert not FakeCodex.turn_calls


@pytest.mark.parametrize("status", ["completed", "failed", "interrupted"])
async def test_compact_waits_and_records_only_a_command_receipt(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    await agent.deps.conversations.set_external_id(conversation, "existing")
    conversation = await agent.deps.conversations.get(conversation.id)
    context = replace(context, conversation=conversation)
    agent.ink.thread_bindings["existing"] = codex_ink.ThreadBinding(conversation.id)
    entered, finish = asyncio.Event(), asyncio.Event()
    reset_fake_codex(failed_script("Compaction failed", thread_id="existing"))
    terminal = FakeCodex.script[0].payload
    assert isinstance(terminal, TurnCompletedNotification)
    terminal.turn.status = TurnStatus(status)
    if status != "failed":
        terminal.turn.error = None

    async def compact() -> TurnResult:
        entered.set()
        await finish.wait()
        return await _collect_async_turn_result(FakeTurn().stream(), turn_id="turn-1")

    handle = AsyncMock(spec=AsyncTurnHandle)
    handle.run.side_effect = compact
    start = AsyncMock(return_value=handle)
    monkeypatch.setattr(agent.ink, "start_command", start)

    async def execute() -> CommandResult | CommandError:
        intent = CommandIntent(command_id="builtin:compact")
        async with AsyncExitStack() as stack:
            validated = await stack.enter_async_context(
                agent.deps.commands.validate(
                    agent,
                    context,
                    intent,
                    delivery_id="compact-1",
                )
            )
            assert isinstance(validated, tuple)
            outcome = await stack.enter_async_context(
                agent.deps.commands.execute(
                    agent,
                    intent,
                    validated,
                    delivery_id="compact-1",
                )
            )
            assert isinstance(outcome, CommandResult | CommandError)
            return outcome

    async with asyncio.TaskGroup() as tasks:
        task = tasks.create_task(execute())
        await entered.wait()
        assert not task.done()
        receipt = await agent.deps.threads.find_message(
            conversation.thread_id, "compact-1", "inbound"
        )
        assert isinstance(receipt, ThreadCommand)
        assert receipt.outcome is None
        finish.set()
    outcome = task.result()
    assert outcome.status == ("completed" if status == "completed" else "failed")
    start.assert_awaited_once_with("existing")
    stored = await agent.deps.conversations.get(conversation.id)
    assert not await stored.runs
    assert not FakeCodex.turn_calls
    receipt = await agent.deps.threads.find_message(
        conversation.thread_id, "compact-1", "inbound"
    )
    assert isinstance(receipt, ThreadCommand)
    assert receipt.outcome == outcome
    async with async_session() as session:
        assert await session.count(Compaction) == 0


@pytest.mark.parametrize("branch", ["", "main"])
async def test_review_streams_native_review_text_and_records_a_real_run(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
    branch: str,
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    script = text_script("No issues found", thread_id="thread-new")
    script[1] = Notification(
        method="item/completed",
        payload=ItemCompletedNotification.model_validate(
            {
                "item": {
                    "id": "review-1",
                    "type": "exitedReviewMode",
                    "review": "No issues found",
                },
                "threadId": "thread-new",
                "turnId": "turn-1",
                "completedAtMs": 1,
            }
        ),
    )
    reset_fake_codex(script[1:])
    start = AsyncMock(return_value=FakeTurn())
    monkeypatch.setattr(agent.ink, "start_command", start)
    model = next(iter(agent.catalog.models))
    override_model(
        agent, model, meta=ModelMeta(description="Review", efforts=("medium",))
    )
    context = replace(context, model=model)
    await agent.deps.conversations.set_effort(conversation, "medium")
    async with invocation_for(
        agent,
        conversation_address=context.address,
        thread_id=conversation.thread_id,
        conversation_id=conversation.id,
        model=context.model,
        owner_id=context.user_id,
    ) as prepared:
        events = [
            event
            async for event in agent.execute_command(
                context,
                CommandIntent(command_id="builtin:review", arguments=branch),
                invocation=prepared,
            )
        ]
    assert isinstance(events[-1], AgentRunResultEvent)
    assert events[-1].result.output == "No issues found"
    start.assert_awaited_once()
    native_thread, target = start.call_args.args
    assert native_thread == "thread-new"
    assert isinstance(target, ReviewTarget)
    assert target.model_dump() == (
        {"type": "baseBranch", "branch": branch}
        if branch
        else {"type": "uncommittedChanges"}
    )
    assert not FakeCodex.turn_calls
    stored = await agent.deps.conversations.get(conversation.id)
    [run] = await stored.runs
    assert run.native_session_id == "thread-new"
    assert run.native_turn_id == "turn-1"
    assert run.name == "review"
    request = await request_for(agent, context)
    assert isinstance(request, AsyncMock)
    settings = next(
        call.args[1]
        for call in request.await_args_list
        if call.args[0] == "thread/settings/update"
    )
    assert settings["effort"] == "medium"
    assert settings["model"] == model.partition(":")[2]
    assert settings["approvalsReviewer"] == "auto_review"
    assert settings["permissions"] == "octomate-workspace"
    assert "sandboxPolicy" not in settings


@pytest.mark.parametrize("argument", ["--unknown", "main extra"])
async def test_review_rejects_invalid_targets_before_starting_a_run(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock], argument: str
) -> None:
    agent, context, _ = execution
    events = [
        event
        async for event in agent.execute_command(
            context,
            CommandIntent(command_id="builtin:review", arguments=argument),
            invocation=None,
        )
    ]
    assert isinstance(events[0], CommandError)
    assert events[0].status == "unsupported"
    assert not FakeCodex.thread_calls


async def test_steer_targets_only_the_running_invocation(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    image = BinaryContent(data=b"image", media_type="image/png")
    finish = asyncio.Event()

    async def stream(turn: FakeTurn) -> AsyncIterator[Notification]:
        yield turn_started(turn)
        await finish.wait()
        for index, text in enumerate(("initial", "adjust", "look")):
            content = [{"type": "text", "text": text}]
            if text == "look":
                content.append({"type": "image", "url": image.data_uri})
            yield Notification(
                method="item/completed",
                payload=ItemCompletedNotification(
                    completed_at_ms=index,
                    item=ThreadItem.model_validate(
                        {
                            "type": "userMessage",
                            "id": f"user-{index}",
                            "content": content,
                        }
                    ),
                    thread_id="thread-new",
                    turn_id=turn.id,
                ),
            )
        for event in FakeCodex.script:
            yield event

    monkeypatch.setattr(FakeTurn, "stream", stream)
    async with (
        invocation_for(
            agent,
            conversation_address=context.address,
            conversation=conversation,
            thread_id=conversation.thread_id,
            owner_id=context.user_id,
        ) as invocation,
        agent.run_stream_events(
            "initial", conversation_address=context.address, invocation=invocation
        ) as events,
    ):
        try:
            assert isinstance(await anext(events), RunReadyEvent)
            other = replace(invocation, id=uuid7())
            assert await agent.steer(other, "wrong run") is False
            assert await agent.steer(invocation, "adjust") is True
            assert await agent.steer(invocation, ["look", image]) is True
        finally:
            finish.set()
        async for _ in events:
            pass
        assert await agent.steer(invocation, "too late") is False

    [turn] = FakeCodex.turns
    assert [call.args[0] for call in turn.steer.await_args_list] == [
        "adjust",
        [TextInput("look"), ImageInput(image.data_uri)],
    ]
    [run] = (await agent.deps.conversations.get(conversation.id)).runs
    assert run.native_turn_id == turn.id
    messages = await agent.deps.conversations.history(conversation.id)
    assert [message.message_text for message in messages] == [
        "initial",
        "adjust",
        "look",
        "reviewed",
    ]
    assert [
        (message.metadata or {})["native_item_ids"] for message in messages[:3]
    ] == [["user-0"], ["user-1"], ["user-2"]]
    [part] = messages[2].parts
    assert isinstance(part, UserPromptPart)
    assert not isinstance(part.content, str)
    text, stored_image = part.content
    assert text == "look"
    assert isinstance(stored_image, BinaryContent)
    assert stored_image.media_type == image.media_type
    assert stored_image.data == image.data


@pytest.mark.parametrize("target", ["thread", "invocation"])
async def test_signal_interrupts_the_native_turn(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
    target: Literal["thread", "invocation"],
) -> None:
    agent, context, _ = execution
    ready, stopped = asyncio.Event(), asyncio.Event()

    async def stream(turn: FakeTurn) -> AsyncIterator[Notification]:
        yield turn_started(turn)
        yield FakeCodex.script[0]
        ready.set()
        await stopped.wait()
        for notification in FakeCodex.script[1:]:
            yield notification

    async def interrupt(turn: FakeTurn) -> None:
        turn.interrupted = True
        stopped.set()

    monkeypatch.setattr(FakeTurn, "stream", stream)
    monkeypatch.setattr(FakeTurn, "interrupt", interrupt)
    catalog = await agent.discover_commands(context)
    descriptor = next(
        item for item in catalog.descriptors if item.id.startswith("skill:")
    )
    await interrupt_and_wait(
        agent,
        CommandSignal(context, CommandIntent(command_id=descriptor.id), "interrupt"),
        ready,
        target=target,
    )
    assert FakeCodex.turns[0].interrupted
    assert not agent.live_turns
    assert not agent.run_tasks
    assert not agent.deferrals.contexts
    assert context.conversation is not None
    saved = await agent.deps.conversations.get(context.conversation.id)
    assert len(saved.runs) == 1
    assert saved.runs[0].messages
    external_id = saved.external_id
    await kick_and_wait(
        agent.octomate,
        CommandSignal(
            replace(context, conversation=saved),
            CommandIntent(command_id=descriptor.id),
            "resume",
        ),
    )
    resumed = await agent.deps.conversations.get(saved.id)
    assert len(resumed.runs) == 2
    assert resumed.external_id == external_id


@pytest.mark.parametrize("boundary", ["thread", "turn"])
async def test_stop_during_startup_settles_before_the_next_run(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
    boundary: Literal["thread", "turn"],
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    start_thread, start_turn = FakeCodex.thread_start, FakeCodex.start_turn
    ready = False
    stop = True

    async def thread_start(
        client: FakeCodex, params: ThreadStartParams
    ) -> SimpleNamespace:
        result = await start_thread(client, params)
        if stop and boundary == "thread":
            await invocation.interruption.request()
        return result

    async def turn_start(
        client: FakeCodex,
        thread_id: str,
        inputs: list[JsonObject],
        *,
        params: TurnStartParams,
        for_handle: bool,
    ) -> tuple[SimpleNamespace, FakeTurn]:
        result = await start_turn(
            client, thread_id, inputs, params=params, for_handle=for_handle
        )
        if stop and boundary == "turn":
            await invocation.interruption.request()
        return result

    async def stream(turn: FakeTurn) -> AsyncIterator[Notification]:
        nonlocal ready
        assert not turn.interrupted
        ready = True
        yield turn_started(turn)
        for event in FakeCodex.script:
            yield event

    async def interrupt(turn: FakeTurn) -> None:
        if not ready:
            raise InvalidRequestError(-32600, "no active turn to interrupt")
        turn.interrupted = True

    monkeypatch.setattr(FakeCodex, "thread_start", thread_start)
    monkeypatch.setattr(FakeCodex, "start_turn", turn_start)
    monkeypatch.setattr(FakeTurn, "stream", stream)
    monkeypatch.setattr(FakeTurn, "interrupt", interrupt)
    async with invocation_for(
        agent,
        conversation_address=context.address,
        conversation=conversation,
        thread_id=conversation.thread_id,
        owner_id=context.user_id,
    ) as invocation:
        async with agent.run_stream_events(
            "review", conversation_address=context.address, invocation=invocation
        ) as output:
            if boundary == "turn":
                assert isinstance(await anext(output), RunReadyEvent)
            with pytest.raises(RunInterrupted):
                async for _ in output:
                    pass
        assert invocation.interruption.handler is None
    assert len(FakeCodex.turns) == (0 if boundary == "thread" else 1)
    assert all(turn.interrupted for turn in FakeCodex.turns)
    assert not agent.live_turns
    assert not agent.deferrals.contexts
    stop = False
    saved = await agent.deps.conversations.get(conversation.id)
    external_id = saved.external_id
    async with invocation_for(
        agent,
        conversation_address=context.address,
        conversation=saved,
        thread_id=saved.thread_id,
        owner_id=context.user_id,
    ) as invocation:
        result = await agent.run(
            "continue", conversation_address=context.address, invocation=invocation
        )
    resumed = await agent.deps.conversations.get(saved.id)
    assert result.output == "reviewed"
    assert len(resumed.runs) == (1 if boundary == "thread" else 2)
    assert resumed.external_id == external_id
    assert not FakeCodex.turns[-1].interrupted


@pytest.mark.parametrize("boundary", ["rpc", "completed"])
async def test_stop_at_completion_consumes_the_terminal_notification(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
    boundary: Literal["rpc", "completed"],
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    terminal_consumed = False
    sync_session_name = agent.sync_session_name
    interrupt = AsyncMock(
        side_effect=InvalidRequestError(-32600, "no active turn to interrupt")
    )

    async def stream(turn: FakeTurn) -> AsyncIterator[Notification]:
        nonlocal terminal_consumed
        if boundary == "rpc":
            await invocation.interruption.request()
        yield turn_started(turn)
        for event in FakeCodex.script:
            yield event
        terminal_consumed = True

    async def sync_name(
        conversation: Conversation,
        thread: AsyncThread,
        naming_task: asyncio.Task[str] | None,
    ) -> None:
        if boundary == "completed":
            assert invocation.id not in agent.live_turns
            await invocation.interruption.request()
        await sync_session_name(conversation, thread, naming_task)

    monkeypatch.setattr(FakeTurn, "stream", stream)
    monkeypatch.setattr(FakeTurn, "interrupt", interrupt)
    monkeypatch.setattr(agent, "sync_session_name", sync_name)
    async with invocation_for(
        agent,
        conversation_address=context.address,
        conversation=conversation,
        thread_id=conversation.thread_id,
        owner_id=context.user_id,
    ) as invocation:
        with pytest.raises(RunInterrupted):
            await agent.run(
                "review", conversation_address=context.address, invocation=invocation
            )
        assert invocation.interruption.handler is None
    assert terminal_consumed
    assert interrupt.await_count == (1 if boundary == "rpc" else 0)
    saved = await agent.deps.conversations.get(conversation.id)
    assert len(saved.runs) == 1
    assert saved.runs[0].messages


@pytest.mark.parametrize(
    ("code", "message"),
    [
        (-32600, "thread runtime is no longer accepting interrupts"),
        (-32602, "no active turn to interrupt"),
    ],
)
async def test_unrelated_interrupt_errors_still_propagate(
    execution: tuple[CodexTentacle, CommandContext, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    message: str,
) -> None:
    agent, context, _ = execution
    conversation = context.conversation
    assert conversation is not None
    error = InvalidRequestError(code, message)

    async def stream(turn: FakeTurn) -> AsyncIterator[Notification]:
        await invocation.interruption.request()
        yield turn_started(turn)

    monkeypatch.setattr(FakeTurn, "stream", stream)
    monkeypatch.setattr(FakeTurn, "interrupt", AsyncMock(side_effect=error))
    async with invocation_for(
        agent,
        conversation_address=context.address,
        conversation=conversation,
        thread_id=conversation.thread_id,
        owner_id=context.user_id,
    ) as invocation:
        with pytest.raises(InvalidRequestError) as raised:
            await agent.run(
                "review", conversation_address=context.address, invocation=invocation
            )
        assert raised.value is error
        assert invocation.interruption.handler is None
