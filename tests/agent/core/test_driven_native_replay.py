"""A native resume retains new turns without copying already driven work."""

import json
from pathlib import Path
from typing import Literal

import pytest
from anyio.abc import ObjectSendStream
from octomate_protocol.stream import (
    StreamEof,
    StreamFinalize,
    StreamHello,
    StreamLine,
    StreamWelcome,
)
from pydantic_ai.messages import (
    EnqueuedMessagesEvent,
    ModelRequest,
    ModelResponse,
    TextPart,
    UserPromptPart,
)
from pydantic_ai.usage import RequestUsage
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.websockets import WebSocketDisconnect

from octomate import Octomate
from octomate.database import async_session
from octomate.events import (
    ReflexAsleepEvent,
    RunEndedEvent,
    RunResultEvent,
    RunStartedEvent,
)
from octomate.nerve import Impulse, ThreadTopic
from octomate.schemas.conversation import Conversation
from octomate.schemas.runs import AgentRun, ExternalAgentRun
from octomate.schemas.thread import Kick, MessageBinding, ThreadKey, ThreadMessage
from octomate.schemas.user import UserProfile
from tentacles.claude.hooks import ClaudeHookInput
from tentacles.claude.ingest import ClaudeHookIngest
from tentacles.claude.tailer import ClaudeTranscriptTailer
from tentacles.codex.hooks import CodexHookInput
from tentacles.codex.ingest import CodexHookIngest
from tentacles.codex.tailer import CodexTranscriptTailer
from tentacles.deepseek.tailer import DeepseekEventTailer
from tentacles.deepseek.wire import HistoryEntry
from tests.agent.claude import test_stream as claude
from tests.agent.claude.test_tailer import (
    assistant_record,
    prompt_record,
    tool_result_record,
)
from tests.agent.codex import test_stream as codex
from tests.agent.deepseek import test_stream as deepseek
from tests.agent.deepseek.test_native_ingest import turn_events
from tests.support.managers import a_thread
from tests.support.nerve import held, publish_transcript

SESSION_ID = "sess-tail"
SENDER = UserProfile(channel_user_id="lu", name="lu")
Runtime = Literal["claude", "codex", "deepseek"]


@pytest.mark.parametrize(
    ("runtime", "terminal", "outcome"),
    [
        ("codex", "task_complete", "completed"),
        ("codex", "turn_aborted", "cancelled"),
        ("claude", "stop", "completed"),
        ("claude", "interrupt", "cancelled"),
        ("deepseek", "completed", "completed"),
        ("deepseek", "interrupted", "cancelled"),
        ("deepseek", "error", "failed"),
    ],
)
async def test_only_the_new_turn_in_a_driven_session_wakes_a_native_reflex(
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    runtime: Runtime,
    terminal: str,
    outcome: str,
) -> None:
    catchup_end = 0
    match runtime:
        case "codex":
            provider, path = codex, codex.CODEX_STREAM_PATH
            client, agent = codex.stream_client(storage=tmp_path)
            old_turn, new_turn = "turn-a", "turn-b"
            usage = codex.event(
                7,
                "token_count",
                info={"last_token_usage": {"input_tokens": 12, "output_tokens": 7}},
            )
            catchup_end = sum(len(codex.line_bytes(item)) for item in codex.TURN_A)
            frames = codex.frames(
                [
                    *codex.TURN_A,
                    *codex.TURN_B[:-1],
                    usage,
                    codex.event(8, terminal, turn_id=new_turn),
                ]
            )
        case "claude":
            provider, path = claude, claude.CLAUDE_STREAM_PATH
            client, agent = claude.stream_client()
            old_turn, new_turn = "p1", "p2"
            records = [
                prompt_record(old_turn, "first ask", 1),
                assistant_record("a1", 2, [{"type": "text", "text": "first answer"}]),
                claude.stop_summary_record("a1", 3),
            ]
            catchup_end = sum(len(claude.line_bytes(item)) for item in records)
            records.extend(
                [
                    prompt_record(new_turn, "second ask", 4),
                    assistant_record(
                        "a2", 5, [{"type": "text", "text": "second answer"}]
                    ),
                ]
            )
            if terminal == "interrupt":
                marker = tool_result_record(new_turn, "interrupt", 6)
                marker["message"] = {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "[Request interrupted by user]"}
                    ],
                }
                records.append(marker)
            else:
                records.append(claude.stop_summary_record("a2", 6))
            frames = claude.frames(records)
        case "deepseek":
            provider, path = deepseek, deepseek.DEEPSEEK_STREAM_PATH
            client, agent = deepseek.stream_client()
            old_turn, new_turn = f"{deepseek.SESSION_ID}:1", f"{deepseek.SESSION_ID}:2"
            records = [
                *turn_events(1, 0, "first ask", "first answer"),
                *turn_events(2, 4, "second ask", "second answer", reason=terminal),
            ]
            frames = [
                (None, seq, seq + 1, json.dumps({"event": record}))
                for seq, record in enumerate(records)
            ]

    host = agent.octomate
    key = ThreadKey.model_validate(provider.SESSION_ADDRESS)
    driven = await host.conversations.ensure(
        await a_thread(), agent_tentacle_id=agent.id
    )
    original = await host.conversations.record_agent_run(
        driven,
        run_id="driven-run",
        messages=[
            ModelRequest(parts=[UserPromptPart(content="first ask")]),
            ModelResponse(
                parts=[TextPart(content="first answer")],
                usage=RequestUsage(input_tokens=31, output_tokens=9),
            ),
        ],
        external_id=key.chat_id,
        native_turn_id=old_turn,
    )
    assert original is not None

    with client:
        assert client.portal is not None
        with (
            client.portal.wrap_async_context_manager(
                host.nerves.events.subscribe(ThreadTopic(key))
            ) as live,
            client.websocket_connect(path, headers=provider.AUTH) as socket,
        ):
            hello = StreamHello.model_validate_json(provider.hello_json())
            hello.catchup_end = catchup_end
            socket.send_text(hello.model_dump_json())
            welcome = StreamWelcome.model_validate_json(socket.receive_text())
            for _, start, end_offset, line in frames:
                socket.send_text(
                    StreamLine(
                        conversation_id=welcome.conversation_id,
                        start=start,
                        end=end_offset,
                        line=line,
                    ).model_dump_json()
                )
            if runtime == "codex":
                if terminal == "turn_aborted":
                    StreamFinalize.model_validate_json(socket.receive_text())
                codex.upload_transcript(
                    socket,
                    welcome.conversation_id,
                    b"".join(f"{line}\n".encode() for _, _, _, line in frames),
                )
            socket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect) as closed:
                socket.receive_text()
            assert closed.value.code == 1000, closed.value.reason
            events = [item.event for item in held(live)]

    [start_event] = [event for event in events if isinstance(event, RunStartedEvent)]
    [queued] = [event for event in events if isinstance(event, EnqueuedMessagesEvent)]
    [result] = [event for event in events if isinstance(event, RunResultEvent)]
    [ended] = [event for event in events if isinstance(event, RunEndedEvent)]
    [asleep] = [event for event in events if isinstance(event, ReflexAsleepEvent)]
    assert start_event.external
    assert ended.external
    assert result.output == "second answer"
    assert ended.outcome == asleep.outcome == outcome
    assert key not in host.active_reflexes

    async with async_session() as session:
        assert await session.count(AgentRun) == 2
        stored = await session.get(AgentRun, original.id)
        assert stored is not None
        assert [message.id for message in stored.messages] == [
            message.id for message in original.messages
        ]
        request, response = stored.messages
        assert request.message_text == "first ask"
        assert response.message_text == "first answer"
        assert isinstance(response, ModelResponse)
        assert response.usage == RequestUsage(input_tokens=31, output_tokens=9)

        [native] = await session.list(ExternalAgentRun, limit=None)
        expected_native_id = (
            f"{key.chat_id}:{new_turn}" if runtime == "codex" else new_turn
        )
        assert native.id == expected_native_id
        assert native.native_turn_id == new_turn
        assert native.conversation_id == welcome.conversation_id
        prompt, reply, *rest = native.messages
        assert [message.message_text for message in rest] == (
            ["[Request interrupted by user]"] if terminal == "interrupt" else []
        )
        assert prompt.message_text == "second ask"
        assert reply.message_text == result.output
        assert isinstance(reply, ModelResponse)
        tokens_in, tokens_out = (10, 5) if runtime == "deepseek" else (12, 7)
        assert reply.usage.input_tokens == result.usage.input_tokens == tokens_in
        assert reply.usage.output_tokens == result.usage.output_tokens == tokens_out

        [kick] = await session.list(Kick, limit=None)
        assert kick.outcome == outcome
        bindings = await session.list(MessageBinding, limit=None)
        assert (
            await session.count(ThreadMessage) == len(bindings) == len(native.messages)
        )
        assert {binding.run_id for binding in bindings} == {native.id}
        rows = {
            binding.model_message_id: binding.thread_message_id for binding in bindings
        }
        assert rows.keys() == {message.id for message in native.messages}
        assert str(rows[prompt.id]) == queued.enqueue_id
        assert rows[reply.id] == ended.thread_message_id


@pytest.mark.parametrize("runtime", ["claude", "codex", "deepseek"])
@pytest.mark.parametrize("restart", [False, True])
async def test_replayed_driven_turn_is_skipped_and_new_native_turn_is_kept(
    in_memory_engine: AsyncEngine,
    runtime: Runtime,
    restart: bool,
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    octomate = Octomate()
    agent_tentacle_id = f"custom-{runtime}"
    old_turn = f"{SESSION_ID}:1" if runtime == "deepseek" else "p1"
    match runtime:
        case "deepseek":
            new_turn = f"{SESSION_ID}:2"
        case "codex":
            new_turn = f"{SESSION_ID}:p2"
        case "claude":
            new_turn = "p2"
    driven = await octomate.conversations.ensure(
        await a_thread(), agent_tentacle_id=f"custom-{runtime}"
    )
    await octomate.conversations.record_agent_run(
        driven,
        run_id="driven-run",
        messages=[
            ModelRequest(parts=[UserPromptPart(content="same prompt")]),
            ModelResponse(parts=[TextPart(content="same answer")]),
        ],
        external_id=SESSION_ID,
        native_turn_id=old_turn,
    )
    if restart:
        octomate = Octomate()

    if runtime == "claude":
        tailer = ClaudeTranscriptTailer(
            agent_tentacle_id=f"custom-{runtime}",
            conversations=octomate.conversations,
            files=octomate.files,
            threads=octomate.threads,
            users=octomate.users,
        )
        ingest = ClaudeHookIngest(
            tailer,
            conversations=octomate.conversations,
            threads=octomate.threads,
        )
        await ingest.handle(
            ClaudeHookInput(
                hook_event_name="UserPromptSubmit",
                session_id=SESSION_ID,
                prompt_id=old_turn,
                prompt="same prompt",
            ),
        )
    elif runtime == "codex":
        codex_tailer = CodexTranscriptTailer(
            agent_tentacle_id=f"custom-{runtime}",
            conversations=octomate.conversations,
            files=octomate.files,
            threads=octomate.threads,
            users=octomate.users,
        )
        codex_ingest = CodexHookIngest(
            codex_tailer,
            conversations=octomate.conversations,
            threads=octomate.threads,
        )
        await codex_ingest.handle(
            CodexHookInput(
                hook_event_name="UserPromptSubmit",
                session_id=SESSION_ID,
                turn_id=old_turn,
                prompt="same prompt",
            ),
        )

    async with async_session() as session:
        assert await session.count(ThreadMessage) == 0

    for turn in (1, 2):
        if runtime == "claude":
            records = [
                record
                for replay_turn in range(1, turn + 1)
                for record in (
                    prompt_record(f"p{replay_turn}", "same prompt", replay_turn * 2),
                    assistant_record(
                        f"a{replay_turn}",
                        replay_turn * 2 + 1,
                        [{"type": "text", "text": "same answer"}],
                    ),
                )
            ]
            tailer = ClaudeTranscriptTailer(
                agent_tentacle_id=f"custom-{runtime}",
                conversations=octomate.conversations,
                files=octomate.files,
                threads=octomate.threads,
                users=octomate.users,
            )
            state, offsets = await tailer.attach_remote(
                SESSION_ID,
                Path("/client/session.jsonl"),
                SENDER,
                address=ThreadKey(
                    channel_tentacle_id=agent_tentacle_id,
                    chat_type="thread",
                    chat_id=SESSION_ID,
                ).address(SENDER.channel_user_id),
                impulses=tail_impulses,
            )
            assert state.conversation is not None
            assert offsets == {state.conversation.id: 0}
            offset = 0
            for record in records:
                line = json.dumps(record)
                end = offset + len(line.encode()) + 1
                await publish_transcript(
                    state, tailer.feed_remote(state, None, line, offset, end)
                )
                offset = end
            await tailer.finish_remote(state)
        elif runtime == "codex":
            codex_tailer = CodexTranscriptTailer(
                agent_tentacle_id=f"custom-{runtime}",
                conversations=octomate.conversations,
                files=octomate.files,
                threads=octomate.threads,
                users=octomate.users,
            )
            codex_state, offsets = await codex_tailer.attach_remote(
                SESSION_ID,
                Path("/client/rollout.jsonl"),
                SENDER,
                ThreadKey(
                    channel_tentacle_id=agent_tentacle_id,
                    chat_type="thread",
                    chat_id=SESSION_ID,
                ).address(SENDER.channel_user_id),
                tail_impulses,
            )
            assert codex_state.conversation is not None
            assert offsets == {codex_state.conversation.id: 0}
            offset = 0
            payloads: list[dict[str, str]] = [
                payload
                for replay_turn in range(1, turn + 1)
                for payload in (
                    {"type": "task_started", "turn_id": f"p{replay_turn}"},
                    {"type": "user_message", "message": "same prompt"},
                    {
                        "type": "task_complete",
                        "turn_id": f"p{replay_turn}",
                        "last_agent_message": "same answer",
                    },
                )
            ]
            for payload in payloads:
                line = json.dumps(
                    {
                        "timestamp": "2026-09-24T12:00:00Z",
                        "type": "event_msg",
                        "payload": payload,
                    }
                )
                end = offset + len(line.encode()) + 1
                await publish_transcript(
                    codex_state,
                    codex_tailer.feed_remote(codex_state, None, line, offset, end),
                )
                offset = end
            codex_tailer.detach_remote(codex_state)
        else:
            deepseek_tailer = DeepseekEventTailer(
                agent_tentacle_id=f"custom-{runtime}",
                conversations=octomate.conversations,
                files=octomate.files,
                threads=octomate.threads,
                users=octomate.users,
            )
            deepseek_state, offsets = await deepseek_tailer.attach_remote(
                SESSION_ID,
                Path("/client/session.jsonl"),
                "",
                SENDER,
                address=ThreadKey(
                    channel_tentacle_id=agent_tentacle_id,
                    chat_type="thread",
                    chat_id=SESSION_ID,
                ).address(SENDER.channel_user_id),
                impulses=tail_impulses,
            )
            assert deepseek_state.conversation is not None
            assert offsets == {deepseek_state.conversation.id: 0}
            events = [
                event
                for replay_turn in range(1, turn + 1)
                for event in turn_events(
                    replay_turn, (replay_turn - 1) * 4, "same prompt", "same answer"
                )
            ]
            for event in events:
                await publish_transcript(
                    deepseek_state,
                    deepseek_tailer.feed_remote(
                        deepseek_state, HistoryEntry.model_validate({"event": event})
                    ),
                )
            deepseek_tailer.detach_remote(deepseek_state)

        async with async_session() as session:
            runs = await session.list(AgentRun, limit=None, order_bys=[])
            assert {run.id for run in runs} == (
                {"driven-run"} if turn == 1 else {"driven-run", new_turn}
            )
            stored = await session.get(AgentRun, "driven-run")
            assert stored is not None
            assert stored.conversation_id == driven.id
            assert not isinstance(stored, ExternalAgentRun)
            assert len(stored.messages) == 2
            external_runs = [run for run in runs if isinstance(run, ExternalAgentRun)]
            assert len(external_runs) == turn - 1
            assert all(run.end_offset is not None for run in external_runs)
            assert all(run.name == agent_tentacle_id for run in external_runs)
            for run in external_runs:
                owner = await session.get(Conversation, run.conversation_id)
                assert owner is not None
                assert owner.agent_tentacle_id == f"custom-{runtime}"
                thread = await octomate.threads.get(
                    ThreadKey(
                        channel_tentacle_id=agent_tentacle_id,
                        chat_type="thread",
                        chat_id=SESSION_ID,
                    )
                )
                assert thread is not None
                assert thread.id == owner.thread_id
                assert thread.kind == "native_thread"
            assert await session.count(ThreadMessage) == (turn - 1) * 2
        octomate = Octomate()


@pytest.mark.parametrize(
    ("agent_id", "session_id", "turn_id", "matches"),
    [
        ("custom-claude", SESSION_ID, "p1", True),
        ("custom-codex", SESSION_ID, "p1", False),
        ("another-claude", SESSION_ID, "p1", False),
        ("custom-claude", "other-session", "p1", False),
        ("custom-claude", SESSION_ID, "other-turn", False),
    ],
)
async def test_driven_identity_matches_only_its_agent_session_and_turn(
    in_memory_engine: AsyncEngine,
    agent_id: str,
    session_id: str,
    turn_id: str,
    matches: bool,
) -> None:
    octomate = Octomate()
    driven = await octomate.conversations.ensure(
        await a_thread(), agent_tentacle_id="custom-claude"
    )
    await octomate.conversations.record_agent_run(
        driven,
        run_id="driven-run",
        messages=[ModelRequest(parts=[UserPromptPart(content="same prompt")])],
        external_id=SESSION_ID,
        native_turn_id="p1",
    )
    found = await octomate.conversations.driven_run(agent_id, session_id, turn_id)
    assert (found.id if found is not None else None) == (
        "driven-run" if matches else None
    )
