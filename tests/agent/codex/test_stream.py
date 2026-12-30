"""Remote Codex ingest and incremental transcript uploads.

Each fresh tailer replays the parent history from byte zero to restore metadata
and child-call links. The endpoint supplies the stored prefix locally, so only
new parent lines and bytes cross the socket. Child files still replay from zero.
Committed-turn guards prevent replay from duplicating runs.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncGenerator
from compression import zstd
from contextlib import ExitStack, aclosing, asynccontextmanager
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock, Mock

import opendal
import pytest
from anyio import Path as AsyncPath
from anyio.abc import ObjectSendStream
from fastapi import FastAPI, UploadFile
from fastapi.testclient import TestClient
from octomate_cli.streaming.codex import CodexSessionTail
from octomate_cli.tentacles.codex import CODEX_HOOK_PATH, CODEX_STREAM_PATH
from octomate_protocol.stream import (
    STREAM_PROTOCOL,
    StreamEof,
    StreamFinalize,
    StreamHello,
    StreamLine,
    StreamOpenSubagent,
    StreamSnapshotStart,
    StreamSnapshotStored,
    StreamSubagentOpened,
    StreamWelcome,
    server_message_adapter,
)
from octomate_protocol.visualizations import HtmlReference, HtmlSnapshot
from pydantic import UUID7, AnyHttpUrl, ByteSize, SecretStr
from pydantic_ai.conversation_store import ConversationConflict
from pydantic_ai.messages import ModelRequest, PartEndEvent, TextPart, UserPromptPart
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.testclient import WebSocketDenialResponse, WebSocketTestSession
from starlette.websockets import WebSocketDisconnect
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.auth import current_user
from octomate.config import OctomateConfig
from octomate.config.agents import CodexConfig
from octomate.database import async_session
from octomate.events import (
    ArtifactAvailableEvent,
    ReflexAsleepEvent,
    ReflexAwakeEvent,
    RunEndedEvent,
    RunResultEvent,
    RunStartedEvent,
    ThreadMessageRecordedEvent,
    ThreadTitleChangedEvent,
    to_wire,
)
from octomate.nerve import Impulse, ThreadTopic, UserTopic
from octomate.schemas.artifacts import HtmlArtifact, HtmlView
from octomate.schemas.conversation import Conversation
from octomate.schemas.files import Html
from octomate.schemas.messages import ModelResponse
from octomate.schemas.runs import ExternalAgentRun
from octomate.schemas.thread import (
    Kick,
    MessageBinding,
    Thread,
    ThreadArtifact,
    ThreadKey,
)
from octomate.schemas.user import User, UserProfile
from octomate.streaming import files as streaming_files
from tentacles.codex import CodexTentacle
from tentacles.codex.tailer import CodexTranscriptTailer, TailState
from tentacles.codex.transcript import SessionMetadata
from tests.agent.codex.test_native_ingest import (
    CHILD_THREAD_ID,
    CHILD_TURN_ONE,
    PARENT_TURN_ID,
    ROOT_THREAD_ID,
    SESSION_ADDRESS,
    SESSION_ID,
    answer_item,
    child_metadata,
    event,
    parent_metadata,
    subagent_activity,
)
from tests.agent.codex.test_native_ingest import impulses as impulses
from tests.support.managers import a_loaded_thread, a_thread
from tests.support.nerve import held, publish_transcript
from tests.support.users import a_api_key, a_user, an_owned_profile, auth_config

SENDER = UserProfile(channel_user_id="lu", name="lu")

SECRET = SecretStr("the-hook-secret")
AUTH = {"Authorization": f"Bearer {SECRET.get_secret_value()}"}
# The rollout in the *client's* namespace: a label the server records, never opens.
CLIENT_PATH = Path("/laptop/.codex/sessions/2026/07/16") / (
    f"rollout-2026-07-16T10-00-00-{ROOT_THREAD_ID}.jsonl"
)
# The client's key for a sibling child rollout: its basename.
CHILD_KEY = f"rollout-2026-07-16T10-00-02-{CHILD_THREAD_ID}.jsonl"

TURN_A = [
    event(0, "task_started", turn_id="turn-a"),
    event(1, "user_message", message="first ask"),
    answer_item(2, "first answer"),
    event(3, "task_complete", turn_id="turn-a"),
]
TURN_B = [
    event(4, "task_started", turn_id="turn-b"),
    event(5, "user_message", message="second ask"),
    answer_item(6, "second answer"),
    event(7, "task_complete", turn_id="turn-b"),
]

Frame = tuple[str | None, int, int, str]


@pytest.fixture(autouse=True)
async def db(in_memory_engine: AsyncEngine) -> None:
    return


def line_bytes(record: dict[str, object]) -> bytes:
    return json.dumps(record).encode() + b"\n"


def frames(
    records: list[dict[str, object]], *, agent_id: str | None = None, start: int = 0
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
    tailer: CodexTranscriptTailer, state: TailState, framed: list[Frame]
) -> None:
    for agent_id, start, end, line in framed:
        async with aclosing(
            tailer.feed_remote(state, agent_id, line, start, end)
        ) as events:
            async for decoded in events:
                wire = to_wire(decoded)
                if wire is not None:
                    await state.impulses.send(
                        Impulse(wire, state.address, replay=state.replay)
                    )


def remote_tailer() -> tuple[Octomate, CodexTranscriptTailer]:
    octomate = Octomate(config=OctomateConfig(auth=auth_config()))
    return octomate, CodexTranscriptTailer(
        agent_tentacle_id="codex",
        conversations=octomate.conversations,
        files=octomate.files,
        threads=octomate.threads,
        users=octomate.users,
    )


async def runs_of(octomate: Octomate) -> list[ExternalAgentRun]:
    thread = await octomate.threads.ensure(
        ThreadKey(channel_tentacle_id="codex", chat_type="thread", chat_id=SESSION_ID),
        native=True,
    )
    conversation = await octomate.conversations.ensure(
        thread.id, agent_tentacle_id="codex"
    )
    return [run for run in conversation.runs if isinstance(run, ExternalAgentRun)]


async def test_remote_feed_assembles_the_same_runs_as_a_local_pump(
    impulses: ObjectSendStream[Impulse],
) -> None:
    octomate, tailer = remote_tailer()

    state, offsets = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses
    )
    assert state.conversation is not None
    assert offsets == {state.conversation.id: 0}
    assert tailer.sessions[SESSION_ID] is state  # so hooks see the session as covered
    await feed(tailer, state, frames([parent_metadata(), *TURN_A, *TURN_B]))
    tailer.detach_remote(state)

    runs = await runs_of(octomate)
    assert [run.id for run in runs] == [
        f"{SESSION_ID}:turn-a",
        f"{SESSION_ID}:turn-b",
    ]
    a, b = runs
    # The client's offsets land as the runs' byte ranges: contiguous and gapless.
    assert a.start_offset == len(line_bytes(parent_metadata()))
    assert a.end_offset == b.start_offset
    assert [message.message_text for message in a.messages] == [
        "first ask",
        "first answer",
    ]
    assert SESSION_ID not in tailer.sessions  # registry slot reclaimed


async def test_a_reconnect_restreams_from_zero_and_committed_turns_dedup(
    impulses: ObjectSendStream[Impulse],
) -> None:
    """The dual of Claude's offset resume: a reconnect is told byte 0 — the head is
    load-bearing — and idempotency comes from the committed-turn guard instead."""
    octomate, tailer = remote_tailer()

    head = [parent_metadata(), *TURN_A]
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses
    )
    await feed(tailer, state, frames(head))
    tailer.detach_remote(state)

    state, offsets = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses
    )
    assert state.conversation is not None
    assert offsets == {state.conversation.id: 0}
    await feed(tailer, state, frames([*head, *TURN_B]))
    tailer.detach_remote(state)

    assert [run.id for run in await runs_of(octomate)] == [
        f"{SESSION_ID}:turn-a",
        f"{SESSION_ID}:turn-b",
    ]


async def test_an_open_turn_never_commits_at_a_connection_boundary(
    impulses: ObjectSendStream[Impulse],
) -> None:
    """A turn without its `task_complete` is mid-flight when the connection ends.
    Committing it would plant its id in the committed-turn guard, where the completed
    version the next connect re-streams could never replace it — so it is dropped,
    exactly as a local follow's idle exit drops one."""
    octomate, tailer = remote_tailer()

    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses
    )
    await feed(tailer, state, frames([parent_metadata(), TURN_A[0], TURN_A[1]]))
    tailer.detach_remote(state)
    assert await runs_of(octomate) == []

    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses
    )
    await feed(tailer, state, frames([parent_metadata(), *TURN_A]))
    tailer.detach_remote(state)
    [run] = await runs_of(octomate)
    assert run.id == f"{SESSION_ID}:turn-a"
    assert run.end_offset == sum(
        len(line_bytes(record)) for record in [parent_metadata(), *TURN_A]
    )


async def test_sibling_child_rollouts_stream_into_child_runs(
    impulses: ObjectSendStream[Impulse],
) -> None:
    """The client keys a child file by its basename — a label in its own namespace —
    and the server classifies it from its opening `session_meta`, binding it to the
    child thread it names and linking its runs to the parent's spawning call."""
    octomate, tailer = remote_tailer()
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses
    )

    await feed(
        tailer,
        state,
        frames(
            [
                parent_metadata(),
                event(0, "task_started", turn_id=PARENT_TURN_ID),
                subagent_activity(2, "call-spawn", kind="started"),
            ]
        ),
    )
    await feed(
        tailer,
        state,
        frames(
            [
                child_metadata(),
                event(3, "task_started", turn_id=CHILD_TURN_ONE),
                answer_item(4, "child answer"),
                event(5, "task_complete", turn_id=CHILD_TURN_ONE),
            ],
            agent_id=CHILD_KEY,
        ),
    )
    tailer.detach_remote(state)

    thread = await octomate.threads.ensure(
        ThreadKey(channel_tentacle_id="codex", chat_type="thread", chat_id=SESSION_ID),
        native=True,
    )
    parent = await octomate.conversations.ensure(thread.id, agent_tentacle_id="codex")
    child = await octomate.conversations.ensure(
        thread.id,
        agent_tentacle_id="codex",
        subagent_id=CHILD_THREAD_ID,
        parent_conversation_id=parent.id,
    )
    [run] = child.runs
    assert run.id == f"{CHILD_THREAD_ID}:{CHILD_TURN_ONE}"
    assert run.parent_run_id == f"{SESSION_ID}:{PARENT_TURN_ID}"
    assert run.parent_tool_call_id == "call-spawn"


async def test_a_foreign_sibling_rollout_is_classified_once_and_dropped(
    impulses: ObjectSendStream[Impulse],
) -> None:
    """The tail ships every file the launcher spooled; one whose metadata is not a
    thread-spawned child of this session decides nothing and records nothing."""
    octomate, tailer = remote_tailer()
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses
    )

    await feed(tailer, state, frames([parent_metadata()]))
    await feed(
        tailer,
        state,
        frames(
            [
                child_metadata(source="fork"),
                event(3, "task_started", turn_id=CHILD_TURN_ONE),
                event(4, "task_complete", turn_id=CHILD_TURN_ONE),
            ],
            agent_id="rollout-foreign.jsonl",
        ),
    )
    tailer.detach_remote(state)

    assert state.subagents == {}
    assert await runs_of(octomate) == []


async def test_a_new_attach_replaces_a_lingering_registration(
    impulses: ObjectSendStream[Impulse],
) -> None:
    """A client that died without a close leaves its registration behind; the next
    connect replaces it, and the dead route's detach must not evict the
    replacement."""
    _, tailer = remote_tailer()
    stale, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses
    )

    fresh, offsets = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses
    )
    assert fresh.conversation is not None
    assert offsets == {fresh.conversation.id: 0}
    assert tailer.sessions[SESSION_ID] is fresh
    tailer.detach_remote(stale)
    assert tailer.sessions[SESSION_ID] is fresh
    tailer.detach_remote(fresh)
    assert SESSION_ID not in tailer.sessions


@pytest.mark.parametrize("terminal", ["task_complete", "turn_aborted"])
async def test_a_stop_returns_before_the_late_reply_and_completion(
    terminal: Literal["task_complete", "turn_aborted"],
) -> None:
    """Codex can flush its reply and terminal line only after Stop returns."""
    octomate, tailer = remote_tailer()
    key = ThreadKey.model_validate(SESSION_ADDRESS)
    async with octomate.nerves.events.subscribe(ThreadTopic(key)) as live:
        async with octomate.nerves.events.publish(SESSION_ADDRESS) as impulses:
            state, _ = await tailer.attach_remote(
                SESSION_ID, CLIENT_PATH, SENDER, SESSION_ADDRESS, impulses
            )
            head = [parent_metadata(), *TURN_A[:2]]
            await feed(tailer, state, frames(head))

            await asyncio.wait_for(tailer.stop_turn(SESSION_ID, "turn-a"), 0.5)
            assert not state.stop_event.is_set()

            start = sum(len(line_bytes(record)) for record in head)
            await feed(
                tailer,
                state,
                frames([TURN_A[2], event(3, terminal, turn_id="turn-a")], start=start),
            )
            assert state.stop_event.is_set()
            tailer.detach_remote(state)
        events = held(live)

    [run] = await runs_of(octomate)
    assert run.id == f"{SESSION_ID}:turn-a"
    assert [message.message_text for message in run.messages] == [
        "first ask",
        "first answer",
    ]
    assert [impulse.event.event_kind for impulse in events] == [
        "run_started",
        "enqueued_messages",
        "part_start",
        "part_end",
        "run_result",
        "run_ended",
    ]
    part = events[-3].event
    assert isinstance(part, PartEndEvent)
    assert isinstance(part.part, TextPart)
    assert part.part.content == "first answer"
    ended = events[-1].event
    assert isinstance(ended, RunEndedEvent)
    thread = await a_loaded_thread(octomate.threads, key)
    assert ended.thread_message_id == next(
        row.id for row in thread.messages if row.direction == "outbound"
    )


def stream_client(*, storage: Path | None = None) -> tuple[TestClient, CodexTentacle]:
    octomate = Octomate(config=OctomateConfig(auth=auth_config()))
    if storage is not None:
        octomate.files.storage = opendal.AsyncOperator("fs", root=str(storage))
    tentacle = octomate.connect(
        CodexTentacle(
            octomate,
            config=CodexConfig(permission_mode="auto_review"),
            deps=octomate.managers,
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


def test_the_stream_authenticates_like_the_hook_routers() -> None:
    """Reachability is not a credential on the socket either: the router's
    `hook_guard` dependency runs at the handshake, so no bearer means the same 401
    the hook routes answer, before any socket opens."""
    client, _ = stream_client()
    with pytest.raises(WebSocketDenialResponse) as denial:
        with client.websocket_connect(CODEX_STREAM_PATH):
            pass
    assert denial.value.status_code == 401


@pytest.mark.parametrize("failure", ["attach_remote", "feed_remote"])
def test_stream_failure_closes_socket_and_releases_session(
    failure: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client, tentacle = stream_client()
    monkeypatch.setattr(
        tentacle.session_tailer,
        failure,
        (AsyncMock if failure == "attach_remote" else Mock)(
            side_effect=RuntimeError("storage failed")
        ),
    )
    with client, client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
        websocket.send_text(hello_json())
        if failure != "attach_remote":
            welcome = StreamWelcome.model_validate_json(websocket.receive_text())
            websocket.send_text(
                StreamLine(
                    conversation_id=welcome.conversation_id, start=0, end=1, line="{}"
                ).model_dump_json()
            )
        with pytest.raises(WebSocketDisconnect) as disconnect:
            websocket.receive_text()
        assert disconnect.value.code == 1011
        assert disconnect.value.reason == "transcript sync failed"

    assert tentacle.session_tailer.sessions == {}
    assert tentacle.native_sessions == {}
    assert "storage failed" in caplog.text


def upload_transcript(
    websocket: WebSocketTestSession,
    conversation_id: UUID7,
    data: bytes,
    *,
    start: int = 0,
) -> None:
    request = StreamSnapshotStart(
        conversation_id=conversation_id,
        transfer_id=uuid7(),
        start=start,
        end=start + len(data),
    )
    websocket.send_text(request.model_dump_json())
    websocket.send_bytes(data)
    stored = server_message_adapter.validate_json(websocket.receive_text())
    assert isinstance(stored, StreamSnapshotStored)
    assert stored.transfer_id == request.transfer_id


@pytest.mark.parametrize("limit", ["count", "size"])
async def test_excess_html_snapshots_leave_the_assistant_message_intact(
    impulses: ObjectSendStream[Impulse], monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    host, tailer = remote_tailer()
    if limit == "count":
        host.config.files.max_files_per_message = 1
    else:
        host.config.files.max_file_size = ByteSize(9)
    store = Mock(side_effect=AssertionError("unexpected snapshot write"))
    monkeypatch.setattr(host.files, "store_native_html", store)
    sender = an_owned_profile("codex", "lu", user=await a_user())
    state, _ = await tailer.attach_remote(
        SESSION_ID, CLIENT_PATH, sender, SESSION_ADDRESS, impulses
    )
    snapshots = [
        HtmlSnapshot(reference=HtmlReference(path=Path(path)), html="<p>界</p>")
        for path in ("/client/a.html", "/client/b.html")
    ]
    answer = "See " + "".join(
        "visualize" + item.reference.model_dump_json(exclude_none=True) + ""
        for item in snapshots
    )
    records = frames(
        [parent_metadata(), *TURN_A[:2], answer_item(2, answer), TURN_A[-1]]
    )
    await feed(tailer, state, records[:-2])
    key, start, end, line = records[-2]
    await publish_transcript(
        state,
        tailer.feed_remote(state, key, line, start, end, visualizations=snapshots),
    )
    await feed(tailer, state, records[-1:])
    tailer.detach_remote(state)
    [run] = await runs_of(host)
    assert run.messages[-1].message_text == answer
    store.assert_not_called()


@pytest.mark.parametrize("caption", ["Here is the counter. ", ""])
def test_native_html_crosses_the_client_stream_and_reuses_the_owned_viewer(
    tmp_path: Path, caption: str
) -> None:
    source = tmp_path / "counter.html"
    html = "<button onclick=\"this.textContent='Updated ✓'\">Counter</button>"
    source.write_text(html)
    marker = (
        "visualize"
        + json.dumps(
            {
                "path": str(source),
                "title": "Native counter",
                "mode": "wide",
            }
        )
        + ""
    )
    turn_id = str(uuid7())
    records = [
        parent_metadata(),
        event(0, "task_started", turn_id=turn_id),
        event(1, "user_message", message="Draw a counter"),
        answer_item(2, caption + marker + marker),
        event(3, "task_complete", turn_id=turn_id, last_agent_message=caption + marker),
    ]
    data = b"".join(map(line_bytes, records))
    transcript = tmp_path / "rollout.jsonl"
    transcript.write_bytes(data)
    client, tentacle = stream_client(storage=tmp_path / "storage")
    host = tentacle.octomate
    host.config.files.max_files_per_message = 1
    host.config.artifacts.sandbox_origin = AnyHttpUrl("https://sandbox.example")

    async def inspect_capture() -> tuple[HtmlArtifact, ThreadArtifact]:
        async with async_session() as session:
            [artifact] = await session.list(HtmlArtifact, limit=None)
            [entry] = await session.list(ThreadArtifact, limit=None)
            [binding] = await session.list(
                MessageBinding,
                expressions=[
                    MessageBinding["thread_message_id"] == entry.id,
                ],
            )
            response = await session.get(ModelResponse, binding.model_message_id)
            assert response is not None
            assert response.message_text == (caption or None)
            assert binding.run_id == f"{SESSION_ID}:{turn_id}"
            owner = await session.get(User, artifact.owner_id)
        assert owner is not None
        stored = await host.files.get(artifact.file_id, owner_id=owner.id)
        assert isinstance(stored, Html)
        assert await host.files.read(stored.id, owner_id=owner.id) == html.encode()
        host.dependency_overrides[current_user] = lambda: owner
        return artifact, entry

    with client, ExitStack() as subscriptions:
        assert client.portal is not None
        live = subscriptions.enter_context(
            client.portal.wrap_async_context_manager(
                host.nerves.events.subscribe(
                    ThreadTopic(ThreadKey.model_validate(SESSION_ADDRESS))
                )
            )
        )
        with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = StreamWelcome.model_validate_json(websocket.receive_text())
            tail = CodexSessionTail(
                SESSION_ID,
                transcript,
                welcome.conversation_id,
                welcome.offsets,
                upload_html_snapshots=True,
                cwd=str(tmp_path),
            )
            outgoing = [
                asyncio.run(
                    tail.frame(welcome.conversation_id, start, end, line.encode())
                )
                for _, start, end, line in frames(records)
            ]
            source.unlink()  # The server cannot open the client's file, even on this machine.
            for message in outgoing:
                websocket.send_text(message.model_dump_json())
            upload_transcript(websocket, welcome.conversation_id, data)
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()
        assert client.portal is not None
        artifact, entry = client.portal.call(inspect_capture)
        events = [impulse.event for impulse in held(live)]
        available = [
            item for item in events if isinstance(item, ArtifactAvailableEvent)
        ]
        assert len(available) == 1
        assert available[0].artifact_id == artifact.id
        assert available[0].message_id == entry.id
        assert isinstance(events[-1], ReflexAsleepEvent)
        assert events[-1].outcome == "completed"
        assert artifact.title == "Native counter"
        assert artifact.mode == "wide"
        for url in (
            f"/api/artifacts/{artifact.id}",
            f"/api/threads/{entry.thread_id}/artifacts/{entry.id}",
        ):
            response = client.get(url)
            assert response.status_code == 200, response.text
            assert HtmlView.model_validate(response.json()).html == html

        # Replaying the committed transcript needs no source file and adds no artifacts.
        with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = server_message_adapter.validate_json(websocket.receive_text())
            assert isinstance(welcome, StreamWelcome)
            assert welcome.offsets[welcome.conversation_id] == len(data)
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()
        assert client.portal.call(inspect_capture)[0].id == artifact.id
        other = client.portal.call(a_user, "other")
        host.dependency_overrides[current_user] = lambda: other
        assert client.get(f"/api/artifacts/{artifact.id}").status_code == 404


async def test_stale_upload_cannot_replace_a_newer_transcript(tmp_path: Path) -> None:
    octomate, _ = remote_tailer()
    octomate.files.storage = opendal.AsyncOperator("fs", root=str(tmp_path))
    owner = await a_user()
    conversation = await octomate.conversations.ensure(
        await a_thread(), agent_tentacle_id="codex"
    )
    first = await octomate.conversations.store_transcript(
        UploadFile(BytesIO(b"first\n"), filename="rollout.jsonl"),
        0,
        conversation=conversation,
        owner_id=owner.id,
    )

    with pytest.raises(ValueError, match="Append offset"):
        await octomate.conversations.store_transcript(
            UploadFile(BytesIO(b"stale\n"), filename="rollout.jsonl"),
            0,
            conversation=conversation,
            owner_id=owner.id,
        )

    current = await octomate.conversations.get(conversation.id, with_runs=False)
    assert current.transcript_file_id == first.id
    assert await octomate.files.read(first.id, owner_id=owner.id) == b"first\n"
    assert conversation.transcript_file_id is None
    with pytest.raises(ConversationConflict):
        await octomate.conversations.store_transcript(
            UploadFile(BytesIO(b"stale\n"), filename="rollout.jsonl"),
            0,
            conversation=conversation,
            owner_id=owner.id,
            replace=True,
        )
    assert len([path async for path in AsyncPath(tmp_path).glob("users/*/*")]) == 1


def test_transcript_is_persisted_during_a_turn_and_appended_on_the_same_socket(
    tmp_path: Path,
) -> None:
    client, _ = stream_client(storage=tmp_path)
    batches = [[parent_metadata(), *TURN_A[:2]], TURN_A[2:]]
    content = b""

    with client, client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
        websocket.send_text(hello_json())
        welcome = StreamWelcome.model_validate_json(websocket.receive_text())
        for batch in batches:
            for _, start, end, line in frames(batch, start=len(content)):
                websocket.send_text(
                    StreamLine(
                        conversation_id=welcome.conversation_id,
                        start=start,
                        end=end,
                        line=line,
                    ).model_dump_json()
                )
            delta = b"".join(map(line_bytes, batch))
            upload_transcript(
                websocket, welcome.conversation_id, delta, start=len(content)
            )
            content += delta
            [path] = tmp_path.glob("users/*/*")
            assert zstd.decompress(path.read_bytes()) == content
        websocket.send_text(StreamEof().model_dump_json())
        with pytest.raises(WebSocketDisconnect):
            websocket.receive_text()


def test_rollout_edit_requires_its_own_parent_boundary() -> None:
    stored = line_bytes(parent_metadata()) + line_bytes(TURN_A[0])
    end = len(line_bytes(parent_metadata()))
    base = {
        "thread_id": ROOT_THREAD_ID,
        "end_byte_offset": end,
        "end_ordinal_exclusive": 1,
    }
    payload = {"id": ROOT_THREAD_ID, "session_id": SESSION_ID, "history_base": base}
    header = {
        "timestamp": "2026-07-16T10:00:04Z",
        "type": "session_meta",
        "payload": payload,
    }
    assert SessionMetadata.branches_from(json.dumps(header), stored, SESSION_ID)
    assert not SessionMetadata.branches_from(
        json.dumps(header), stored, "other-session"
    )
    for change in [
        {"thread_id": "other-thread"},
        {"end_byte_offset": end - 1},
        {"end_byte_offset": len(stored) + 1},
        {"end_ordinal_exclusive": 2},
    ]:
        invalid = {**header, "payload": {**payload, "history_base": {**base, **change}}}
        assert not SessionMetadata.branches_from(
            json.dumps(invalid), stored, SESSION_ID
        )


def test_edited_rollout_resumes_in_its_own_file_after_an_interruption(
    tmp_path: Path,
) -> None:
    client, tentacle = stream_client(storage=tmp_path)
    metadata = parent_metadata()
    interrupted = [metadata, *TURN_A[:2], event(3, "turn_aborted", turn_id="turn-a")]
    edited = parent_metadata()
    edited["timestamp"] = "2026-07-16T10:00:04Z"
    edited["payload"] = {
        "id": ROOT_THREAD_ID,
        "session_id": SESSION_ID,
        "history_base": {
            "thread_id": ROOT_THREAD_ID,
            "end_byte_offset": len(line_bytes(metadata)),
            "end_ordinal_exclusive": 1,
        },
    }
    replacement = [edited, *TURN_B]
    original = b"".join(map(line_bytes, interrupted))
    current = b"".join(map(line_bytes, replacement))
    hello = StreamHello.model_validate_json(hello_json())
    with client:
        assert client.portal is not None
        for records, prefix, upload in [
            (interrupted, b"", True),
            (replacement, b"", False),  # Disconnected before storing any new bytes.
            (interrupted, original, False),
            (replacement, b"", True),
            (replacement, current, False),
        ]:
            data = b"".join(map(line_bytes, records))
            hello.first_line = json.dumps(records[0])
            hello.catchup_end = len(data)
            with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
                websocket.send_text(hello.model_dump_json())
                welcome = StreamWelcome.model_validate_json(websocket.receive_text())
                assert welcome.offsets == {welcome.conversation_id: len(prefix)}
                assert welcome.transcript is not None
                assert welcome.transcript.sha256 == hashlib.sha256(prefix).hexdigest()
                if not upload:
                    continue
                for _, start, end, line in frames(records):
                    websocket.send_text(
                        StreamLine(
                            conversation_id=welcome.conversation_id,
                            start=start,
                            end=end,
                            line=line,
                        ).model_dump_json()
                    )
                upload_transcript(websocket, welcome.conversation_id, data)
                websocket.send_text(StreamEof().model_dump_json())
                with pytest.raises(WebSocketDisconnect):
                    websocket.receive_text()

        conversation = client.portal.call(
            tentacle.session_tailer.ensure_session, SESSION_ID
        )
        assert [run.id for run in conversation.runs] == [
            f"{SESSION_ID}:turn-a",
            f"{SESSION_ID}:turn-b",
        ]
        assert {
            zstd.decompress(path.read_bytes()) for path in tmp_path.glob("users/*/*")
        } == {
            original,
            current,
        }


def test_lines_flow_over_the_socket_and_eof_closes_it_cleanly(tmp_path: Path) -> None:
    """A reconnect sends only the suffix; an unchanged transcript needs no upload."""
    client, tentacle = stream_client(storage=tmp_path)
    prefix = b"".join(map(line_bytes, [parent_metadata(), *TURN_A]))
    suffix = b"".join(map(line_bytes, TURN_B))

    # One entered client, so both connects share a portal loop — the in-memory
    # database's connection is loop-bound, and two portals would strand it.
    with client:
        with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = server_message_adapter.validate_json(websocket.receive_text())
            assert isinstance(welcome, StreamWelcome)
            assert welcome.offsets == {welcome.conversation_id: 0}
            assert welcome.transcript is not None
            assert welcome.transcript.offset == 0
            assert tentacle.native_sessions == {SESSION_ID: 1}
            for _, start, end, line in frames([parent_metadata(), *TURN_A]):
                websocket.send_text(
                    StreamLine(
                        conversation_id=welcome.conversation_id,
                        start=start,
                        end=end,
                        line=line,
                    ).model_dump_json()
                )
            upload_transcript(
                websocket,
                welcome.conversation_id,
                b"".join(map(line_bytes, [parent_metadata(), *TURN_A])),
            )
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()

        assert tentacle.native_sessions == {}
        with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = StreamWelcome.model_validate_json(websocket.receive_text())
            for _, start, end, line in frames(TURN_B, start=len(prefix)):
                websocket.send_text(
                    StreamLine(
                        conversation_id=welcome.conversation_id,
                        start=start,
                        end=end,
                        line=line,
                    ).model_dump_json()
                )
            posted = client.post(
                CODEX_HOOK_PATH,
                json={
                    "hook_event_name": "Stop",
                    "session_id": SESSION_ID,
                    "turn_id": "turn-b",
                },
                headers=AUTH,
            )
            assert posted.status_code == 200
            assert isinstance(
                server_message_adapter.validate_json(websocket.receive_text()),
                StreamFinalize,
            )
            websocket.send_text(
                StreamSnapshotStart(
                    conversation_id=welcome.conversation_id,
                    transfer_id=uuid7(),
                    start=len(prefix),
                    end=len(prefix + suffix),
                ).model_dump_json()
            )
            websocket.send_bytes(suffix[: len(suffix) // 2])
        # An interrupted delta leaves the durable prefix unchanged.
        with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = server_message_adapter.validate_json(websocket.receive_text())
            assert isinstance(welcome, StreamWelcome)
            assert welcome.offsets == {welcome.conversation_id: len(prefix)}
            assert welcome.transcript is not None
            assert welcome.transcript.sha256 == hashlib.sha256(prefix).hexdigest()
            assert tentacle.native_sessions == {SESSION_ID: 1}
            for _, start, end, line in frames(TURN_B, start=len(prefix)):
                websocket.send_text(
                    StreamLine(
                        conversation_id=welcome.conversation_id,
                        start=start,
                        end=end,
                        line=line,
                    ).model_dump_json()
                )
            upload_transcript(
                websocket, welcome.conversation_id, suffix, start=len(prefix)
            )
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()
        assert tentacle.native_sessions == {}
        stored_contents = [
            path.read_bytes() for path in tmp_path.glob("users/*/*") if path.is_file()
        ]
        [stored] = stored_contents
        assert zstd.decompress(stored) == prefix + suffix
        with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = server_message_adapter.validate_json(websocket.receive_text())
            assert isinstance(welcome, StreamWelcome)
            assert welcome.offsets == {welcome.conversation_id: len(prefix + suffix)}
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()
        assert [
            path.read_bytes() for path in tmp_path.glob("users/*/*") if path.is_file()
        ] == stored_contents


def test_a_stop_over_the_hook_pipe_drains_the_socket(tmp_path: Path) -> None:
    """End to end: the `Stop` hook's POST waits for the streamed turn to commit,
    reaches the open socket as `finalize`, and the client's `eof` closes the
    connection. The next welcome resumes after the durably uploaded prefix."""
    client, _ = stream_client(storage=tmp_path)

    with client:
        with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = StreamWelcome.model_validate_json(websocket.receive_text())
            for _, start, end, line in frames([parent_metadata(), *TURN_A]):
                websocket.send_text(
                    StreamLine(
                        conversation_id=welcome.conversation_id,
                        start=start,
                        end=end,
                        line=line,
                    ).model_dump_json()
                )
            posted = client.post(
                CODEX_HOOK_PATH,
                json={
                    "hook_event_name": "Stop",
                    "session_id": SESSION_ID,
                    "turn_id": "turn-a",
                },
                headers=AUTH,
            )
            assert posted.status_code == 200
            relayed = server_message_adapter.validate_json(websocket.receive_text())
            assert isinstance(relayed, StreamFinalize)
            upload_transcript(
                websocket,
                welcome.conversation_id,
                b"".join(map(line_bytes, [parent_metadata(), *TURN_A])),
            )
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()

        with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = server_message_adapter.validate_json(websocket.receive_text())
            assert isinstance(welcome, StreamWelcome)
            assert welcome.offsets == {
                welcome.conversation_id: sum(
                    map(len, map(line_bytes, [parent_metadata(), *TURN_A]))
                )
            }


def test_a_spooled_child_gets_its_conversation_uuid_and_cannot_publish_root_html() -> (
    None
):
    client, tentacle = stream_client()
    with client, client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
        websocket.send_text(hello_json())
        welcome = StreamWelcome.model_validate_json(websocket.receive_text())
        _, start, end, raw = frames([parent_metadata()])[0]
        websocket.send_text(
            StreamLine(
                conversation_id=welcome.conversation_id, start=start, end=end, line=raw
            ).model_dump_json()
        )
        websocket.send_text(
            StreamOpenSubagent(
                name="foreign.jsonl",
                first_line=json.dumps(child_metadata(source="fork")),
            ).model_dump_json()
        )
        foreign = StreamSubagentOpened.model_validate_json(websocket.receive_text())
        assert foreign.conversation_id is None
        websocket.send_text(
            StreamOpenSubagent(
                name=CHILD_KEY, first_line=json.dumps(child_metadata())
            ).model_dump_json()
        )
        child = StreamSubagentOpened.model_validate_json(websocket.receive_text())
        stored = (
            tentacle.session_tailer.sessions[SESSION_ID]
            .subagents[CHILD_THREAD_ID]
            .conversation
        )
        assert stored is not None
        assert child.conversation_id == stored.id
        assert stored.parent_conversation_id == welcome.conversation_id
        _, start, end, raw = frames([child_metadata()])[0]
        websocket.send_text(
            StreamLine(
                conversation_id=stored.id, start=start, end=end, line=raw
            ).model_dump_json()
        )
        ref = HtmlReference(path=Path("/client/counter.html"))
        marker = "visualize" + ref.model_dump_json(exclude_none=True) + ""
        _, start, end, raw = frames([answer_item(4, marker)], start=end)[0]
        websocket.send_text(
            StreamLine(
                conversation_id=stored.id,
                start=start,
                end=end,
                line=raw,
                visualizations=[HtmlSnapshot(reference=ref, html="<p>Test</p>")],
            ).model_dump_json()
        )
        with pytest.raises(WebSocketDisconnect) as disconnect:
            websocket.receive_text()
        assert disconnect.value.code == 1008


def test_a_stale_protocol_is_refused_loudly() -> None:
    client, tentacle = stream_client()
    with client, client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
        websocket.send_text(hello_json(protocol=99))
        with pytest.raises(WebSocketDisconnect) as disconnect:
            websocket.receive_text()
    assert disconnect.value.code == 1008
    assert "protocol" in (disconnect.value.reason or "")
    assert tentacle.native_sessions == {}


def test_a_session_already_used_by_the_sdk_streams_as_external() -> None:
    client, tentacle = stream_client()

    async def register_sdk_session() -> Conversation:
        octomate = tentacle.octomate
        sdk_conversation = await octomate.conversations.ensure(
            await a_thread(), agent_tentacle_id="codex"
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
        with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = server_message_adapter.validate_json(websocket.receive_text())
            assert isinstance(welcome, StreamWelcome)
            [state] = tentacle.session_tailer.sessions.values()
            assert state.conversation is not None
            assert state.conversation.id != sdk.id
            assert state.conversation.agent_tentacle_id == tentacle.id
            uploaded_thread = client.portal.call(
                tentacle.deps.threads.get, state.conversation.thread_id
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
        assert client.portal is not None
        async with tentacle.driving(SESSION_ID):
            assert tentacle.driven_sessions == {SESSION_ID: 1}
            posted = client.post(
                CODEX_HOOK_PATH,
                json={
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": SESSION_ID,
                    "turn_id": "turn-a",
                    "prompt": "SDK prompt",
                },
                headers=AUTH,
            )
            assert posted.status_code == 200
            assert posted.json() == {}
            with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
                websocket.send_text(hello_json())
                welcome = server_message_adapter.validate_json(websocket.receive_text())
                assert isinstance(welcome, StreamWelcome)
                websocket.send_text(StreamEof().model_dump_json())
                with pytest.raises(WebSocketDisconnect):
                    websocket.receive_text()
            assert tentacle.native_sessions == {}
            assert len(client.portal.call(native_threads)) == 1

        assert tentacle.driven_sessions == {}
        with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = server_message_adapter.validate_json(websocket.receive_text())
            assert isinstance(welcome, StreamWelcome)
            assert tentacle.native_sessions == {SESSION_ID: 1}
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()
        assert tentacle.native_sessions == {}


@pytest.mark.parametrize("eof", [False, True])
async def test_an_accepted_stream_continues_when_octomate_starts_driving(
    monkeypatch: pytest.MonkeyPatch, eof: bool, tmp_path: Path
) -> None:
    client, tentacle = stream_client(storage=tmp_path)
    feed_remote = Mock(wraps=tentacle.session_tailer.feed_remote)
    monkeypatch.setattr(tentacle.session_tailer, "feed_remote", feed_remote)

    with client:
        assert client.portal is not None
        with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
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
                            end=3,
                            line="{}",
                        ).model_dump_json()
                    )
                    upload_transcript(websocket, welcome.conversation_id, b"{}\n")
                websocket.send_text(StreamEof().model_dump_json())
                with pytest.raises(WebSocketDisconnect) as disconnect:
                    websocket.receive_text()
                assert disconnect.value.code == 1000
        assert tentacle.session_tailer.sessions == {}
        assert tentacle.native_sessions == {}
        assert feed_remote.call_count == int(not eof)


@pytest.mark.parametrize("clean", [False, True])
def test_native_session_counts_overlapping_streams_and_cleans_up(clean: bool) -> None:
    client, tentacle = stream_client()
    with client, client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as first:
        first.send_text(hello_json())
        first.receive_text()
        assert tentacle.native_sessions == {SESSION_ID: 1}
        with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as second:
            second.send_text(hello_json())
            second.receive_text()
            assert tentacle.native_sessions == {SESSION_ID: 2}
            if clean:
                second.send_text(StreamEof().model_dump_json())
                with pytest.raises(WebSocketDisconnect):
                    second.receive_text()
        assert tentacle.native_sessions == {SESSION_ID: 1}
        first.send_text(StreamEof().model_dump_json())
        with pytest.raises(WebSocketDisconnect):
            first.receive_text()
    assert tentacle.native_sessions == {}


def test_an_offset_gap_closes_for_resync() -> None:
    """A gap means frames were lost; the close makes the client reconnect and re-ask
    where to resume, instead of the server assembling a mis-framed turn."""
    client, tentacle = stream_client()
    with client, client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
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
    assert tentacle.native_sessions == {}


@pytest.mark.parametrize("history", ["live", "replay", "partial"])
@pytest.mark.parametrize("boundary", ["completed", "cancelled", "disconnect"])
def test_uploaded_turn_enters_reflex_only_when_live(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    history: str,
    boundary: str,
) -> None:
    records = [parent_metadata(), *TURN_A]
    if boundary == "cancelled":
        records[-1] = event(3, "turn_aborted", turn_id="turn-a")
    elif boundary == "disconnect":
        records = records[:-1]
    catchup = 0
    if history == "replay":
        catchup = sum(len(line_bytes(record)) for record in records)
    elif history == "partial":
        catchup = sum(len(line_bytes(record)) for record in records[:3])
    client, tentacle = stream_client(storage=tmp_path)
    monkeypatch.setattr(
        tentacle.octomate.invocations,
        "invoke",
        Mock(side_effect=AssertionError("launched agent")),
    )
    host = tentacle.octomate
    key = ThreadKey.model_validate(SESSION_ADDRESS)
    expected_live = history != "replay" or boundary == "disconnect"

    async def kicks() -> list[Kick]:
        async with async_session() as session:
            return list(await session.list(Kick, limit=None))

    with client, ExitStack() as subscriptions:
        assert client.portal is not None
        live = subscriptions.enter_context(
            client.portal.wrap_async_context_manager(
                host.nerves.events.subscribe(ThreadTopic(key))
            )
        )
        with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
            hello = StreamHello.model_validate_json(hello_json())
            hello.catchup_end = catchup
            websocket.send_text(hello.model_dump_json())
            welcome = StreamWelcome.model_validate_json(websocket.receive_text())
            for _, start, end, line in frames(records):
                websocket.send_text(
                    StreamLine(
                        conversation_id=welcome.conversation_id,
                        start=start,
                        end=end,
                        line=line,
                    ).model_dump_json()
                )
            if boundary == "cancelled" and expected_live:
                StreamFinalize.model_validate_json(websocket.receive_text())
            upload_transcript(
                websocket, welcome.conversation_id, b"".join(map(line_bytes, records))
            )
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()
        impulses = held(live)
        results = [
            (item.event.output, item.replay)
            for item in impulses
            if isinstance(item.event, RunResultEvent)
        ]
        assert results == (
            [] if boundary == "disconnect" else [("first answer", history == "replay")]
        )
        events = [impulse.event for impulse in impulses if not impulse.replay]
        awakes = [item for item in events if isinstance(item, ReflexAwakeEvent)]
        sleeps = [item for item in events if isinstance(item, ReflexAsleepEvent)]
        assert len(awakes) == len(sleeps) == int(expected_live)
        if expected_live:
            assert sleeps[0].outcome == (
                "cancelled" if boundary != "completed" else "completed"
            )
            starts = [item for item in events if isinstance(item, RunStartedEvent)]
            ends = [item for item in events if isinstance(item, RunEndedEvent)]
            assert len(starts) == len(ends) == 1
            assert starts[0].external
            assert ends[0].external
        recorded = client.portal.call(kicks)
        assert len(recorded) == int(expected_live)
        assert key not in host.active_reflexes
        assert not tentacle.siphon.reflexes
        assert not host.gateway.sessions
        assert not tentacle.session_tailer.sessions


def test_one_upload_can_run_two_sequential_reflexes(tmp_path: Path) -> None:
    client, tentacle = stream_client(storage=tmp_path)
    host = tentacle.octomate
    key = ThreadKey.model_validate(SESSION_ADDRESS)
    with client, ExitStack() as subscriptions:
        assert client.portal is not None
        live = subscriptions.enter_context(
            client.portal.wrap_async_context_manager(
                host.nerves.events.subscribe(ThreadTopic(key))
            )
        )
        with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = StreamWelcome.model_validate_json(websocket.receive_text())
            records = [parent_metadata(), *TURN_A, *TURN_B]
            for _, start, end, line in frames(records):
                websocket.send_text(
                    StreamLine(
                        conversation_id=welcome.conversation_id,
                        start=start,
                        end=end,
                        line=line,
                    ).model_dump_json()
                )
            upload_transcript(
                websocket, welcome.conversation_id, b"".join(map(line_bytes, records))
            )
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()
        lifecycle = [
            item.event.event_kind
            for item in held(live)
            if isinstance(
                item.event,
                ReflexAwakeEvent | RunStartedEvent | RunEndedEvent | ReflexAsleepEvent,
            )
        ]
        assert (
            lifecycle
            == ["reflex_awake", "run_started", "run_ended", "reflex_asleep"] * 2
        )
        assert key not in host.active_reflexes
        assert not tentacle.siphon.reflexes


def test_peer_disconnect_settles_observation_without_committing_run(
    tmp_path: Path,
) -> None:
    client, tentacle = stream_client(storage=tmp_path)
    host = tentacle.octomate
    key = ThreadKey.model_validate(SESSION_ADDRESS)

    async def verify_ledger() -> None:
        async with async_session() as session:
            assert await session.count(ExternalAgentRun) == 0
            [kick] = await session.list(Kick, limit=None)
            assert kick.outcome == "cancelled"

    with client, ExitStack() as subscriptions:
        assert client.portal is not None
        live = subscriptions.enter_context(
            client.portal.wrap_async_context_manager(
                host.nerves.events.subscribe(ThreadTopic(key))
            )
        )

        async def settled_events() -> list[Impulse]:
            events: list[Impulse] = []
            async with asyncio.timeout(2):
                while True:
                    impulse = await live.receive()
                    events.append(impulse)
                    if isinstance(impulse.event, ReflexAsleepEvent):
                        return events

        with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = StreamWelcome.model_validate_json(websocket.receive_text())
            records = [parent_metadata(), *TURN_A[:-1]]
            for _, start, end, line in frames(records):
                websocket.send_text(
                    StreamLine(
                        conversation_id=welcome.conversation_id,
                        start=start,
                        end=end,
                        line=line,
                    ).model_dump_json()
                )
            upload_transcript(
                websocket, welcome.conversation_id, b"".join(map(line_bytes, records))
            )
            websocket.close()
            events = client.portal.call(settled_events)
        ends = [item.event for item in events if isinstance(item.event, RunEndedEvent)]
        assert len(ends) == 1
        assert ends[0].outcome == "cancelled"
        client.portal.call(verify_ledger)
        assert key not in host.active_reflexes
        assert not tentacle.siphon.reflexes
        assert not host.gateway.sessions
        assert not tentacle.session_tailer.sessions


def test_snapshot_upload_spools_to_disk_and_fast_skips_once_backfill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(streaming_files, "SNAPSHOT_SPOOL_MAX_SIZE", 32)
    client, tentacle = stream_client(storage=tmp_path)
    records = [parent_metadata(), *TURN_A]
    data = b"".join(map(line_bytes, records))
    assert len(data) > 32

    with client:
        with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(
                StreamHello(
                    protocol=STREAM_PROTOCOL,
                    session_id=SESSION_ID,
                    transcript_path=str(CLIENT_PATH),
                    first_line=json.dumps(records[0]),
                    catchup_end=len(data),
                    once=True,
                ).model_dump_json()
            )
            welcome = StreamWelcome.model_validate_json(websocket.receive_text())
            for _, start, end, line in frames(records):
                websocket.send_text(
                    StreamLine(
                        conversation_id=welcome.conversation_id,
                        start=start,
                        end=end,
                        line=line,
                    ).model_dump_json()
                )
            upload_transcript(websocket, welcome.conversation_id, data)
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()

        # Re-connecting with once=True must skip reading/decompressing the stored snapshot.
        monkeypatch.setattr(
            tentacle.deps.files,
            "content",
            Mock(
                side_effect=AssertionError("fast-skip should not read stored content")
            ),
        )
        with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(
                StreamHello(
                    protocol=STREAM_PROTOCOL,
                    session_id=SESSION_ID,
                    transcript_path=str(CLIENT_PATH),
                    first_line=json.dumps(records[0]),
                    catchup_end=len(data),
                    once=True,
                ).model_dump_json()
            )
            welcome = StreamWelcome.model_validate_json(websocket.receive_text())
            assert welcome.offsets == {welcome.conversation_id: len(data)}
            assert welcome.transcript is None
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()


def test_once_backfill_preserves_historical_updated_at_and_coalesces_notifications(
    tmp_path: Path,
) -> None:
    client, tentacle = stream_client(storage=tmp_path)
    host = tentacle.octomate
    key = ThreadKey.model_validate(SESSION_ADDRESS)
    records = [parent_metadata(), *TURN_A, *TURN_B]
    data = b"".join(map(line_bytes, records))

    async def load_owner() -> User:
        async with async_session() as session:
            [owner] = await session.list(User, limit=None)
            return owner

    async def load_thread() -> Thread:
        thread = await host.threads.get(key, with_messages=False)
        assert thread is not None
        return thread

    with client, ExitStack() as subscriptions:
        assert client.portal is not None
        owner = client.portal.call(load_owner)
        live_thread = subscriptions.enter_context(
            client.portal.wrap_async_context_manager(
                host.nerves.events.subscribe(ThreadTopic(key))
            )
        )
        live_user = subscriptions.enter_context(
            client.portal.wrap_async_context_manager(
                host.nerves.events.subscribe(UserTopic(owner.id))
            )
        )

        with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(
                StreamHello(
                    protocol=STREAM_PROTOCOL,
                    session_id=SESSION_ID,
                    transcript_path=str(CLIENT_PATH),
                    first_line=json.dumps(records[0]),
                    catchup_end=len(data),
                    once=True,
                ).model_dump_json()
            )
            welcome = StreamWelcome.model_validate_json(websocket.receive_text())
            for _, start, end, line in frames(records):
                websocket.send_text(
                    StreamLine(
                        conversation_id=welcome.conversation_id,
                        start=start,
                        end=end,
                        line=line,
                    ).model_dump_json()
                )
            upload_transcript(websocket, welcome.conversation_id, data)
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()

        assert held(live_thread) == []
        user_events = [impulse.event for impulse in held(live_user)]
        recorded = [
            item for item in user_events if isinstance(item, ThreadMessageRecordedEvent)
        ]
        titled = [
            item for item in user_events if isinstance(item, ThreadTitleChangedEvent)
        ]
        assert len(recorded) == 1
        assert len(titled) == 1
        thread = client.portal.call(load_thread)
        expected_ts = datetime(2026, 7, 16, 10, 0, 6, tzinfo=UTC)
        assert thread.updated_at == expected_ts
        assert recorded[0].updated_at == expected_ts
        assert titled[0].updated_at == expected_ts

        # Re-importing an already-synced session publishes no notifications at all.
        with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(
                StreamHello(
                    protocol=STREAM_PROTOCOL,
                    session_id=SESSION_ID,
                    transcript_path=str(CLIENT_PATH),
                    first_line=json.dumps(records[0]),
                    catchup_end=len(data),
                    once=True,
                ).model_dump_json()
            )
            StreamWelcome.model_validate_json(websocket.receive_text())
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()
        assert held(live_thread) == []
        assert held(live_user) == []

        # A trailing unclosed turn during once=True must not wake a live reflex.
        incomplete_id = "incomplete-once-session"
        incomplete_key = ThreadKey(
            channel_tentacle_id="codex", chat_type="thread", chat_id=incomplete_id
        )
        incomplete_live = subscriptions.enter_context(
            client.portal.wrap_async_context_manager(
                host.nerves.events.subscribe(ThreadTopic(incomplete_key))
            )
        )
        incomplete_records = [parent_metadata(), *TURN_A[:-1]]
        incomplete_data = b"".join(map(line_bytes, incomplete_records))
        with client.websocket_connect(CODEX_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(
                StreamHello(
                    protocol=STREAM_PROTOCOL,
                    session_id=incomplete_id,
                    transcript_path=str(CLIENT_PATH),
                    first_line=json.dumps(incomplete_records[0]),
                    catchup_end=len(incomplete_data),
                    once=True,
                ).model_dump_json()
            )
            welcome = StreamWelcome.model_validate_json(websocket.receive_text())
            for _, start, end, line in frames(incomplete_records):
                websocket.send_text(
                    StreamLine(
                        conversation_id=welcome.conversation_id,
                        start=start,
                        end=end,
                        line=line,
                    ).model_dump_json()
                )
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()
        assert held(incomplete_live) == []
        assert incomplete_key not in host.active_reflexes
