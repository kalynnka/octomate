"""Native display history survives upload boundaries and client-only paths."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import anyio
import opendal
import pytest
from anyio.abc import ObjectSendStream
from fastapi import FastAPI, UploadFile
from fastapi.testclient import TestClient
from octomate_protocol.stream import (
    STREAM_PROTOCOL,
    StreamEof,
    StreamHello,
    StreamLine,
    StreamSnapshotStart,
    StreamSnapshotStored,
    StreamWelcome,
)
from octomate_protocol.zcode_history import (
    TABLES,
    CompactBoundary,
    CompactionHistory,
    NativeHistory,
)
from octomate_protocol.zcode_observe import Observation
from pydantic import JsonValue, ValidationError
from pydantic_ai.messages import ModelResponse, TextPart
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.websockets import WebSocketDisconnect
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import OctomateConfig, ZcodeConfig
from octomate.config.habitat import SrtHabitatConfig
from octomate.database import async_session
from octomate.events import RunEndedEvent
from octomate.habitat.srt import SrtHabitat
from octomate.managers.files import FileManager
from octomate.schemas.compactions import Compaction
from octomate.schemas.runs import ExternalAgentRun
from octomate.schemas.thread import ThreadKey
from octomate.tentacles.zcode import ZcodeTentacle
from octomate.tentacles.zcode_native import ObservedSession
from tests.support.invocations import a_native_invocation
from tests.support.managers import a_project, a_registry, a_thread
from tests.support.users import a_api_key, a_user, an_owned_profile, auth_config

AUTH = {"Authorization": "Bearer zcode-native-test"}


@pytest.fixture(autouse=True)
async def db(in_memory_engine: AsyncEngine) -> None:
    return


@pytest.fixture
def native(tmp_path: Path) -> tuple[TestClient, ZcodeTentacle]:
    app = Octomate(
        config=OctomateConfig(
            auth=auth_config(), habitats={"confined": SrtHabitatConfig()}
        )
    )
    app.files = FileManager(storage=opendal.AsyncOperator("fs", root=str(tmp_path)))
    agent = app.connect(
        ZcodeTentacle(
            "zcode",
            app,
            config=ZcodeConfig(command="unused", habitat="confined"),
            auth=app.auth,
            habitats=app.habitats["confined"],
        )
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        owner = await a_user()
        await a_api_key(owner, "zcode-native-test")
        other = await a_user("other")
        await a_api_key(other, "other-native-test")
        yield

    app.router.lifespan_context = lifespan
    return TestClient(app), agent


def snapshot(
    text: str = "hello",
    *,
    state: str = "completedSuccess",
    epoch: str = "one",
    revision: int = 1,
    kind: str = "snapshot",
) -> str:
    base: dict[str, JsonValue] = {"turnId": "turn-one", "createdAt": 1780000000000}
    rows = [
        {
            **base,
            "rowId": 1,
            "kind": "turnHeader",
            "state": state,
            "startedAt": 1780000000000,
        },
        {
            **base,
            "rowId": 2,
            "kind": "userInput",
            "text": "hello?",
            "origin": "realUser",
        },
        {
            **base,
            "rowId": 3,
            "kind": "assistantText",
            "state": "complete" if state != "running" else "streaming",
            "text": text,
        },
    ]
    return Observation.model_validate(
        {
            "source": "desktop",
            "session_id": "sess-one",
            "cwd": "/client-only/project",
            "kind": kind,
            "log_epoch": epoch,
            "revision": revision,
            "rows": rows,
        }
    ).model_dump_json(by_alias=True)


async def runs() -> list[ExternalAgentRun]:
    async with async_session() as session:
        return list(await session.list(ExternalAgentRun, limit=None))


def test_upload_resume_same_revision_epoch_and_idempotence(
    native: tuple[TestClient, ZcodeTentacle],
) -> None:
    client, agent = native
    records = [
        snapshot("h", state="running"),
        snapshot("hel", state="running", kind="rows"),
        snapshot("hello", epoch="two"),
        snapshot("hello", epoch="two"),
    ]
    data = b""
    with client:
        assert client.get("/hooks/zcode/observer", headers=AUTH).status_code == 200
        for batch in (records[:2], records[2:]):
            with client.websocket_connect(
                "/hooks/zcode/stream", headers=AUTH
            ) as socket:
                socket.send_text(
                    StreamHello(
                        protocol=STREAM_PROTOCOL,
                        session_id="sess-one",
                        cwd="/client-only/project",
                        transcript_path="/unreadable/observations.jsonl",
                        client_version="test",
                        catchup_end=0,
                    ).model_dump_json()
                )
                welcome = StreamWelcome.model_validate_json(socket.receive_text())
                assert welcome.offsets[welcome.conversation_id] == len(data)
                start = len(data)
                for line in batch:
                    raw = line.encode() + b"\n"
                    socket.send_text(
                        StreamLine(
                            conversation_id=welcome.conversation_id,
                            start=len(data),
                            end=len(data) + len(raw),
                            line=line,
                        ).model_dump_json()
                    )
                    data += raw
                transfer = StreamSnapshotStart(
                    conversation_id=welcome.conversation_id,
                    transfer_id=uuid7(),
                    start=start,
                    end=len(data),
                )
                socket.send_text(transfer.model_dump_json())
                socket.send_bytes(data[start:])
                stored = StreamSnapshotStored.model_validate_json(socket.receive_text())
                assert stored.transfer_id == transfer.transfer_id
                assert client.portal is not None
                before_eof = client.portal.call(runs)
                assert (before_eof[0].end_offset is not None) == (batch == records[2:])
                socket.send_text(StreamEof().model_dump_json())
                with pytest.raises(WebSocketDisconnect):
                    socket.receive_text()
            assert client.portal is not None
            persisted = client.portal.call(runs)
            assert len(persisted) == 1
            assert persisted[0].native_turn_id == "turn-one"
            assert (persisted[0].end_offset is not None) == (batch == records[2:])
        part = persisted[0].messages[-1].parts[0]
        assert isinstance(part, TextPart)
        assert part.content == "hello"
        assert agent.native_running_threads == set()
        with client.websocket_connect(
            "/hooks/zcode/stream", headers={"Authorization": "Bearer other-native-test"}
        ) as socket:
            socket.send_text(
                StreamHello(
                    protocol=STREAM_PROTOCOL,
                    session_id="sess-one",
                    cwd="/client-only/project",
                    transcript_path="ignored",
                    client_version="test",
                ).model_dump_json()
            )
            with pytest.raises(WebSocketDisconnect) as denied:
                socket.receive_text()
            assert denied.value.code == 1008


@pytest.mark.parametrize("kind", ["rows", "unavailable"])
def test_partial_or_unavailable_never_settles(
    native: tuple[TestClient, ZcodeTentacle], kind: str
) -> None:
    client, _ = native
    line = snapshot(kind=kind)
    raw = line.encode() + b"\n"
    with (
        client,
        client.websocket_connect("/hooks/zcode/stream", headers=AUTH) as socket,
    ):
        socket.send_text(
            StreamHello(
                protocol=STREAM_PROTOCOL,
                session_id="sess-one",
                cwd="/client-only/project",
                transcript_path="ignored",
                client_version="test",
            ).model_dump_json()
        )
        welcome = StreamWelcome.model_validate_json(socket.receive_text())
        socket.send_text(
            StreamLine(
                conversation_id=welcome.conversation_id,
                start=0,
                end=len(raw),
                line=line,
            ).model_dump_json()
        )
        socket.send_text(
            StreamSnapshotStart(
                conversation_id=welcome.conversation_id,
                transfer_id=uuid7(),
                start=0,
                end=len(raw),
            ).model_dump_json()
        )
        socket.send_bytes(raw)
        socket.receive_text()
        socket.send_text(StreamEof().model_dump_json())
        with pytest.raises(WebSocketDisconnect):
            socket.receive_text()
        assert client.portal is not None
        assert all(run.end_offset is None for run in client.portal.call(runs))


async def test_turn_identity_cannot_overwrite_another_conversation(
    native: tuple[TestClient, ZcodeTentacle],
) -> None:
    _, agent = native
    first = await agent.conversations.ensure(
        await a_thread(), agent_tentacle_id="zcode"
    )
    second = await agent.conversations.ensure(
        await a_thread(), agent_tentacle_id="zcode"
    )
    await agent.conversations.record_external_run(
        first, "same-id", native_session_id="first"
    )
    with pytest.raises(ValueError, match="another conversation"):
        await agent.conversations.record_external_run(
            second, "same-id", native_session_id="second"
        )


@pytest.fixture
async def observed(
    native: tuple[TestClient, ZcodeTentacle],
) -> tuple[ZcodeTentacle, ObservedSession]:
    _, agent = native
    owner = await a_user("native-owner")
    sender = an_owned_profile("zcode", "native-owner", user=owner)
    await agent.authorize_native_session("sess-one", sender, cwd="/client-only/project")
    key = ThreadKey(channel_tentacle_id="zcode", chat_type="thread", chat_id="sess-one")
    thread = await agent.threads.ensure(key, native=True)
    conversation = await agent.conversations.ensure(
        thread.id, agent_tentacle_id="zcode", native=True
    )
    return agent, ObservedSession(
        conversation,
        key.address(sender.channel_user_id),
        sender,
        AsyncMock(spec=ObjectSendStream),
        0,
        cwd="/client-only/project",
    )


@pytest.mark.parametrize(
    ("terminal", "outcome"),
    [
        ("completedSuccess", "completed"),
        ("failed", "failed"),
        ("completedInterrupted", "cancelled"),
    ],
)
async def test_terminal_waits_for_durable_bytes_and_preserves_outcome(
    observed: tuple[ZcodeTentacle, ObservedSession],
    terminal: str,
    outcome: str,
) -> None:
    agent, state = observed
    record = Observation.model_validate_json(snapshot(state=terminal))
    await agent.native_observer.feed(state, record, 0, 100)
    await agent.native_observer.settle(state, 99)
    assert (await runs())[0].end_offset is None
    assert state.turns
    await agent.native_observer.settle(state, 100)
    assert (await runs())[0].end_offset == 100
    assert not state.turns
    assert isinstance(state.impulses, AsyncMock)
    events = [call.args[0].event for call in state.impulses.send.call_args_list]
    ended = [event for event in events if isinstance(event, RunEndedEvent)]
    assert len(ended) == 1
    assert ended[0].outcome == outcome


async def test_driven_product_identity_is_excluded_with_namespaced_storage(
    observed: tuple[ZcodeTentacle, ObservedSession],
) -> None:
    agent, state = observed
    driven = await agent.conversations.ensure(
        await a_thread(), agent_tentacle_id="zcode"
    )
    await agent.conversations.record_agent_run(
        driven,
        run_id="driven",
        messages=[ModelResponse(parts=[TextPart("driven answer")])],
        external_id="sess-one",
        native_turn_id="turn-one",
    )
    await agent.native_observer.feed(
        state, Observation.model_validate_json(snapshot()), 0, 100
    )
    await agent.native_observer.settle(state, 100)
    assert await runs() == []
    assert not state.turns


async def test_read_only_and_authenticated_project_ownership(
    observed: tuple[ZcodeTentacle, ObservedSession],
) -> None:
    agent, state = observed
    owner_id = state.sender.user_id
    assert owner_id is not None
    other = await a_user("other-project-owner")
    own_project = a_project(
        Path("/client-only/project"), name="mine", owner_id=owner_id
    )
    foreign = a_project(Path("/client-only/foreign"), name="foreign", owner_id=other.id)
    agent.projects = await a_registry(own_project, foreign)
    await agent.authorize_native_session(
        "with-project", state.sender, cwd="/client-only/project"
    )
    thread = await agent.threads.ensure(
        ThreadKey(
            channel_tentacle_id="zcode", chat_type="thread", chat_id="with-project"
        ),
        native=True,
    )
    assert thread.project_id == own_project.id
    await agent.authorize_native_session(
        "foreign-project", state.sender, cwd="/client-only/foreign"
    )
    foreign_thread = await agent.threads.ensure(
        ThreadKey(
            channel_tentacle_id="zcode", chat_type="thread", chat_id="foreign-project"
        ),
        native=True,
    )
    assert foreign_thread.project_id is None
    with pytest.raises(ValueError, match="read-only"):
        await agent.resolve_conversation(
            state.conversation.thread_id, conversation_address=state.address
        )
    payload = Observation.model_validate_json(snapshot()).model_dump()
    payload["owner_id"] = str(other.id)
    with pytest.raises(ValidationError, match="Extra inputs"):
        Observation.model_validate(payload)


async def test_historical_backfill_emits_only_replay(
    observed: tuple[ZcodeTentacle, ObservedSession],
) -> None:
    agent, state = observed
    record = Observation.model_validate_json(snapshot())
    record.historical = True
    await agent.native_observer.feed(state, record, 0, 100)
    await agent.native_observer.settle(state, 100)
    assert isinstance(state.impulses, AsyncMock)
    assert state.impulses.send.call_count > 0
    assert all(call.args[0].replay for call in state.impulses.send.call_args_list)


@pytest.fixture
async def portable(
    observed: tuple[ZcodeTentacle, ObservedSession],
) -> tuple[ZcodeTentacle, ObservedSession, bytes]:
    agent, state = observed
    record = Observation.model_validate_json(snapshot())
    assistant = record.rows[-1]
    assistant.entity_id = str(uuid7())
    assistant.__pydantic_extra__ = {"actions": {"canFork": True}}
    record.native_history = NativeHistory.model_validate(
        {
            "session_id": record.session_id,
            "cwd": record.cwd,
            "migrations": {"fixture": "checksum"},
            "tables": {
                **{table: [] for table in TABLES},
                "session": [
                    {
                        "id": record.session_id,
                        "directory": record.cwd,
                        "task_type": "fork",
                    }
                ],
            },
        }
    )
    data = record.model_dump_json(by_alias=True).encode() + b"\n"
    await agent.native_observer.feed(state, record, 0, len(data))
    await agent.native_observer.settle(state, len(data))
    assert state.sender.user_id is not None
    await agent.conversations.store_transcript(
        UploadFile(BytesIO(data), filename="native.jsonl"),
        0,
        conversation=state.conversation,
        files=agent.files,
        owner_id=state.sender.user_id,
    )
    state.conversation = await agent.conversations.get(state.conversation.id)
    return agent, state, data


async def test_native_import_reads_owned_bytes_not_client_path(
    portable: tuple[ZcodeTentacle, ObservedSession, bytes],
) -> None:
    agent, state, data = portable
    assert state.sender.user_id is not None
    actual, run = await agent.read_fork_transcript(
        state.conversation, owner_id=state.sender.user_id
    )
    assert actual == data
    assert run.native_turn_id == "turn-one"
    assert not await anyio.Path(state.cwd).exists()
    stranger = await a_user("stranger")
    with pytest.raises(FileNotFoundError):
        await agent.read_fork_transcript(state.conversation, owner_id=stranger.id)


async def test_native_import_ignores_partial_tail_and_refuses_unuploaded_boundary(
    portable: tuple[ZcodeTentacle, ObservedSession, bytes],
) -> None:
    agent, state, data = portable
    owner_id = state.sender.user_id
    assert owner_id is not None
    assert state.conversation.transcript_file_id is not None
    await agent.files.append(
        state.conversation.transcript_file_id,
        BytesIO(b'{"incomplete":'),
        offset=len(data),
        owner_id=owner_id,
    )
    actual, _ = await agent.read_fork_transcript(state.conversation, owner_id=owner_id)
    assert actual == data
    run = state.conversation.runs[0]
    assert isinstance(run, ExternalAgentRun)
    run.end_offset = len(data) + 100
    with pytest.raises(ValueError, match="fully uploaded"):
        await agent.read_fork_transcript(state.conversation, owner_id=owner_id)


async def test_compaction_waits_for_storage_and_deduplicates_driven_observation(
    observed: tuple[ZcodeTentacle, ObservedSession],
) -> None:
    agent, state = observed
    record = Observation.model_validate_json(snapshot())
    record.compactions = CompactionHistory(
        boundaries=[
            CompactBoundary(
                id=str(uuid7()),
                trigger="manual",
                timestamp=1780000000000,
                summary="effective context",
            )
        ]
    )
    await agent.native_observer.feed(state, record, 0, 100)
    await agent.native_observer.settle(state, 99)
    async with async_session() as session:
        assert await session.list(Compaction, limit=None) == []
    await agent.native_observer.settle(state, 100)
    await agent.record_compactions(
        state.conversation, record.session_id, record.compactions
    )
    await agent.native_observer.feed(state, record, 100, 200)
    await agent.native_observer.settle(state, 200)
    async with async_session() as session:
        boundaries = await session.list(Compaction, limit=None)
        assert len(boundaries) == 1
        assert boundaries[0].native_compaction_id == record.compactions.boundaries[0].id
        assert boundaries[0].membership_complete is False


@pytest.mark.parametrize("fail", [False, True])
async def test_import_uses_destination_habitat_and_persists_only_after_fork(
    portable: tuple[ZcodeTentacle, ObservedSession, bytes],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fail: bool,
) -> None:
    agent, state, data = portable
    owner_id = state.sender.user_id
    assert owner_id is not None
    thread = await agent.threads.ensure(
        ThreadKey(channel_tentacle_id="zcode", chat_type="thread", chat_id="target"),
        owner_id=owner_id,
    )
    target = await agent.conversations.ensure(thread.id, agent_tentacle_id=agent.id)
    fork = AsyncMock(
        return_value=str(uuid7()),
        side_effect=RuntimeError("fork failed") if fail else None,
    )
    monkeypatch.setattr(agent.ink, "fork_session", fork)
    monkeypatch.setattr(SrtHabitat, "prepare", AsyncMock())
    try:
        if fail:
            with pytest.raises(RuntimeError, match="fork failed"):
                await agent.fork_transcript(
                    state.conversation, target, owner_id=owner_id, cwd=tmp_path
                )
            current = await agent.conversations.get(target.id)
            assert current.external_id is None
            assert current.transcript_file_id is None
        else:
            current = await agent.fork_transcript(
                state.conversation, target, owner_id=owner_id, cwd=tmp_path
            )
            assert current.external_id == fork.return_value
            assert current.transcript_file_id is not None
            assert (
                await agent.files.read(current.transcript_file_id, owner_id=owner_id)
                == data
            )
            assert current.transcript_file_id != state.conversation.transcript_file_id
        source = await agent.conversations.get(state.conversation.id)
        assert source.external_id == state.conversation.external_id
        call = fork.call_args
        assert call.args[0] == "sess-one"
        assert isinstance(call.kwargs["habitat"], SrtHabitat)
        assert call.kwargs["habitat"].user_id == owner_id
        assert str(call.kwargs["cwd"]) != state.cwd
        assert call.kwargs["env"]["ZCODE_STORAGE_DIR"].endswith("/.zcode")
        assert call.kwargs["history"].session_id == "sess-one"
    finally:
        await agent.habitats.close()


@pytest.mark.parametrize("provider_validates", [True, False])
async def test_imported_resume_uses_native_cwd_validation(
    portable: tuple[ZcodeTentacle, ObservedSession, bytes],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    provider_validates: bool,
) -> None:
    agent, state, _ = portable
    target = await agent.conversations.ensure(
        await a_thread(), agent_tentacle_id=agent.id
    )
    await agent.conversations.fork(state.conversation, target, external_id=str(uuid7()))
    target = await agent.conversations.get(target.id)
    assert await agent.conversations.latest_cwd(target.id) != tmp_path
    monkeypatch.setattr(agent, "validates_session_cwd", provider_validates)
    execute = Mock(side_effect=RuntimeError("provider boundary reached"))
    monkeypatch.setattr(agent, "execute", execute)
    expected = RuntimeError if provider_validates else ValueError
    reason = (
        "provider boundary reached" if provider_validates else "unverified workspace"
    )
    with pytest.raises(expected, match=reason):
        async for _ in agent.stream(
            "continue",
            state.address,
            a_native_invocation(target, tmp_path),
            None,
            None,
            None,
            None,
            None,
            None,
        ):
            pass
    assert execute.call_count == int(provider_validates)
