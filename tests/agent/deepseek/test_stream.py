"""Remote dsh event ingest: framed history entries over the stream endpoint,
assembled by the same tailer the feed tests drive directly. dsh turns close on
their own `turn/end` lines, so nothing commits at a connection boundary, and a
reconnect resumes at the seq after the committed floor — the offsets are event
seqs, not bytes, because the client reads its dsh gateway rather than a file."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncGenerator
from contextlib import ExitStack, asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from octomate_cli.tentacles.deepseek import DEEPSEEK_HOOK_PATH, DEEPSEEK_STREAM_PATH
from octomate_protocol.stream import (
    STREAM_PROTOCOL,
    StreamEof,
    StreamFinalize,
    StreamHello,
    StreamLine,
    StreamWelcome,
    server_message_adapter,
)
from pydantic import UUID7, ByteSize, SecretStr
from pydantic_ai.messages import ModelRequest, UserPromptPart
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import OctomateConfig
from octomate.config.agents import DeepseekConfig
from octomate.database import async_session
from octomate.events import (
    ReflexAsleepEvent,
    RunEndedEvent,
    RunErrorEvent,
    RunResultEvent,
    RunStartedEvent,
)
from octomate.nerve import ThreadTopic
from octomate.schemas.conversation import Conversation
from octomate.schemas.segments import StoredFileData, TextSegment
from octomate.schemas.thread import Kick, Thread, ThreadKey
from octomate.schemas.user import User
from octomate.tentacles.deepseek import DeepseekTentacle
from octomate.types.json import JsonObject
from tests.agent.deepseek.test_native_ingest import (
    LOG_LABEL,
    SESSION_ADDRESS,
    SESSION_ID,
    ev,
    turn_events,
)
from tests.support.managers import a_loaded_thread, a_thread
from tests.support.nerve import held
from tests.support.users import a_api_key, a_user, auth_config

SECRET = SecretStr("the-hook-secret")
AUTH = {"Authorization": f"Bearer {SECRET.get_secret_value()}"}


@pytest.fixture(autouse=True)
async def db(in_memory_engine: AsyncEngine) -> None:
    return


def stream_client() -> tuple[TestClient, DeepseekTentacle]:
    octomate = Octomate(config=OctomateConfig(auth=auth_config()))
    tentacle = octomate.connect(
        DeepseekTentacle(
            octomate,
            auth=octomate.auth,
            habitats=octomate.habitats["native"],
            config=DeepseekConfig(),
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
        transcript_path=str(LOG_LABEL),
        cwd="/work/repo",
    ).model_dump_json()


def line_json(conversation_id: UUID7, event: JsonObject) -> str:
    seq = event["seq"]
    assert isinstance(seq, int)
    return StreamLine(
        conversation_id=conversation_id,
        start=seq,
        end=seq + 1,
        line=json.dumps({"event": event}),
    ).model_dump_json()


def test_the_stream_authenticates_like_the_hook_routers() -> None:
    client, _ = stream_client()
    with pytest.raises(WebSocketDenialResponse) as denial:
        with client.websocket_connect(DEEPSEEK_STREAM_PATH):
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
        Mock(side_effect=RuntimeError("storage failed"))
        if failure == "feed_remote"
        else AsyncMock(side_effect=RuntimeError("storage failed")),
    )
    with (
        client,
        client.websocket_connect(DEEPSEEK_STREAM_PATH, headers=AUTH) as websocket,
    ):
        websocket.send_text(hello_json())
        if failure != "attach_remote":
            welcome = StreamWelcome.model_validate_json(websocket.receive_text())
            websocket.send_text(
                line_json(welcome.conversation_id, ev(0, "turn/start", {"turn": 1}))
            )
        with pytest.raises(WebSocketDisconnect) as disconnect:
            websocket.receive_text()
        assert disconnect.value.code == 1011
        assert disconnect.value.reason == "transcript sync failed"

    assert tentacle.session_tailer.sessions == {}
    assert tentacle.native_sessions == {}
    assert "storage failed" in caplog.text


@pytest.mark.parametrize(
    ("reason", "outcome"),
    [
        ("completed", "completed"),
        ("interrupted", "cancelled"),
        ("error", "failed"),
        ("unfinished", "cancelled"),
    ],
)
def test_entries_flow_over_the_socket_and_the_next_connect_resumes(
    reason: str, outcome: str
) -> None:
    """End to end through the endpoint: hello/welcome, framed entries, eof, and
    the server's close. The next connect is welcomed at the seq after the
    committed turn — the client re-reads its gateway from there."""
    client, tentacle = stream_client()

    key = ThreadKey.model_validate(SESSION_ADDRESS)
    with client, ExitStack() as subscriptions:
        assert client.portal is not None
        live = subscriptions.enter_context(
            client.portal.wrap_async_context_manager(
                tentacle.octomate.nerves.events.subscribe(ThreadTopic(key))
            )
        )
        with client.websocket_connect(DEEPSEEK_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = server_message_adapter.validate_json(websocket.receive_text())
            assert isinstance(welcome, StreamWelcome)
            assert welcome.offsets == {welcome.conversation_id: 0}
            records = turn_events(
                1, 0, "streamed ask", "streamed answer", reason=reason
            )
            if reason == "unfinished":
                records.pop()
            for event in records:
                websocket.send_text(line_json(welcome.conversation_id, event))
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect) as closed:
                websocket.receive_text()
            assert closed.value.code == 1000

        impulses = held(live)
        events = [item.event for item in impulses]
        assert events[0].event_kind == "reflex_awake"
        [start] = [event for event in events if isinstance(event, RunStartedEvent)]
        [end] = [event for event in events if isinstance(event, RunEndedEvent)]
        [sleep] = [event for event in events if isinstance(event, ReflexAsleepEvent)]
        assert start.external
        assert end.external
        assert end.outcome == sleep.outcome == outcome
        results = [event for event in events if isinstance(event, RunResultEvent)]
        if reason == "unfinished":
            assert not results
            assert end.thread_message_id is None
        else:
            [result] = results
            assert result.output == "streamed answer"
            assert result.usage.input_tokens == 10
            assert end.thread_message_id is not None
            assert events.index(result) < events.index(end) < events.index(sleep)
        assert all(impulse.address == SESSION_ADDRESS for impulse in impulses)
        assert all(impulse.origin == key for impulse in impulses)
        assert not tentacle.octomate.active_reflexes
        with client.websocket_connect(DEEPSEEK_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = server_message_adapter.validate_json(websocket.receive_text())
            assert isinstance(welcome, StreamWelcome)
            assert welcome.offsets == {
                welcome.conversation_id: 0 if reason == "unfinished" else 4
            }


@pytest.mark.parametrize(("provider", "limit"), [(False, 12), (True, 12), (True, 11)])
def test_attachment_only_prompt_keeps_files_in_prompt_order(
    provider: bool, limit: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, tentacle = stream_client()
    feed = Mock(wraps=tentacle.session_tailer.feed_remote)
    monkeypatch.setattr(tentacle.session_tailer, "feed_remote", feed)
    app = tentacle.octomate
    app.config.attachments.max_message_size = ByteSize(8)
    app.config.attachments.max_file_size = ByteSize(limit)
    app.config.attachments.max_files_per_message = 4 if provider else 2
    image, document = b"raw picture", b"file content"
    image_id = "sha256:" + hashlib.sha256(image).hexdigest()
    file_id = "sha256:" + hashlib.sha256(document).hexdigest()
    events = turn_events(1, 0, "", "done")
    events[1]["data"] = {
        "source": {"kind": "user"},
        "content": [
            {
                "type": "image",
                "attachment": {
                    "attachmentId": image_id,
                    "bytes": len(image),
                    "mediaType": "image/png",
                    "width": 1,
                    "height": 1,
                },
            },
            {"type": "image", "mediaType": "image/png", "data": "bGVnYWN5"},
            {
                "type": "video",
                "mediaType": "video/mp4",
                "name": "movie.mp4",
                "data": "dmlkZW8=",
            },
            {
                "type": "file",
                "attachment": {
                    "attachmentId": file_id,
                    "bytes": len(document),
                    "name": "notes.txt",
                },
            },
        ],
    }

    async def verify(conversation_id: UUID7) -> None:
        async with async_session() as session:
            [owner] = await session.list(User)
        thread = await a_loaded_thread(
            app.threads, ThreadKey.model_validate(SESSION_ADDRESS)
        )
        [row] = [item for item in thread.messages if item.direction == "inbound"]
        ids = [
            part.data.file_id
            for part in row.segments
            if isinstance(part.data, StoredFileData)
        ]
        expected = [b"legacy", b"video"]
        if provider:
            expected.insert(0, image)
            if len(document) <= limit:
                expected.append(document)
            else:
                assert feed.call_args_list[1].kwargs["files"] == {image_id: image}
        assert [await app.files.read(key, owner_id=owner.id) for key in ids] == expected
        if provider and len(document) <= limit:
            assert (await app.files.get(ids[-1], owner_id=owner.id)).name == "notes.txt"
        else:
            segment = row.segments[0]
            assert isinstance(segment, TextSegment)
            assert "annotations" in segment.data
            assert [ref.path for ref in segment.data["annotations"].references] == (
                ["notes.txt"] if provider else ["Attachment 1", "notes.txt"]
            )
        prompt, _ = await app.conversations.history(conversation_id)
        assert prompt.metadata
        assert prompt.metadata["attachment_ids"] == list(map(str, ids))
        assert "bGVnYWN5" not in json.dumps(prompt.metadata)
        assert "dmlkZW8=" not in json.dumps(prompt.metadata)

    with client:
        assert client.portal is not None
        with client.websocket_connect(DEEPSEEK_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = StreamWelcome.model_validate_json(websocket.receive_text())
            assert welcome.max_file_size == limit
            assert welcome.max_files_per_message == (4 if provider else 2)
            for event in events:
                line = StreamLine.model_validate_json(
                    line_json(welcome.conversation_id, event)
                )
                if event["type"] == "user/message" and provider:
                    line.attachment_sizes = {
                        file_id: len(document),
                        image_id: len(image),
                    }
                websocket.send_text(line.model_dump_json())
                if line.attachment_sizes:
                    websocket.send_bytes(document[:2])
                    websocket.send_bytes(document[2:])
                    websocket.send_bytes(image)
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect) as closed:
                websocket.receive_text()
            assert closed.value.code == 1000
        client.portal.call(verify, welcome.conversation_id)


@pytest.mark.parametrize("provider_count", [0, 1, 2])
def test_excess_attachments_preserve_prompt_and_next_turn(
    provider_count: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, tentacle = stream_client()
    tentacle.files.attachments.max_files_per_message = 1
    feed = Mock(wraps=tentacle.session_tailer.feed_remote)
    monkeypatch.setattr(tentacle.session_tailer, "feed_remote", feed)
    first = "sha256:" + hashlib.sha256(b"one").hexdigest()
    second = "sha256:" + hashlib.sha256(b"two").hexdigest()
    events = turn_events(1, 0, "keep this", "done")
    events[1]["data"] = {
        "content": [
            {"type": "text", "text": "keep this"},
            {
                "type": "file",
                "attachment": {"attachmentId": first, "bytes": 3, "name": "one.txt"},
            }
            if provider_count
            else {
                "type": "file",
                "mediaType": "text/plain",
                "name": "one.txt",
                "data": "b25l",
            },
            {"type": "image", "mediaType": "image/png", "data": "YWJj"}
            if provider_count < 2
            else {"type": "file", "attachment": {"attachmentId": second, "bytes": 3}},
        ]
    }
    events.extend(turn_events(2, 4, "next", "ready"))

    async def verify() -> None:
        thread = await a_loaded_thread(
            tentacle.octomate.threads, ThreadKey.model_validate(SESSION_ADDRESS)
        )
        prompts = [row for row in thread.messages if row.direction == "inbound"]
        assert [row.message_text for row in prompts] == ["keep this", "next"]
        [segment] = prompts[0].segments
        assert isinstance(segment, TextSegment)
        assert "annotations" in segment.data
        refs = segment.data["annotations"].references
        assert [ref.path for ref in refs] == ["one.txt", "Attachment 2"]
        assert all(ref.note == "Attachment count limit exceeded." for ref in refs)

    with client:
        assert client.portal is not None
        with client.websocket_connect(DEEPSEEK_STREAM_PATH, headers=AUTH) as ws:
            ws.send_text(hello_json())
            welcome = StreamWelcome.model_validate_json(ws.receive_text())
            assert welcome.max_files_per_message == 1
            for event in events:
                line = StreamLine.model_validate_json(
                    line_json(welcome.conversation_id, event)
                )
                if event["seq"] == 1:
                    line.attachment_sizes = dict.fromkeys(
                        [first, second][:provider_count], 3
                    )
                ws.send_text(line.model_dump_json())
                if first in line.attachment_sizes:
                    ws.send_bytes(b"o")
                    ws.send_bytes(b"ne")
                if second in line.attachment_sizes:
                    ws.send_bytes(b"two")
            ws.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_text()
            assert closed.value.code == 1000
        assert feed.call_args_list[1].kwargs["files"] == {}
        client.portal.call(verify)


@pytest.mark.parametrize("chunk", [b"bad", b"too large", b""])
def test_invalid_attachment_keeps_the_resume_position(chunk: bytes) -> None:
    client, _ = stream_client()
    with client:
        with client.websocket_connect(DEEPSEEK_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = StreamWelcome.model_validate_json(websocket.receive_text())
            key = "sha256:" + hashlib.sha256(b"png").hexdigest()
            line = StreamLine(
                conversation_id=welcome.conversation_id,
                start=0,
                end=1,
                line=json.dumps({"event": ev(0, "user/message", {})}),
                attachment_sizes={key: 3},
            )
            websocket.send_text(line.model_dump_json())
            websocket.send_bytes(chunk)
            with pytest.raises(WebSocketDisconnect) as closed:
                websocket.receive_text()
            assert closed.value.code == 1008
            assert "attachment" in closed.value.reason
        with client.websocket_connect(DEEPSEEK_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            resumed = StreamWelcome.model_validate_json(websocket.receive_text())
            assert resumed.offsets == {welcome.conversation_id: 0}


def test_failed_turn_does_not_break_the_upload() -> None:
    client, tentacle = stream_client()
    key = ThreadKey.model_validate(SESSION_ADDRESS)

    async def kicks() -> list[Kick]:
        async with async_session() as session:
            return list(await session.list(Kick, limit=None))

    with client:
        assert client.portal is not None
        with (
            client.portal.wrap_async_context_manager(
                tentacle.octomate.nerves.events.subscribe(ThreadTopic(key))
            ) as live,
            client.websocket_connect(DEEPSEEK_STREAM_PATH, headers=AUTH) as websocket,
        ):
            websocket.send_text(hello_json())
            welcome = StreamWelcome.model_validate_json(websocket.receive_text())
            for event in [
                *turn_events(1, 0, "first", "partial", reason="error"),
                *turn_events(2, 4, "next", "done"),
            ]:
                websocket.send_text(line_json(welcome.conversation_id, event))
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect) as closed:
                websocket.receive_text()
            assert closed.value.code == 1000
            events = [item.event for item in held(live)]
        assert not any(isinstance(event, RunErrorEvent) for event in events)
        assert [
            event.outcome for event in events if isinstance(event, ReflexAsleepEvent)
        ] == ["failed", "completed"]
        assert [
            event.output for event in events if isinstance(event, RunResultEvent)
        ] == ["partial", "done"]
        recorded = sorted(client.portal.call(kicks), key=lambda kick: kick.woke_at)
        assert [kick.outcome for kick in recorded] == ["failed", "completed"]


def test_a_stop_over_the_hook_pipe_drains_the_socket() -> None:
    """End to end: the `Stop` hook returns at once (dsh's stopping seam blocks
    on it), the detached settle waits for the streamed close to commit, and the
    finalize reaches the socket for the client's final drain and `eof`."""
    client, _ = stream_client()

    with client:
        with client.websocket_connect(DEEPSEEK_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = StreamWelcome.model_validate_json(websocket.receive_text())
            events = turn_events(1, 0, "stopping ask", "stopped answer")
            for event in events[:-1]:
                websocket.send_text(line_json(welcome.conversation_id, event))
            posted = client.post(
                DEEPSEEK_HOOK_PATH,
                json={"hook_event_name": "Stop", "session_id": SESSION_ID},
                headers=AUTH,
            )
            assert posted.status_code == 200
            # The seam released and dsh flushed the close; the stream ships it.
            websocket.send_text(line_json(welcome.conversation_id, events[-1]))
            relayed = server_message_adapter.validate_json(websocket.receive_text())
            assert isinstance(relayed, StreamFinalize)
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()


def test_a_stale_protocol_is_refused_loudly() -> None:
    client, _ = stream_client()
    with (
        client,
        client.websocket_connect(DEEPSEEK_STREAM_PATH, headers=AUTH) as websocket,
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
            await a_thread(), agent_tentacle_id="deepseek"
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
        with client.websocket_connect(DEEPSEEK_STREAM_PATH, headers=AUTH) as websocket:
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
            for event in ("UserPromptSubmit", "Stop"):
                posted = client.post(
                    DEEPSEEK_HOOK_PATH,
                    json={"hook_event_name": event, "session_id": SESSION_ID},
                    headers=AUTH,
                )
                assert posted.status_code == 200
                assert posted.json() == {}
            with client.websocket_connect(
                DEEPSEEK_STREAM_PATH, headers=AUTH
            ) as websocket:
                websocket.send_text(hello_json())
                welcome = server_message_adapter.validate_json(websocket.receive_text())
                assert isinstance(welcome, StreamWelcome)
                websocket.send_text(StreamEof().model_dump_json())
                with pytest.raises(WebSocketDisconnect):
                    websocket.receive_text()
            assert client.portal is not None
            assert len(client.portal.call(native_threads)) == 1

        assert tentacle.driven_sessions == {}
        posted = client.post(
            DEEPSEEK_HOOK_PATH,
            json={"hook_event_name": "UserPromptSubmit", "session_id": SESSION_ID},
            headers=AUTH,
        )
        assert posted.status_code == 200
        assert len(client.portal.call(native_threads)) == 1
        with client.websocket_connect(DEEPSEEK_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = server_message_adapter.validate_json(websocket.receive_text())
            assert isinstance(welcome, StreamWelcome)
            websocket.send_text(StreamEof().model_dump_json())
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()


@pytest.mark.parametrize(
    "eof",
    [True, False],
    ids=["eof", "line"],
)
async def test_an_accepted_stream_continues_when_the_session_becomes_driven(
    eof: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, tentacle = stream_client()
    fed = Mock(wraps=tentacle.session_tailer.feed_remote)
    monkeypatch.setattr(tentacle.session_tailer, "feed_remote", fed)

    with client:
        with client.websocket_connect(DEEPSEEK_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = server_message_adapter.validate_json(websocket.receive_text())
            assert isinstance(welcome, StreamWelcome)
            assert tentacle.native_sessions == {SESSION_ID: 1}
            async with tentacle.driving(SESSION_ID):
                if not eof:
                    websocket.send_text(
                        line_json(
                            welcome.conversation_id, ev(0, "turn/start", {"turn": 1})
                        )
                    )
                websocket.send_text(StreamEof().model_dump_json())
                with pytest.raises(WebSocketDisconnect) as disconnect:
                    websocket.receive_text()
                assert disconnect.value.code == 1000
        assert tentacle.session_tailer.sessions == {}
        assert tentacle.native_sessions == {}

    assert fed.call_count == int(not eof)


def test_native_session_counts_overlap_and_release_on_eof_and_disconnect() -> None:
    client, tentacle = stream_client()
    with client:
        with client.websocket_connect(DEEPSEEK_STREAM_PATH, headers=AUTH) as first:
            first.send_text(hello_json())
            welcome = server_message_adapter.validate_json(first.receive_text())
            assert isinstance(welcome, StreamWelcome)
            assert tentacle.native_sessions == {SESSION_ID: 1}
            with client.websocket_connect(DEEPSEEK_STREAM_PATH, headers=AUTH) as second:
                second.send_text(hello_json())
                welcome = server_message_adapter.validate_json(second.receive_text())
                assert isinstance(welcome, StreamWelcome)
                assert tentacle.native_sessions == {SESSION_ID: 2}
                second.send_text(StreamEof().model_dump_json())
                with pytest.raises(WebSocketDisconnect) as disconnect:
                    second.receive_text()
                assert disconnect.value.code == 1000
            assert tentacle.native_sessions == {SESSION_ID: 1}
        assert tentacle.native_sessions == {}


def test_a_seq_gap_closes_for_resync() -> None:
    """A gap means entries were lost; the close makes the client reconnect and
    re-ask where to resume, instead of the server assembling a mis-framed turn."""
    client, _ = stream_client()
    with (
        client,
        client.websocket_connect(DEEPSEEK_STREAM_PATH, headers=AUTH) as websocket,
    ):
        websocket.send_text(hello_json())
        welcome = StreamWelcome.model_validate_json(websocket.receive_text())
        websocket.send_text(
            StreamLine(
                conversation_id=welcome.conversation_id, start=5, end=6, line="{}"
            ).model_dump_json()
        )
        with pytest.raises(WebSocketDisconnect) as disconnect:
            websocket.receive_text()
    assert disconnect.value.code == 4000
    assert "seq gap" in (disconnect.value.reason or "")


def test_a_labeled_line_is_refused() -> None:
    """A dsh session streams as one event sequence; a line keyed to a sibling
    file is another agent's protocol."""
    client, _ = stream_client()
    with (
        client,
        client.websocket_connect(DEEPSEEK_STREAM_PATH, headers=AUTH) as websocket,
    ):
        websocket.send_text(hello_json())
        websocket.receive_text()  # welcome
        websocket.send_text(
            StreamLine(
                conversation_id=uuid7(), start=0, end=1, line="{}"
            ).model_dump_json()
        )
        with pytest.raises(WebSocketDisconnect) as disconnect:
            websocket.receive_text()
    assert disconnect.value.code == 1008
