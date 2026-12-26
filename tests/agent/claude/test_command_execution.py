"""Native command results captured from SDK 0.2.152 / CLI 2.1.259.

The fixture uses a temporary cwd and CLAUDE_CONFIG_DIR, strict MCP config, and a
loopback fake Anthropic endpoint. Direct commands used safe mode. The skill
capture disabled safe mode to load .claude/commands/fixture-review.md with the
instruction "Respond with Fixture reviewed. The requested target is: $ARGUMENTS".
Only relevant wire fields are retained; paths and UUIDs are sanitized.
No real provider or application database was used.
"""

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock, MagicMock

import pytest
from arcanus.materia.sqlalchemy import selectinload
from claude_agent_sdk import ClaudeAgentOptions, HookContext, project_key_for_directory
from claude_agent_sdk._internal.message_parser import parse_message
from claude_agent_sdk.types import Message, ResultMessage, SystemMessage
from pydantic import TypeAdapter
from pydantic_ai import AgentRunResultEvent
from pydantic_ai.messages import (
    ModelRequest,
    PartDeltaEvent,
    TextPartDelta,
    UserPromptPart,
)
from pydantic_ai.workspaces import CommandResult as WorkspaceCommandResult
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import ChannelConfig
from octomate.config.agents import ClaudeCodeConfig
from octomate.database import async_session
from octomate.events import RunActivityChangedEvent, RunReadyEvent
from octomate.habitat.reh.client import RpcValue
from octomate.habitat.sbx import SbxHabitat
from octomate.schemas.commands import (
    CommandContext,
    CommandError,
    CommandIntent,
    CommandResult,
)
from octomate.schemas.compactions import Compaction
from octomate.schemas.events import MessageEvent
from octomate.schemas.segments import TextSegment
from octomate.schemas.thread import ThreadCommand
from octomate.schemas.user import UserProfile
from octomate.signals import CommandSignal
from octomate.types.json import JsonObject
from tentacles.claude import ClaudeTentacle
from tentacles.claude import ink as claude_ink
from tentacles.claude.adapter import ClaudeRunAccumulator
from tests.agent.claude.test_driven_transcript import a_driven_turn
from tests.agent.claude.test_tailer import prompt_record
from tests.agent.claude.test_tentacle import KEY
from tests.support.channels import FakeChannelTentacle
from tests.support.invocations import invocation_for, prepare_mounts
from tests.support.nerve import interrupt_and_wait, kick_and_wait
from tests.support.users import a_user

json_object_adapter = TypeAdapter[JsonObject](JsonObject)


@pytest.fixture
def fixture() -> JsonObject:
    return json_object_adapter.validate_json(
        (Path(__file__).parent / "fixtures/claude_command_results.json").read_text()
    )


@pytest.fixture
def streams(fixture: JsonObject) -> dict[str, list[JsonObject]]:
    return TypeAdapter(dict[str, list[JsonObject]]).validate_python(fixture["streams"])


async def native_messages(messages: list[JsonObject]) -> AsyncGenerator[Message]:
    for raw in messages:
        message = parse_message(raw)
        assert message is not None
        yield message


@pytest.mark.parametrize("command", [False, True])
@pytest.mark.parametrize("anchor", ["messages", "segment", "missing", "partial"])
async def test_driven_compaction_reads_its_summary_from_sdk_history(
    execution: tuple[
        ClaudeTentacle, CommandContext, AsyncMock, list[ClaudeAgentOptions]
    ],
    streams: dict[str, list[JsonObject]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    command: bool,
    anchor: str,
) -> None:
    agent, context, client, _ = execution
    conversation = context.conversation
    assert conversation is not None
    native_session_id = str(uuid7())
    boundary_id, summary_id, retained_id = (str(uuid7()) for _ in range(3))
    metadata: JsonObject = {"trigger": "manual" if command else "auto"}
    if anchor in {"messages", "partial"}:
        metadata["preserved_messages"] = {
            "anchor_uuid": summary_id,
            "uuids": [retained_id],
        }
    if anchor in {"segment", "partial"}:
        metadata["preserved_segment"] = {"anchor_uuid": summary_id}
    if anchor == "partial":
        metadata["preserved_messages"] = {}
    boundary: JsonObject = {
        "type": "system",
        "subtype": "compact_boundary",
        "uuid": boundary_id,
        "session_id": native_session_id,
        "compact_metadata": metadata,
    }
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    cwd = agent.workspaces.host_storage.temporary(conversation.thread_id).path
    project = tmp_path / "projects" / project_key_for_directory(str(cwd))
    project.mkdir(parents=True)
    entries: list[JsonObject] = [
        {
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": boundary_id,
            "parentUuid": None,
        },
        {
            "type": "user",
            "uuid": summary_id,
            "parentUuid": boundary_id,
            "sessionId": native_session_id,
            "isCompactSummary": True,
            "message": {"role": "user", "content": "Authoritative SDK summary"},
        },
        {
            "type": "user",
            "uuid": retained_id,
            "parentUuid": summary_id,
            "sessionId": native_session_id,
            "message": {"role": "user", "content": "Retained original"},
        },
    ]
    (project / f"{native_session_id}.jsonl").write_text(
        "\n".join(json.dumps(entry) for entry in entries) + "\n"
    )
    script = [
        entry
        for entry in streams["compact" if command else "skill"]
        if entry.get("subtype") != "compact_boundary"
    ]
    script.insert(1, boundary)
    script[-1]["session_id"] = native_session_id
    client.receive_response.side_effect = lambda: native_messages(script)
    if command:
        async with invocation_for(
            agent,
            conversation_address=context.address,
            thread_id=conversation.thread_id,
            conversation_id=conversation.id,
        ) as prepared:
            async for _ in agent.execute_command(
                context, CommandIntent(command_id="compact"), invocation=prepared
            ):
                pass
    else:
        async with invocation_for(
            agent,
            conversation_address=context.address,
            thread_id=conversation.thread_id,
            conversation_id=conversation.id,
        ) as invocation:
            await agent.run(
                "continue",
                conversation_address=context.address,
                invocation=invocation,
            )
    async with async_session() as session:
        [stored] = await session.list(
            Compaction, options=[selectinload(Compaction["messages"])]
        )
    assert stored.native_compaction_id == boundary_id
    expected = [] if anchor == "missing" else ["Authoritative SDK summary"]
    assert [message.message_text for message in stored.messages] == expected
    if stored.messages:
        assert stored.messages[0].run_id is None
    assert all(
        message.message_text != "Retained original" for message in stored.messages
    )


@pytest.mark.parametrize("finish", ["success", "stream_error", "no_file"])
async def test_managed_compactions_read_the_summaries_collected_at_stream_exit(
    in_memory_engine: AsyncEngine,
    streams: dict[str, list[JsonObject]],
    monkeypatch: pytest.MonkeyPatch,
    finish: str,
) -> None:
    monkeypatch.setattr(
        SbxHabitat,
        "run",
        AsyncMock(
            return_value=WorkspaceCommandResult(stdout="", stderr="", exit_code=0)
        ),
    )
    session_id = str(uuid7())
    summaries = {str(uuid7()): str(uuid7()) for _ in range(2)}
    records: list[JsonObject] = []
    script: list[JsonObject] = []
    for index, (boundary, summary) in enumerate(summaries.items()):
        metadata: JsonObject = {"trigger": "auto"}
        if index == 0:
            metadata["preserved_segment"] = {"anchor_uuid": summary}
        script.append(
            {
                "type": "system",
                "subtype": "compact_boundary",
                "session_id": session_id,
                "uuid": boundary,
                "compact_metadata": metadata,
            }
        )
        row = prompt_record("compact", f"Guest summary {index}", index)
        row.update(
            sessionId=session_id,
            parentUuid=boundary,
            uuid=summary,
            isCompactSummary=True,
        )
        unrelated: JsonObject = {
            **row,
            "message": {"role": "user", "content": "Unrelated"},
        }
        if index == 0:
            records.append({**unrelated, "uuid": str(uuid7())})
        records.extend(
            [
                {**unrelated, "sessionId": str(uuid7())},
                {**unrelated, "parentUuid": str(uuid7())},
                {**unrelated, "isCompactSummary": False},
                {**unrelated, "isSidechain": True},
                row,
            ]
        )
    async with a_driven_turn() as (_, app, conversation, owner):
        agent = app.agents["claude"]
        assert isinstance(agent, ClaudeTentacle)
        finish_turn = asyncio.Event()

        async def stream(options: ClaudeAgentOptions) -> AsyncGenerator[Message]:
            assert options.hooks is not None
            await options.hooks["SubagentStop"][0].hooks[0](
                {
                    "hook_event_name": "SubagentStop",
                    "agent_id": "compact",
                    "agent_type": "",
                    "session_id": session_id,
                    "cwd": "/repo",
                    "transcript_path": "main",
                    "agent_transcript_path": "compact",
                    "stop_hook_active": False,
                },
                None,
                HookContext(signal=None),
            )
            async for message in native_messages(script):
                yield message
            await finish_turn.wait()
            if finish != "stream_error":
                async for message in native_messages(
                    [{**entry, "session_id": session_id} for entry in streams["skill"]]
                ):
                    yield message
            if finish == "stream_error":
                raise RuntimeError("Stream failed after compaction")

        data = "".join(json.dumps(row) + "\n" for row in records).encode()

        async def rpc(channel: str, method: str, args: list[RpcValue]) -> RpcValue:
            assert channel == "remoteFilesystem"
            assert finish_turn.is_set()
            if finish == "no_file" or method == "readdir":
                raise FileNotFoundError
            match method:
                case "stat" | "realpath":
                    resource = args[0]
                    assert isinstance(resource, dict)
                    path = resource["path"]
                    assert isinstance(path, str)
                    if method == "realpath":
                        return path
                    return {
                        "type": 1 if path.endswith(".jsonl") else 2,
                        "size": len(data),
                        "mtime": 0,
                        "ctime": 0,
                    }
                case "open":
                    return 1
                case "read":
                    return [data, len(data)]
                case "close":
                    return None
                case _:
                    raise AssertionError(method)

        connection = AsyncMock(max_message_bytes=1024 * 1024)
        connection.call.side_effect = rpc
        monkeypatch.setattr(SbxHabitat, "rpc", AsyncMock(return_value=connection))
        monkeypatch.setattr(SbxHabitat, "prepare", prepare_mounts)
        monkeypatch.setattr(SbxHabitat, "stop", AsyncMock())
        monkeypatch.setattr(
            agent.ink, "stream", lambda prompt, *, options, **kwargs: stream(options)
        )
        host_history = MagicMock(side_effect=AssertionError("Guest read host history"))
        monkeypatch.setattr(claude_ink, "get_session_messages", host_history)
        async with (
            invocation_for(
                agent,
                conversation_address=KEY,
                thread_id=conversation.thread_id,
                conversation=conversation,
                owner_id=owner.id,
            ) as invocation,
            agent.run_stream_events(
                "continue", conversation_address=KEY, invocation=invocation
            ) as events,
        ):
            for _ in summaries:
                assert isinstance(await anext(events), RunActivityChangedEvent)
            before = await app.conversations.native_compactions(
                conversation, session_id
            )
            assert {row.native_compaction_id for row in before} == summaries.keys()
            assert all(not row.messages for row in before)
            finish_turn.set()
            if finish == "stream_error":
                with pytest.raises(
                    RuntimeError, match="Stream failed after compaction"
                ):
                    await anext(events)
            else:
                async for _ in events:
                    pass
        host_history.assert_not_called()
        rows = await app.conversations.native_compactions(conversation, session_id)
        assert {row.native_compaction_id for row in rows} == summaries.keys()
        for index, row in enumerate(sorted(rows)):
            if finish == "no_file":
                assert not row.messages
                continue
            [message] = row.messages
            assert message.message_text == f"Guest summary {index}"
            assert row.native_compaction_id is not None
            assert message.metadata == {
                "native_item_ids": [summaries[row.native_compaction_id]]
            }
            assert message.run_id is None


async def paused_native_messages(
    messages: list[JsonObject], release: asyncio.Event
) -> AsyncGenerator[Message]:
    """Keep the SDK client active until the test permits the result to arrive."""
    async for message in native_messages(messages):
        if isinstance(message, ResultMessage):
            await release.wait()
        yield message


@pytest.fixture
async def execution(
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
    fixture: JsonObject,
) -> AsyncGenerator[
    tuple[ClaudeTentacle, CommandContext, AsyncMock, list[ClaudeAgentOptions]]
]:
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.receive_response = MagicMock()
    info = fixture["initialize"]
    assert isinstance(info, dict)
    client.get_server_info.return_value = {**info, "current_permission_mode": "default"}
    captured_options: list[ClaudeAgentOptions] = []

    def create(options: ClaudeAgentOptions) -> AsyncMock:
        captured_options.append(options)
        return client

    monkeypatch.setattr(claude_ink, "ClaudeSDKClient", MagicMock(side_effect=create))
    app = Octomate()
    app.connect(
        FakeChannelTentacle(
            octomate=app, config=ChannelConfig(type="fake", agents=["claude"])
        )
    )
    agent = app.connect(
        ClaudeTentacle(
            app,
            auth=app.auth,
            config=ClaudeCodeConfig(),
            commands=app.commands,
            projects=app.projects,
            threads=app.threads,
            files=app.files,
            conversations=app.conversations,
            deferred_actions=app.deferred_actions,
            workspaces=app.workspaces,
            users=app.users,
            bearers=app.bearers,
            mcp=app.mcp,
        )
    )
    await agent.discover_models()
    app.invocations.register(agent)
    client.reset_mock()
    captured_options.clear()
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
            model=agent.resolve_model(),
            permission_mode=agent.default_permission_mode,
        )
        try:
            yield agent, context, client, captured_options
        finally:
            await app.commands.close()


@pytest.mark.parametrize(
    ("command", "script"),
    [
        ("context", "context"),
        ("clear", "clear"),
        ("compact", "compact_empty"),
        ("compact", "compact"),
    ],
)
async def test_direct_commands_persist_receipts_and_native_session_without_model_runs(
    execution: tuple[
        ClaudeTentacle, CommandContext, AsyncMock, list[ClaudeAgentOptions]
    ],
    streams: dict[str, list[JsonObject]],
    command: str,
    script: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    build_result = MagicMock(side_effect=AssertionError("Direct output is not a run"))
    monkeypatch.setattr(ClaudeRunAccumulator, "build_result", build_result)
    agent, context, client, options = execution
    conversation = context.conversation
    assert conversation is not None
    # An existing history must survive clear/compact; the runtime owns its context.
    await agent.conversations.record_agent_run(
        conversation,
        run_id="previous",
        messages=[ModelRequest(parts=[UserPromptPart(content="Earlier work")])],
        external_id="previous-session",
    )
    await agent.conversations.set_external_id(conversation, "previous-session")
    conversation = await agent.conversations.get(conversation.id)
    context = replace(context, conversation=conversation)
    client.receive_response.side_effect = lambda: native_messages(streams[script])
    intent = CommandIntent(command_id=command)
    async with AsyncExitStack() as stack:
        validated = await stack.enter_async_context(
            agent.commands.validate(agent, context, intent, delivery_id="direct")
        )
        assert isinstance(validated, tuple)
        outcome = await stack.enter_async_context(
            agent.commands.execute(
                agent, context, intent, validated, delivery_id="direct"
            )
        )
        assert isinstance(outcome, CommandResult)
    expected = streams[script][-1]["result"]
    assert [
        segment.data["text"]
        for segment in outcome.segments
        if isinstance(segment, TextSegment)
    ] == ([expected] if expected else [])
    client.query.assert_awaited_once_with(f"/{command}")
    assert options[-1].resume == "previous-session"
    assert options[-1].cwd == str(context.cwd)
    stored = await agent.conversations.get(conversation.id)
    assert stored.external_id == streams[script][-1]["session_id"]
    assert len(await stored.runs) == 1
    async with async_session() as session:
        compactions = await session.list(Compaction)
    assert len(compactions) == (1 if script == "compact" else 0)
    if compactions:
        assert compactions[0].conversation_id == conversation.id
        assert compactions[0].trigger == "manual"
    receipt = await agent.threads.find_message(
        conversation.thread_id, "direct", "inbound"
    )
    assert isinstance(receipt, ThreadCommand)
    assert receipt.outcome == outcome
    assert agent.driven_sessions == {}
    assert client.__aenter__.await_count == client.__aexit__.await_count
    build_result.assert_not_called()


@pytest.mark.parametrize("command", [False, True])
@pytest.mark.parametrize("interrupted", [False, True])
async def test_completed_compaction_survives_later_stream_failure(
    execution: tuple[
        ClaudeTentacle, CommandContext, AsyncMock, list[ClaudeAgentOptions]
    ],
    streams: dict[str, list[JsonObject]],
    command: bool,
    interrupted: bool,
) -> None:
    agent, context, client, _ = execution
    conversation = context.conversation
    assert conversation is not None
    script = streams["compact" if command else "skill"]
    if not command:
        script.insert(
            1,
            {
                "type": "system",
                "subtype": "compact_boundary",
                "uuid": str(uuid7()),
                "session_id": script[-1]["session_id"],
                "compact_metadata": {"trigger": "auto"},
            },
        )

    async def messages() -> AsyncGenerator[Message]:
        async for message in native_messages(script):
            yield message
            if (
                interrupted
                and isinstance(message, SystemMessage)
                and message.subtype == "compact_boundary"
            ):
                raise RuntimeError("Stream failed after compaction")

    async def execute() -> None:
        if command:
            async with invocation_for(
                agent,
                conversation_address=context.address,
                thread_id=conversation.thread_id,
                conversation_id=conversation.id,
            ) as prepared:
                async for _ in agent.execute_command(
                    context, CommandIntent(command_id="compact"), invocation=prepared
                ):
                    pass
            return
        async with invocation_for(
            agent,
            conversation_address=context.address,
            thread_id=conversation.thread_id,
            conversation_id=conversation.id,
        ) as invocation:
            await agent.run(
                "continue",
                conversation_address=context.address,
                invocation=invocation,
            )

    client.receive_response.side_effect = messages
    if interrupted:
        with pytest.raises(RuntimeError, match="Stream failed after compaction"):
            await execute()
    else:
        await execute()
    async with async_session() as session:
        [row] = await session.list(Compaction)
    assert row.trigger == ("manual" if command else "auto")
    assert row.conversation_id == conversation.id


@pytest.mark.parametrize("command", [False, True])
@pytest.mark.parametrize("saved", [False, True])
async def test_runs_apply_saved_effort(
    execution: tuple[
        ClaudeTentacle, CommandContext, AsyncMock, list[ClaudeAgentOptions]
    ],
    streams: dict[str, list[JsonObject]],
    command: bool,
    saved: bool,
) -> None:
    agent, context, client, options = execution
    conversation = context.conversation
    assert conversation is not None
    model = next(iter(agent.models))
    agent.routes = agent.build_routes()
    context = replace(context, model=model)
    await agent.conversations.set_effort(conversation, "max" if saved else None)
    client.receive_response.side_effect = lambda: native_messages(streams["skill"])
    if command:
        intent = CommandIntent(command_id="fixture-review")
        async with invocation_for(
            agent,
            conversation_address=context.address,
            thread_id=conversation.thread_id,
            conversation_id=conversation.id,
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
        ) as invocation:
            await agent.run(
                "review",
                conversation_address=context.address,
                invocation=invocation,
                model=model,
            )
    assert options[-1].effort == ("max" if saved else None)


@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("arguments", ["", '  "raw $HOME"\n--detail=✓  '])
async def test_model_command_preserves_arguments_context_stream_and_history(
    execution: tuple[
        ClaudeTentacle, CommandContext, AsyncMock, list[ClaudeAgentOptions]
    ],
    streams: dict[str, list[JsonObject]],
    resumed: bool,
    arguments: str,
) -> None:
    agent, context, client, options = execution
    conversation = context.conversation
    assert conversation is not None
    if resumed:
        await agent.conversations.set_external_id(conversation, "prior-session")
        conversation = await agent.conversations.get(conversation.id)
        context = replace(context, conversation=conversation)
    client.receive_response.side_effect = lambda: native_messages(streams["skill"])
    intent = CommandIntent(command_id="fixture-review", arguments=arguments)
    async with AsyncExitStack() as stack:
        validated = await stack.enter_async_context(
            agent.commands.validate(agent, context, intent, delivery_id="model")
        )
        assert isinstance(validated, tuple)
        stream = await stack.enter_async_context(
            agent.commands.execute(
                agent, context, intent, validated, delivery_id="model"
            )
        )
        assert isinstance(stream, AsyncGenerator)
        events = [event async for event in stream]
    assert isinstance(events[0], RunReadyEvent)
    assert sum(isinstance(event, RunReadyEvent) for event in events) == 1
    assert isinstance(events[-1], AgentRunResultEvent)
    assert events[-1].result.output == "Fixture reviewed."
    assert [
        e.delta.content_delta
        for e in events
        if isinstance(e, PartDeltaEvent) and isinstance(e.delta, TextPartDelta)
    ] == ["Fixture reviewed."]
    prompt = "/fixture-review" + (f" {arguments}" if arguments else "")
    client.query.assert_awaited_once_with(prompt)
    assert options[-1].resume == ("prior-session" if resumed else None)
    assert options[-1].cwd == str(context.cwd)
    assert options[-1].permission_mode == context.permission_mode
    assert options[-1].extra_args == {"thinking-display": "summarized"}
    client.get_server_info.assert_awaited_once_with()
    stored = await agent.conversations.get(conversation.id)
    [run] = await stored.runs
    assert run.native_session_id == streams["skill"][-1]["session_id"]
    assert any(
        isinstance(part, UserPromptPart) and part.content == prompt
        for message in await run.messages
        for part in message.parts
    )
    receipt = await agent.threads.find_message(
        conversation.thread_id, "model", "inbound"
    )
    assert isinstance(receipt, ThreadCommand)
    assert receipt.outcome == CommandResult()
    assert client.__aenter__.await_count == client.__aexit__.await_count


@pytest.mark.parametrize(
    "change",
    [
        "removed_before_discovery",
        "removed_before_query",
        "metadata_changed",
        "terminal_only",
    ],
)
async def test_unknown_or_changed_commands_never_reach_query(
    execution: tuple[
        ClaudeTentacle, CommandContext, AsyncMock, list[ClaudeAgentOptions]
    ],
    change: str,
) -> None:
    agent, context, client, _ = execution
    initial = TypeAdapter(JsonObject).validate_python(
        client.get_server_info.return_value
    )
    changed = {**initial, "commands": []}
    command_id = "context"
    if change == "removed_before_discovery":
        client.get_server_info.return_value = changed
        await agent.discover_models()
    elif change == "terminal_only":
        command_id = "theme"
    else:
        if change == "metadata_changed":
            changed["commands"] = [
                {"name": "context", "description": "Changed meaning"}
            ]
        client.get_server_info.return_value = changed
    intent = CommandIntent(command_id=command_id)
    async with AsyncExitStack() as stack:
        validated = await stack.enter_async_context(
            agent.commands.validate(agent, context, intent, delivery_id="stale")
        )
        if isinstance(validated, tuple):
            outcome = await stack.enter_async_context(
                agent.commands.execute(
                    agent, context, intent, validated, delivery_id="stale"
                )
            )
        else:
            outcome = validated
        assert isinstance(outcome, CommandError)
        assert outcome.status == (
            "unknown"
            if change in ("removed_before_discovery", "terminal_only")
            else "stale"
        )
    client.query.assert_not_awaited()
    assert agent.driven_sessions == {}
    assert client.__aenter__.await_count == client.__aexit__.await_count


@pytest.mark.parametrize("consume", [False, True])
async def test_abandoned_stream_closes_the_already_started_sdk_client(
    execution: tuple[
        ClaudeTentacle, CommandContext, AsyncMock, list[ClaudeAgentOptions]
    ],
    streams: dict[str, list[JsonObject]],
    consume: bool,
) -> None:
    agent, context, client, _ = execution
    client.receive_response.side_effect = lambda: native_messages(streams["skill"])
    intent = CommandIntent(command_id="fixture-review")
    async with AsyncExitStack() as stack:
        validated = await stack.enter_async_context(
            agent.commands.validate(agent, context, intent, delivery_id="abandoned")
        )
        assert isinstance(validated, tuple)
        stream = await stack.enter_async_context(
            agent.commands.execute(
                agent, context, intent, validated, delivery_id="abandoned"
            )
        )
        assert isinstance(stream, AsyncGenerator)
        if consume:
            await anext(stream)
    assert agent.driven_sessions == {}
    assert not agent.octomate.gateway.sessions
    assert client.__aenter__.await_count == client.__aexit__.await_count
    assert context.conversation is not None
    receipt = await agent.threads.find_message(
        context.conversation.thread_id, "abandoned", "inbound"
    )
    assert isinstance(receipt, ThreadCommand)
    assert isinstance(receipt.outcome, CommandError)


async def test_cancelling_before_first_model_event_closes_client(
    execution: tuple[
        ClaudeTentacle, CommandContext, AsyncMock, list[ClaudeAgentOptions]
    ],
) -> None:
    agent, context, client, _ = execution
    submitted = asyncio.Event()

    async def pending() -> AsyncGenerator[Message]:
        submitted.set()
        await asyncio.Event().wait()
        async for message in native_messages([]):
            yield message

    client.receive_response.side_effect = pending

    async def execute() -> None:
        intent = CommandIntent(command_id="context")
        async with AsyncExitStack() as stack:
            validated = await stack.enter_async_context(
                agent.commands.validate(agent, context, intent, delivery_id="cancelled")
            )
            assert isinstance(validated, tuple)
            await stack.enter_async_context(
                agent.commands.execute(
                    agent, context, intent, validated, delivery_id="cancelled"
                )
            )
            pytest.fail("The command should remain pending")

    task = asyncio.create_task(execute())
    await asyncio.wait_for(submitted.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert agent.driven_sessions == {}
    assert not agent.octomate.gateway.sessions
    assert client.__aenter__.await_count == client.__aexit__.await_count


@pytest.mark.parametrize("model_run", [False, True])
async def test_native_error_results_fail_receipts_and_keep_actual_model_history(
    execution: tuple[
        ClaudeTentacle, CommandContext, AsyncMock, list[ClaudeAgentOptions]
    ],
    streams: dict[str, list[JsonObject]],
    model_run: bool,
) -> None:
    agent, context, client, _ = execution
    messages = streams["skill" if model_run else "context"]
    messages[-1].update(
        is_error=True,
        subtype="error_max_turns",
        result=None,
        errors=["Turn limit reached"],
    )
    client.receive_response.side_effect = lambda: native_messages(messages)
    intent = CommandIntent(command_id="fixture-review" if model_run else "context")
    async with AsyncExitStack() as stack:
        validated = await stack.enter_async_context(
            agent.commands.validate(agent, context, intent, delivery_id="failed")
        )
        assert isinstance(validated, tuple)
        outcome = await stack.enter_async_context(
            agent.commands.execute(
                agent, context, intent, validated, delivery_id="failed"
            )
        )
        if model_run:
            assert isinstance(outcome, AsyncGenerator)
            with pytest.raises(RuntimeError, match="Turn limit reached"):
                _ = [event async for event in outcome]
        else:
            assert isinstance(outcome, CommandError)
            assert outcome.status == "failed"
    assert context.conversation is not None
    stored = await agent.conversations.get(context.conversation.id)
    assert len(await stored.runs) == int(model_run)
    receipt = await agent.threads.find_message(stored.thread_id, "failed", "inbound")
    assert isinstance(receipt, ThreadCommand)
    assert isinstance(receipt.outcome, CommandError)
    assert receipt.outcome.status == "failed"
    assert client.__aenter__.await_count == client.__aexit__.await_count


async def test_missing_terminal_result_never_reports_success(
    execution: tuple[
        ClaudeTentacle, CommandContext, AsyncMock, list[ClaudeAgentOptions]
    ],
    streams: dict[str, list[JsonObject]],
) -> None:
    agent, context, client, _ = execution
    client.receive_response.side_effect = lambda: native_messages(
        streams["context"][:-1]
    )
    intent = CommandIntent(command_id="context")
    async with AsyncExitStack() as stack:
        validated = await stack.enter_async_context(
            agent.commands.validate(agent, context, intent, delivery_id="incomplete")
        )
        assert isinstance(validated, tuple)
        outcome = await stack.enter_async_context(
            agent.commands.execute(
                agent, context, intent, validated, delivery_id="incomplete"
            )
        )
        assert isinstance(outcome, CommandError)
        assert outcome.status == "failed"
    assert client.__aenter__.await_count == client.__aexit__.await_count


@pytest.mark.parametrize("mode", ["plan", None])
async def test_permission_updates_reach_live_client_and_next_run(
    execution: tuple[
        ClaudeTentacle, CommandContext, AsyncMock, list[ClaudeAgentOptions]
    ],
    streams: dict[str, list[JsonObject]],
    mode: str | None,
) -> None:
    agent, context, client, options = execution
    conversation = context.conversation
    assert conversation is not None
    await agent.set_permission_mode(conversation, "acceptEdits")
    release = asyncio.Event()
    client.receive_response.side_effect = lambda: paused_native_messages(
        streams["skill"], release
    )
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
        await anext(events)
        assert conversation.id in agent.ink.live_clients
        selected = await agent.conversations.get(conversation.id, with_runs=False)
        await agent.set_permission_mode(selected, mode)
        client.set_permission_mode.assert_awaited_once_with(
            mode or agent.default_permission_mode
        )
        release.set()
        async for _ in events:
            pass
    assert not agent.ink.live_clients
    stored = await agent.conversations.get(conversation.id, with_runs=False)
    assert stored.permission_mode == mode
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
    assert options[-1].permission_mode == (mode or agent.default_permission_mode)


async def test_rejected_live_permission_update_does_not_save_the_selection(
    execution: tuple[
        ClaudeTentacle, CommandContext, AsyncMock, list[ClaudeAgentOptions]
    ],
    streams: dict[str, list[JsonObject]],
) -> None:
    agent, context, client, _ = execution
    conversation = context.conversation
    assert conversation is not None
    release = asyncio.Event()
    client.receive_response.side_effect = lambda: paused_native_messages(
        streams["skill"], release
    )
    client.set_permission_mode.side_effect = RuntimeError("runtime refused the switch")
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
        await anext(events)
        with pytest.raises(RuntimeError, match="runtime refused"):
            await agent.set_permission_mode(conversation, "plan")
        release.set()
        async for _ in events:
            pass
    stored = await agent.conversations.get(conversation.id, with_runs=False)
    assert stored.permission_mode is None


async def test_permission_selection_validates_owner_and_mode_before_runtime_access(
    execution: tuple[
        ClaudeTentacle, CommandContext, AsyncMock, list[ClaudeAgentOptions]
    ],
) -> None:
    agent, context, client, _ = execution
    conversation = context.conversation
    assert conversation is not None
    with pytest.raises(ValueError, match="not one of"):
        await agent.set_permission_mode(conversation, "unknown")
    foreign = await agent.conversations.ensure(
        conversation.thread_id, agent_tentacle_id="another"
    )
    with pytest.raises(ValueError, match="belongs to another agent"):
        await agent.set_permission_mode(foreign, "plan")
    client.set_permission_mode.assert_not_called()
    stored = await agent.conversations.get(conversation.id, with_runs=False)
    assert stored.permission_mode is None


@pytest.mark.parametrize("target", ["thread", "invocation"])
async def test_signal_interrupts_the_native_turn(
    execution: tuple[
        ClaudeTentacle, CommandContext, AsyncMock, list[ClaudeAgentOptions]
    ],
    streams: dict[str, list[JsonObject]],
    target: Literal["thread", "invocation"],
) -> None:
    agent, context, client, _ = execution
    ready, stopped = asyncio.Event(), asyncio.Event()
    client.interrupt.side_effect = stopped.set

    async def messages() -> AsyncGenerator[Message]:
        async for message in native_messages(streams["skill"]):
            if isinstance(message, ResultMessage):
                ready.set()
                await stopped.wait()
            yield message

    client.receive_response.side_effect = messages
    await interrupt_and_wait(
        agent,
        CommandSignal(context, CommandIntent(command_id="fixture-review"), "interrupt"),
        ready,
        target=target,
    )
    client.interrupt.assert_awaited_once()
    client.__aexit__.assert_awaited()
    assert not agent.ink.live_clients
    assert context.conversation is not None
    saved = await agent.conversations.get(context.conversation.id)
    assert len(saved.runs) == 1
    assert saved.runs[0].messages
    external_id = saved.external_id
    await kick_and_wait(
        agent.octomate,
        CommandSignal(
            replace(context, conversation=saved),
            CommandIntent(command_id="fixture-review"),
            "resume",
        ),
    )
    resumed = await agent.conversations.get(saved.id)
    assert len(resumed.runs) == 2
    assert resumed.external_id == external_id
