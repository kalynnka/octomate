"""Transcript ingest over the stream endpoint — the only assembler: raw framed
lines fed per file. The server owns every cursor — a connect is answered with where
each file resumes, computed from the committed runs — and a connection that drops
without `eof` leaves its open turns for the next connect to re-stream."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from anyio.abc import ObjectSendStream
from fastapi import FastAPI
from fastapi.testclient import TestClient
from octomate_cli.tentacles.claude import CLAUDE_HOOK_PATH, CLAUDE_STREAM_PATH
from octomate_protocol.stream import (
    STREAM_PROTOCOL,
    StreamEof,
    StreamFinalize,
    StreamHello,
    StreamLine,
    StreamOpenSubagent,
    StreamSubagentOpened,
    StreamWelcome,
    server_message_adapter,
)
from pydantic import SecretStr
from pydantic_ai.messages import ModelRequest, UserPromptPart
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect

from octomate import Octomate
from octomate.config import ClaudeCodeConfig, OctomateConfig
from octomate.database import async_session
from octomate.events import RunResultEvent, SubagentSettledEvent
from octomate.nerve import Impulse, ThreadTopic
from octomate.schemas.conversation import Conversation
from octomate.schemas.thread import Thread, ThreadKey
from octomate.schemas.user import UserProfile
from octomate.tentacles.claude import ClaudeTentacle
from octomate.tentacles.claude.tailer import ClaudeTranscriptTailer, TailState
from octomate.types.json import JsonObject
from tests.agent.claude.test_tailer import (
    AGENT_ID,
    SESSION_ADDRESS,
    SESSION_ID,
    SUB_TURN_ONE,
    SUB_TURN_TWO,
    TURN_ONE,
    TURN_TWO,
    agent_spawn_records,
    line_bytes,
    runs_of,
    stop_summary_record,
    sub_user_record,
    subagent_runs_of,
)
from tests.support.managers import a_thread
from tests.support.nerve import held, publish_transcript
from tests.support.users import a_api_key, a_user, auth_config

SENDER = UserProfile(channel_user_id="lu", name="lu")

SECRET = SecretStr("the-hook-secret")
AUTH = {"Authorization": f"Bearer {SECRET.get_secret_value()}"}
# The transcript in the *client's* namespace: a label the server records, never opens.
CLIENT_PATH = Path("/laptop/.claude/projects/-repo") / f"{SESSION_ID}.jsonl"

Frame = tuple[str | None, int, int, str]


@pytest.fixture(autouse=True)
async def db(in_memory_engine: AsyncEngine) -> None:
    return


def frames(
    records: list[JsonObject], *, agent_id: str | None = None, start: int = 0
) -> list[Frame]:
    """Frame records exactly as the client does: complete lines with the byte range
    each occupies in its own file, `end` past the framing newline."""
    framed: list[Frame] = []
    offset = start
    for record in records:
        raw = line_bytes(record)
        framed.append((agent_id, offset, offset + len(raw), raw[:-1].decode()))
        offset += len(raw)
    return framed


async def feed(
    tailer: ClaudeTranscriptTailer, state: TailState, framed: list[Frame]
) -> None:
    for agent_id, start, end, line in framed:
        await publish_transcript(
            state, tailer.feed_remote(state, agent_id, line, start, end)
        )


def remote_tailer() -> tuple[Octomate, ClaudeTranscriptTailer]:
    octomate = Octomate(config=OctomateConfig(auth=auth_config()))
    return octomate, ClaudeTranscriptTailer(
        octomate.conversations, octomate.threads, agent_tentacle_id="claude"
    )


async def test_remote_feed_assembles_the_same_runs_as_a_local_tail(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    octomate, tailer = remote_tailer()

    state, offsets = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )
    assert state.conversation is not None
    assert offsets == {state.conversation.id: 0}
    assert SESSION_ID in tailer.sessions  # so hooks route the drains here
    await feed(tailer, state, frames(TURN_ONE + TURN_TWO))
    await tailer.finish_remote(state)

    runs = await runs_of(octomate)
    assert [run.id for run in runs] == ["p1", "p2"]
    p1, p2 = runs
    # The client's offsets land as the runs' byte ranges: contiguous and gapless.
    assert p1.start_offset == 0
    assert p1.end_offset == p2.start_offset
    kinds = [type(message).__name__ for message in p1.messages]
    assert kinds == ["ModelRequest", "ModelResponse", "ModelRequest", "ModelResponse"]
    assert SESSION_ID not in tailer.sessions  # registry slot reclaimed


async def test_a_reconnect_is_told_to_resume_from_the_committed_runs(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    octomate, tailer = remote_tailer()

    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )
    await feed(tailer, state, frames(TURN_ONE))
    await tailer.finish_remote(state)
    (p1,) = await runs_of(octomate)

    state, offsets = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )
    assert state.conversation is not None
    assert offsets[state.conversation.id] == p1.end_offset
    await feed(tailer, state, frames(TURN_TWO, start=p1.end_offset or 0))
    await tailer.finish_remote(state)

    runs = await runs_of(octomate)
    assert [run.id for run in runs] == ["p1", "p2"]
    assert runs[1].start_offset == p1.end_offset  # no gap, no overlap


async def test_a_drop_without_eof_leaves_open_turns_for_the_next_connect(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    """Mid-turn bytes are never provably complete when the socket dies, so nothing
    commits — committing a partial turn would advance the resume mark past bytes no
    run covers, stranding the rest of the turn where no recovery could reach it."""
    octomate, tailer = remote_tailer()

    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )
    await feed(tailer, state, frames(TURN_ONE))  # open turn: no closing prompt yet
    tailer.detach_remote(state)

    assert await runs_of(octomate) == []
    state, offsets = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )
    assert state.conversation is not None
    assert offsets == {
        state.conversation.id: 0
    }  # nothing committed: re-stream from the top
    await feed(tailer, state, frames(TURN_ONE + TURN_TWO))
    await tailer.finish_remote(state)
    assert [run.id for run in await runs_of(octomate)] == ["p1", "p2"]


async def test_finalize_relays_through_stop_event_and_waits_for_the_drain(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    """`SessionEnd` reaches a remote session as its `stop_event` — the stream route
    sends the client `finalize` on it — and `finalize` returns once `finish_remote`
    has committed, not after its timeout."""
    octomate, tailer = remote_tailer()
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )
    await feed(tailer, state, frames(TURN_ONE))

    finalizing = asyncio.create_task(tailer.finalize(SESSION_ID))
    await asyncio.wait_for(state.stop_event.wait(), 2)
    # The route's reaction, compressed: the client drains (nothing new) and eofs.
    await tailer.finish_remote(state)
    await asyncio.wait_for(finalizing, 2)  # well under REMOTE_DRAIN_TIMEOUT

    assert [run.id for run in await runs_of(octomate)] == ["p1"]


async def test_a_stop_drains_the_remote_tail_and_commits_the_stopped_turn(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    """`Stop` reaches a remote session as a per-turn drain: `stop_turn` sets the
    `stop_event` the route's relay watches, and the `eof` answering the relayed
    `finalize` commits the stopped turn — the next prompt no longer gates it."""
    octomate, tailer = remote_tailer()
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )
    await feed(tailer, state, frames(TURN_ONE))  # open turn: no closing prompt yet

    await tailer.stop_turn(SESSION_ID, "p1")
    assert state.stop_event.is_set()  # what the route's finalize relay watches
    await tailer.finish_remote(state)  # the client's drain answered eof

    (p1,) = await runs_of(octomate)
    assert p1.id == "p1"
    assert p1.end_offset is not None
    assert SESSION_ID not in tailer.sessions  # the tail is done; slot reclaimed


async def test_a_prompt_queued_into_the_drain_stays_open_for_the_next_connect(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    """A queued message can land between `Stop` and the drain's `eof`, so its prompt
    line ships with the drain and opens the next turn mid-drain. Only the stopped
    turn may commit: a partial next turn committed here would hold its id against the
    complete version forever."""
    octomate, tailer = remote_tailer()
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )
    await feed(tailer, state, frames(TURN_ONE))
    await tailer.stop_turn(SESSION_ID, "p1")

    total = sum(len(line_bytes(record)) for record in TURN_ONE)
    await feed(tailer, state, frames(TURN_TWO[:1], start=total))  # p2's prompt line
    await tailer.finish_remote(state)

    (p1,) = await runs_of(octomate)  # p1 closed on its own boundary; p2 not committed
    assert p1.id == "p1"

    state, offsets = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )
    assert state.conversation is not None
    assert offsets[state.conversation.id] == p1.end_offset  # p2's line re-streams whole
    tailer.detach_remote(state)


async def test_subagent_lines_stream_into_child_runs(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    octomate, tailer = remote_tailer()
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )

    # The parent turn spawns the child (its tool-result names the agent id), then the
    # child's own file streams under its agent id.
    await feed(tailer, state, frames([TURN_ONE[0], *agent_spawn_records("p1", 2)]))
    await feed(tailer, state, frames(SUB_TURN_ONE, agent_id=AGENT_ID))
    await tailer.finish_remote(state)

    (child,) = await subagent_runs_of(octomate)
    assert child.id == f"{AGENT_ID}:p1"
    assert child.parent_run_id == "p1"
    assert child.parent_tool_call_id == f"toolu-agent-{AGENT_ID}"

    # A reconnect is told where the child's file resumes too.
    state, offsets = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )
    assert offsets[child.conversation_id] == child.end_offset
    tailer.detach_remote(state)


async def test_a_new_attach_replaces_a_lingering_registration(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    """A client that died without a close leaves its registration behind; the next
    connect replaces it, and the dead route's detach must not evict the
    replacement."""
    _, tailer = remote_tailer()
    stale, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )

    fresh, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses=tail_impulses
    )
    assert tailer.sessions[SESSION_ID] is fresh
    tailer.detach_remote(stale)
    assert tailer.sessions[SESSION_ID] is fresh
    tailer.detach_remote(fresh)
    assert SESSION_ID not in tailer.sessions


def stream_client() -> tuple[TestClient, ClaudeTentacle]:
    octomate = Octomate(config=OctomateConfig(auth=auth_config()))
    tentacle = octomate.connect(
        ClaudeTentacle(
            octomate,
            auth=octomate.auth,
            habitats=octomate.habitats["native"],
            config=ClaudeCodeConfig(),
            commands=octomate.commands,
            projects=octomate.projects,
            threads=octomate.threads,
            files=octomate.files,
            conversations=octomate.conversations,
            deferred_actions=octomate.deferred_actions,
            workspaces=octomate.workspaces,
            users=octomate.users,
            bearers=octomate.bearers,
            mcp=octomate.mcp,
        )
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        user = await a_user()
        await a_api_key(user, SECRET.get_secret_value())
        yield

    octomate.router.lifespan_context = lifespan
    return TestClient(octomate), tentacle


def hello_json(session_id: str = SESSION_ID, protocol: int = STREAM_PROTOCOL) -> str:
    return StreamHello(
        protocol=protocol,
        session_id=session_id,
        transcript_path=str(CLIENT_PATH),
        cwd="/repo",
    ).model_dump_json()


async def test_native_subagent_hooks_reach_the_thread_before_the_parent_ends() -> None:
    client, tentacle = stream_client()
    key = ThreadKey(
        channel_tentacle_id="claude", chat_type="thread", chat_id=SESSION_ID
    )
    async with tentacle.octomate.nerves.events.subscribe(ThreadTopic(key)) as live:
        with client:
            for event in ("SubagentStart", "SubagentStop"):
                posted = client.post(
                    CLAUDE_HOOK_PATH,
                    headers=AUTH,
                    json={
                        "hook_event_name": event,
                        "agent_id": AGENT_ID,
                        "agent_type": "Explore",
                        "session_id": SESSION_ID,
                        "prompt_id": "p1",
                    },
                )
                assert posted.status_code == 200
        assert [(item.event.event_kind, item.origin) for item in held(live)] == [
            ("subagent_started", key),
            ("subagent_settled", key),
        ]


async def test_a_native_subagent_left_open_settles_with_its_turn_or_session() -> None:
    client, tentacle = stream_client()
    key = ThreadKey(
        channel_tentacle_id="claude", chat_type="thread", chat_id=SESSION_ID
    )
    hooks: list[JsonObject] = [
        {"hook_event_name": "SubagentStart", "agent_id": "interrupted"},
        {"hook_event_name": "SubagentStart", "agent_id": "background"},
        # Claude fired no SubagentStop: one was interrupted, one runs on.
        {
            "hook_event_name": "Stop",
            "background_tasks": [{"id": "background", "type": "subagent"}],
        },
        {"hook_event_name": "SessionEnd"},
    ]
    async with tentacle.octomate.nerves.events.subscribe(ThreadTopic(key)) as live:
        with client:
            for hook in hooks:
                posted = client.post(
                    CLAUDE_HOOK_PATH,
                    headers=AUTH,
                    json={**hook, "session_id": SESSION_ID, "prompt_id": "p1"},
                )
                assert posted.status_code == 200
        assert [
            (event.invocation_id, event.status)
            for event in (item.event for item in held(live))
            if isinstance(event, SubagentSettledEvent)
        ] == [("interrupted", "cancelled"), ("background", "cancelled")]
    assert tentacle.session_tailer.working_subagents == {}


async def test_an_interrupted_native_subagent_settles_at_its_own_marker() -> None:
    """Claude fires no hook for a subagent the person interrupts, but writes the
    interrupt marker into the child's own file. The child settles there, once:
    the session's end finds nothing left open."""
    client, tentacle = stream_client()
    key = ThreadKey(
        channel_tentacle_id="claude", chat_type="thread", chat_id=SESSION_ID
    )
    marker = sub_user_record(
        "p1",
        "s-u9",
        5,
        [{"type": "text", "text": "[Request interrupted by user for tool use]"}],
    )
    hook: JsonObject = {"session_id": SESSION_ID, "prompt_id": "p1"}
    async with tentacle.octomate.nerves.events.subscribe(ThreadTopic(key)) as live:
        with client:
            started = client.post(
                CLAUDE_HOOK_PATH,
                headers=AUTH,
                json={**hook, "hook_event_name": "SubagentStart", "agent_id": AGENT_ID},
            )
            assert started.status_code == 200
            with client.websocket_connect(
                CLAUDE_STREAM_PATH, headers=AUTH
            ) as websocket:
                websocket.send_text(hello_json())
                websocket.receive_text()
                websocket.send_text(StreamOpenSubagent(name=AGENT_ID).model_dump_json())
                child = StreamSubagentOpened.model_validate_json(
                    websocket.receive_text()
                )
                assert child.conversation_id is not None
                for _, start, end, line in frames([*SUB_TURN_ONE[:2], marker]):
                    websocket.send_text(
                        StreamLine(
                            conversation_id=child.conversation_id,
                            start=start,
                            end=end,
                            line=line,
                        ).model_dump_json()
                    )
                websocket.send_text(StreamEof().model_dump_json())
                with pytest.raises(WebSocketDisconnect):
                    websocket.receive_text()
            ended = client.post(
                CLAUDE_HOOK_PATH,
                headers=AUTH,
                json={**hook, "hook_event_name": "SessionEnd"},
            )
            assert ended.status_code == 200
        assert [
            (event.invocation_id, event.status)
            for event in (item.event for item in held(live))
            if isinstance(event, SubagentSettledEvent)
        ] == [(AGENT_ID, "cancelled")]
    assert tentacle.session_tailer.working_subagents == {}


def test_a_tail_that_attaches_after_the_session_ended_is_told_to_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hand-back fires the launcher mid-turn, and the tail it starts can arrive
    once the session is over. It is told to drain instead of idling out; a prompt
    reopens the session for the tail that comes with it."""
    monkeypatch.setattr("octomate.tentacles.claude.base.LATE_TAIL_GRACE", 0)
    client, tentacle = stream_client()
    hook: JsonObject = {"session_id": SESSION_ID, "prompt_id": "p1"}

    with client:
        ended = client.post(
            CLAUDE_HOOK_PATH,
            headers=AUTH,
            json={**hook, "hook_event_name": "SessionEnd"},
        )
        assert ended.status_code == 200
        with client.websocket_connect(CLAUDE_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            websocket.receive_text()
            told = server_message_adapter.validate_json(websocket.receive_text())
            assert isinstance(told, StreamFinalize)
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()
        prompted = client.post(
            CLAUDE_HOOK_PATH,
            headers=AUTH,
            json={**hook, "prompt_id": "p2", "hook_event_name": "UserPromptSubmit"},
        )
        assert prompted.status_code == 200
    assert tentacle.session_tailer.ended == set()


def test_the_stream_authenticates_like_the_hook_routers() -> None:
    """Reachability is not a credential on the socket either: the router's
    `hook_guard` dependency runs at the handshake, so no bearer means the same 401
    the hook routes answer, before any socket opens."""
    client, _ = stream_client()
    with pytest.raises(WebSocketDenialResponse) as denial:
        with client.websocket_connect(CLAUDE_STREAM_PATH):
            pass
    assert denial.value.status_code == 401


@pytest.mark.parametrize("history", ["live", "partial", "replay"])
def test_lines_over_the_socket_commit_and_the_next_welcome_resumes(
    history: str,
) -> None:
    """End to end through the endpoint: hello/welcome, framed lines, eof — and the
    proof of commit is protocol-visible, because the next connect's welcome resumes
    past everything the first one shipped."""
    client, tentacle = stream_client()
    first = (
        [*TURN_ONE, stop_summary_record("a2", 5)] if history == "replay" else TURN_ONE
    )
    records = first + TURN_TWO
    total = sum(len(line_bytes(record)) for record in records)
    hello = StreamHello.model_validate_json(hello_json())
    if history == "replay":
        hello.catchup_end = sum(len(line_bytes(record)) for record in first)
    elif history == "partial":
        hello.catchup_end = len(line_bytes(first[0]))

    # One entered client, so both connects share a portal loop — the in-memory
    # database's connection is loop-bound, and two portals would strand it.
    key = ThreadKey.model_validate(SESSION_ADDRESS)
    with client, ExitStack() as subscriptions:
        assert client.portal is not None
        live = subscriptions.enter_context(
            client.portal.wrap_async_context_manager(
                tentacle.octomate.nerves.events.subscribe(ThreadTopic(key))
            )
        )
        with client.websocket_connect(CLAUDE_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello.model_dump_json())
            welcome = server_message_adapter.validate_json(websocket.receive_text())
            assert isinstance(welcome, StreamWelcome)
            assert welcome.offsets == {welcome.conversation_id: 0}
            assert tentacle.native_sessions == {SESSION_ID: 1}
            for _, start, end, line in frames(records):
                websocket.send_text(
                    StreamLine(
                        conversation_id=welcome.conversation_id,
                        start=start,
                        end=end,
                        line=line,
                    ).model_dump_json()
                )
            websocket.send_text(StreamEof().model_dump_json())
            # The server closes once the trailing turns are committed; waiting for
            # it is what makes the second connect's welcome a commit assertion.
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()

        assert tentacle.native_sessions == {}
        impulses = held(live)
        lifecycle = [
            "reflex_awake",
            "run_started",
            "run_result",
            "run_ended",
            "reflex_asleep",
        ]
        assert [
            impulse.event.event_kind
            for impulse in impulses
            if not impulse.replay and impulse.event.event_kind in lifecycle
        ] == (["run_ended", *lifecycle] if history == "replay" else lifecycle * 2)
        assert [
            (item.event.output, item.replay)
            for item in impulses
            if isinstance(item.event, RunResultEvent)
        ] == [("Done.", history == "replay"), ("Committed.", False)]
        assert all(impulse.address == SESSION_ADDRESS for impulse in impulses)
        assert all(impulse.origin == key for impulse in impulses)
        assert not tentacle.octomate.active_reflexes
        with client.websocket_connect(CLAUDE_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = server_message_adapter.validate_json(websocket.receive_text())
            assert isinstance(welcome, StreamWelcome)
            assert welcome.offsets[welcome.conversation_id] == total
            assert tentacle.native_sessions == {SESSION_ID: 1}

        assert tentacle.native_sessions == {}


def test_an_interrupted_child_is_linked_by_the_call_its_meta_file_names() -> None:
    """An interrupted Agent call's result names no child, so nothing in the
    parent's transcript ties the two. The client reports the call from the child's
    meta file when it opens the child, and the link holds across a reconnect that
    opens nothing again. The task's name in that file becomes the child's."""
    client, tentacle = stream_client()
    call = agent_spawn_records("p1", 2)[0]
    refused: JsonObject = {**agent_spawn_records("p1", 2)[1]}
    refused["toolUseResult"] = "User rejected tool use"
    parent = [TURN_ONE[0], call, refused]

    with client:
        with client.websocket_connect(CLAUDE_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = StreamWelcome.model_validate_json(websocket.receive_text())
            websocket.send_text(
                StreamOpenSubagent(
                    name=AGENT_ID,
                    tool_call_id=f"toolu-agent-{AGENT_ID}",
                    description="Count the files",
                ).model_dump_json()
            )
            child = StreamSubagentOpened.model_validate_json(websocket.receive_text())
            assert child.conversation_id is not None
            _, start, end, line = frames(SUB_TURN_ONE)[0]
            websocket.send_text(
                StreamLine(
                    conversation_id=child.conversation_id,
                    start=start,
                    end=end,
                    line=line,
                ).model_dump_json()
            )
            # Read the next reply, so the line above is processed before the drop.
            websocket.send_text(StreamOpenSubagent(name=AGENT_ID).model_dump_json())
            websocket.receive_text()
        with client.websocket_connect(CLAUDE_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            websocket.receive_text()
            for agent_id, start, end, line in [
                *frames(parent),
                *frames(SUB_TURN_ONE, agent_id=AGENT_ID),
            ]:
                websocket.send_text(
                    StreamLine(
                        conversation_id=child.conversation_id
                        if agent_id
                        else welcome.conversation_id,
                        start=start,
                        end=end,
                        line=line,
                    ).model_dump_json()
                )
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()

        assert client.portal is not None
        [run] = client.portal.call(subagent_runs_of, tentacle.octomate)
        named = client.portal.call(
            tentacle.octomate.conversations.get, run.conversation_id
        )
    assert run.parent_run_id == "p1"
    assert run.parent_tool_call_id == f"toolu-agent-{AGENT_ID}"
    assert run.end_offset == sum(len(line_bytes(record)) for record in SUB_TURN_ONE)
    assert named.name == "Count the files"


@pytest.mark.parametrize("clean", [False, True], ids=["disconnect", "eof"])
def test_native_counts_hold_overlapping_streams_until_both_leave(clean: bool) -> None:
    client, tentacle = stream_client()

    with client:
        with client.websocket_connect(CLAUDE_STREAM_PATH, headers=AUTH) as first:
            first.send_text(hello_json())
            first.receive_text()
            assert tentacle.native_sessions == {SESSION_ID: 1}
            with client.websocket_connect(CLAUDE_STREAM_PATH, headers=AUTH) as second:
                second.send_text(hello_json())
                second.receive_text()
                assert tentacle.native_sessions == {SESSION_ID: 2}
                if clean:
                    second.send_text(StreamEof().model_dump_json())
                    with pytest.raises(WebSocketDisconnect):
                        second.receive_text()
            assert tentacle.native_sessions == {SESSION_ID: 1}
        assert tentacle.native_sessions == {}


def test_a_stop_over_the_hook_pipe_drains_the_socket() -> None:
    """End to end: the `Stop` hook's POST reaches the open socket as `finalize`, the
    client's `eof` commits the stopped turn, and the server closes the connection —
    the tail process's exit. The next welcome resuming past the turn is the
    protocol-visible proof of commit."""
    client, _ = stream_client()
    total = sum(len(line_bytes(record)) for record in TURN_ONE)

    with client:
        with client.websocket_connect(CLAUDE_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = StreamWelcome.model_validate_json(websocket.receive_text())
            for _, start, end, line in frames(TURN_ONE):
                websocket.send_text(
                    StreamLine(
                        conversation_id=welcome.conversation_id,
                        start=start,
                        end=end,
                        line=line,
                    ).model_dump_json()
                )
            posted = client.post(
                CLAUDE_HOOK_PATH,
                json={
                    "hook_event_name": "Stop",
                    "session_id": SESSION_ID,
                    "prompt_id": "p1",
                },
                headers=AUTH,
            )
            assert posted.status_code == 200
            relayed = server_message_adapter.validate_json(websocket.receive_text())
            assert isinstance(relayed, StreamFinalize)
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()

        with client.websocket_connect(CLAUDE_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = server_message_adapter.validate_json(websocket.receive_text())
            assert isinstance(welcome, StreamWelcome)
            assert welcome.offsets[welcome.conversation_id] == total


def test_a_stale_protocol_is_refused_loudly() -> None:
    client, _ = stream_client()
    with (
        client,
        client.websocket_connect(CLAUDE_STREAM_PATH, headers=AUTH) as websocket,
    ):
        websocket.send_text(hello_json(protocol=99))
        with pytest.raises(WebSocketDisconnect) as disconnect:
            websocket.receive_text()
    assert disconnect.value.code == 1008
    assert "protocol" in (disconnect.value.reason or "")


def test_a_session_already_used_by_the_sdk_streams_as_external() -> None:
    client, tentacle = stream_client()

    async def register_sdk_session() -> Conversation:
        octomate = tentacle.octomate
        sdk_conversation = await octomate.conversations.ensure(
            await a_thread(), agent_tentacle_id="claude"
        )
        await octomate.conversations.record_agent_run(
            sdk_conversation,
            run_id="sdk-run",
            messages=[ModelRequest(parts=[UserPromptPart(content="SDK prompt")])],
            external_id=SESSION_ID,
        )
        return sdk_conversation

    with client:
        assert client.portal is not None
        sdk = client.portal.call(register_sdk_session)
        with client.websocket_connect(CLAUDE_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = server_message_adapter.validate_json(websocket.receive_text())
            assert isinstance(welcome, StreamWelcome)
            [state] = tentacle.session_tailer.sessions.values()
            assert state.conversation is not None
            assert state.conversation.id != sdk.id
            assert state.conversation.agent_tentacle_id == tentacle.id
            uploaded_thread = client.portal.call(
                tentacle.threads.get, state.conversation.thread_id
            )
            assert uploaded_thread is not None
            assert uploaded_thread.kind == "native_thread"
            assert uploaded_thread.active_agent_tentacle_id == tentacle.id
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()


async def test_driven_sessions_are_accepted_by_both_ingest_endpoints() -> None:
    client, tentacle = stream_client()

    async def native_threads() -> list[Thread]:
        async with async_session() as session:
            return list(await session.list(Thread, limit=None, order_bys=[]))

    with client:
        async with tentacle.driving(SESSION_ID):
            posted = client.post(
                CLAUDE_HOOK_PATH,
                json={
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": SESSION_ID,
                    "prompt_id": "p1",
                    "prompt": "native prompt",
                },
                headers=AUTH,
            )
            assert posted.status_code == 200
            assert posted.json() == {}
            with client.websocket_connect(
                CLAUDE_STREAM_PATH, headers=AUTH
            ) as websocket:
                websocket.send_text(hello_json())
                welcome = server_message_adapter.validate_json(websocket.receive_text())
                assert isinstance(welcome, StreamWelcome)
                websocket.send_text(StreamEof().model_dump_json())
                with pytest.raises(WebSocketDisconnect):
                    websocket.receive_text()
            assert tentacle.native_sessions == {}
            assert client.portal is not None
            assert len(client.portal.call(native_threads)) == 1

        posted = client.post(
            CLAUDE_HOOK_PATH,
            json={
                "hook_event_name": "UserPromptSubmit",
                "session_id": SESSION_ID,
                "prompt_id": "p2",
                "prompt": "native prompt",
            },
            headers=AUTH,
        )
        assert posted.status_code == 200
        assert len(client.portal.call(native_threads)) == 1
        with client.websocket_connect(CLAUDE_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = server_message_adapter.validate_json(websocket.receive_text())
            assert isinstance(welcome, StreamWelcome)
            assert tentacle.native_sessions == {SESSION_ID: 1}
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()
        assert tentacle.native_sessions == {}


@pytest.mark.parametrize(
    "eof",
    [True, False],
    ids=["eof", "line"],
)
async def test_an_attached_stream_keeps_its_native_ownership(
    eof: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, tentacle = stream_client()
    fed = Mock(wraps=tentacle.session_tailer.feed_remote)
    finished = AsyncMock(wraps=tentacle.session_tailer.finish_remote)
    monkeypatch.setattr(tentacle.session_tailer, "feed_remote", fed)
    monkeypatch.setattr(tentacle.session_tailer, "finish_remote", finished)

    with client:
        with client.websocket_connect(CLAUDE_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = server_message_adapter.validate_json(websocket.receive_text())
            assert isinstance(welcome, StreamWelcome)
            assert tentacle.native_sessions == {SESSION_ID: 1}
            async with tentacle.driving(SESSION_ID):
                if not eof:
                    websocket.send_text(
                        StreamLine(
                            conversation_id=welcome.conversation_id,
                            start=0,
                            end=1,
                            line="{}",
                        ).model_dump_json()
                    )
                websocket.send_text(StreamEof().model_dump_json())
                with pytest.raises(WebSocketDisconnect) as disconnect:
                    websocket.receive_text()
                assert disconnect.value.code == 1000
        assert tentacle.session_tailer.sessions == {}
        assert tentacle.native_sessions == {}

    if not eof:
        fed.assert_called_once()
    else:
        fed.assert_not_called()
    finished.assert_awaited_once()


@pytest.mark.parametrize("failure", ["attach_remote", "feed_remote", "close_turn"])
def test_stream_failure_closes_socket_and_releases_session(
    failure: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client, tentacle = stream_client()
    monkeypatch.setattr(
        tentacle.session_tailer,
        failure,
        Mock(side_effect=RuntimeError("storage failed"))
        if failure == "feed_remote"
        else AsyncMock(side_effect=RuntimeError("storage failed")),
    )
    with (
        client,
        client.websocket_connect(CLAUDE_STREAM_PATH, headers=AUTH) as websocket,
    ):
        websocket.send_text(hello_json())
        if failure != "attach_remote":
            welcome = StreamWelcome.model_validate_json(websocket.receive_text())
            message = (
                StreamLine(
                    conversation_id=welcome.conversation_id, start=0, end=1, line="{}"
                )
                if failure == "feed_remote"
                else StreamEof()
            )
            websocket.send_text(message.model_dump_json())
        with pytest.raises(WebSocketDisconnect) as disconnect:
            websocket.receive_text()
        assert disconnect.value.code == 1011
        assert disconnect.value.reason == "transcript sync failed"

    assert tentacle.session_tailer.sessions == {}
    assert tentacle.native_sessions == {}
    assert "storage failed" in caplog.text


def test_a_stream_refuses_another_sessions_conversation_uuid() -> None:
    client, _ = stream_client()
    with client:
        with client.websocket_connect(CLAUDE_STREAM_PATH, headers=AUTH) as first:
            first.send_text(hello_json())
            other = StreamWelcome.model_validate_json(first.receive_text())
        with client.websocket_connect(CLAUDE_STREAM_PATH, headers=AUTH) as second:
            second.send_text(hello_json(session_id="second-session"))
            welcome = StreamWelcome.model_validate_json(second.receive_text())
            assert welcome.conversation_id != other.conversation_id
            second.send_text(
                StreamLine(
                    conversation_id=other.conversation_id, start=0, end=3, line="{}"
                ).model_dump_json()
            )
            with pytest.raises(WebSocketDisconnect) as disconnect:
                second.receive_text()
            assert disconnect.value.code == 1008


def test_an_offset_gap_closes_for_resync() -> None:
    """A gap means frames were lost; the close makes the client reconnect and re-ask
    where to resume, instead of the server assembling a mis-framed turn."""
    client, _ = stream_client()
    with (
        client,
        client.websocket_connect(CLAUDE_STREAM_PATH, headers=AUTH) as websocket,
    ):
        websocket.send_text(hello_json())
        welcome = StreamWelcome.model_validate_json(websocket.receive_text())
        websocket.send_text(
            StreamLine(
                conversation_id=welcome.conversation_id, start=5, end=20, line="{}"
            ).model_dump_json()
        )
        with pytest.raises(WebSocketDisconnect) as disconnect:
            websocket.receive_text()
    assert disconnect.value.code == 4000
    assert "offset gap" in (disconnect.value.reason or "")


async def test_child_finishing_before_parent_metadata_keeps_its_hierarchy(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    octomate, tailer = remote_tailer()
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, tail_impulses
    )
    await feed(tailer, state, frames(SUB_TURN_ONE, agent_id=AGENT_ID))
    await tailer.close_subagent_turn(state, state.subagents[AGENT_ID])
    [child] = await subagent_runs_of(octomate)
    assert child.parent_tool_call_id is None
    await feed(tailer, state, frames([TURN_ONE[0], *agent_spawn_records("p1", 2)]))
    [child] = await subagent_runs_of(octomate)
    assert child.parent_run_id == "p1"
    assert child.parent_tool_call_id == f"toolu-agent-{AGENT_ID}"
    tailer.detach_remote(state)


async def test_native_spawn_link_survives_a_reconnect_before_the_child_finishes(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    octomate, tailer = remote_tailer()
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, tail_impulses
    )
    await feed(tailer, state, frames([TURN_ONE[0], *agent_spawn_records("p1", 2)]))
    await tailer.stop_turn(SESSION_ID, "p1")
    await tailer.finish_remote(state)
    [reserved] = await subagent_runs_of(octomate)
    assert reserved.parent_tool_call_id == f"toolu-agent-{AGENT_ID}"
    assert reserved.end_offset is None

    state, offsets = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, tail_impulses
    )
    assert state.conversation is not None
    assert offsets[reserved.conversation_id] == 0
    # Claude can repeat the same launch result with a different promptId.
    repeated = agent_spawn_records("later-prompt", 5)[1]
    await feed(tailer, state, frames([repeated], start=offsets[state.conversation.id]))
    await feed(tailer, state, frames(SUB_TURN_ONE, agent_id=AGENT_ID))
    await tailer.finish_remote(state)
    [child] = await subagent_runs_of(octomate)
    assert child.id == reserved.id
    assert child.parent_tool_call_id == reserved.parent_tool_call_id
    assert child.end_offset == sum(len(line_bytes(record)) for record in SUB_TURN_ONE)


async def test_resumed_child_uses_the_spawning_call_of_its_own_parent_turn(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    octomate, tailer = remote_tailer()
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, tail_impulses
    )
    # The parent is ahead of the child: both invocation records arrived before
    # the child's first turn. Each invocation must retain its own call identity.
    offset = 0
    for prompt_id in ("p1", "p2"):
        for record in agent_spawn_records(prompt_id, 2):
            raw = (
                line_bytes(record)
                .decode()
                .replace(f"toolu-agent-{AGENT_ID}", f"call-{prompt_id}")
            )
            end = offset + len(raw.encode())
            await publish_transcript(
                state, tailer.feed_remote(state, None, raw.rstrip("\n"), offset, end)
            )
            offset = end
    await feed(tailer, state, frames(SUB_TURN_ONE, agent_id=AGENT_ID))
    await tailer.close_subagent_turn(state, state.subagents[AGENT_ID])
    runs = {run.parent_run_id: run for run in await subagent_runs_of(octomate)}
    assert runs["p1"].parent_tool_call_id == "call-p1"
    assert runs["p1"].end_offset is not None
    assert runs["p2"].parent_tool_call_id == "call-p2"
    assert runs["p2"].end_offset is None
    await feed(
        tailer,
        state,
        frames(SUB_TURN_TWO, agent_id=AGENT_ID, start=runs["p1"].end_offset),
    )
    await tailer.finish_remote(state)
    first, second = await subagent_runs_of(octomate)
    assert (first.parent_tool_call_id, second.parent_tool_call_id) == (
        "call-p1",
        "call-p2",
    )
    assert second.start_offset == first.end_offset


async def test_transcript_ledger_uses_the_authenticated_stream_sender(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    octomate, tailer = remote_tailer()
    user = await a_user("tail-owner")
    sender = await octomate.users.native_profile("claude", user.username)
    assert sender is not None
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, sender, SESSION_ADDRESS, tail_impulses
    )
    await feed(tailer, state, frames(TURN_ONE))
    await tailer.finish_remote(state)
    thread = await octomate.threads.ensure(
        ThreadKey(channel_tentacle_id="claude", chat_type="thread", chat_id=SESSION_ID),
        native=True,
    )
    page = await octomate.threads.messages_page(thread.id, limit=100)
    assert len(page.items) == 2
    profile = await octomate.users.profile("claude", sender.channel_user_id)
    assert profile is not None
    assert all(row.sender_id == profile.id for row in page.items)
    prompt = next(row for row in page.items if row.direction == "inbound")
    assert prompt.user_id == sender.channel_user_id
    owner = await octomate.users.owner(profile)
    assert owner is not None
    assert owner.id == user.id


async def test_opening_transcript_prompt_grants_access_and_replays_once(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    octomate, tailer = remote_tailer()
    user = await a_user("tail-owner")
    sender = await octomate.users.native_profile("claude", user.username)
    assert sender is not None
    key = ThreadKey(
        channel_tentacle_id="claude", chat_type="thread", chat_id=SESSION_ID
    )

    for _ in range(2):
        state, offsets = await tailer.attach_remote(
            SESSION_ID,
            CLIENT_PATH,
            sender,
            key.address(sender.channel_user_id),
            tail_impulses,
        )
        assert state.conversation is not None
        assert offsets == {state.conversation.id: 0}
        await feed(tailer, state, frames(TURN_ONE[:1]))
        thread = await octomate.threads.get(key, user_id=user.id)
        assert thread is not None
        assert len(thread.messages) == 1
        assert thread.messages[0].platform_message_id == "p1"
        assert thread.messages[0].message_text == "list the files"
        assert await runs_of(octomate) == []
        tailer.detach_remote(state)
