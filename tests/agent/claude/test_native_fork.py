"""A native Claude Code session's bytes, kept as its transcript streams in, and the
fork that lays them where a landed thread's workspace files sessions, for a session
Octomate drives to resume."""

from __future__ import annotations

import json
import uuid
from functools import partial
from pathlib import Path

import pytest
from anyio.abc import ObjectSendStream
from claude_agent_sdk import project_key_for_directory
from octomate_cli.tentacles.claude import CLAUDE_STREAM_PATH
from octomate_protocol.stream import (
    StreamEof,
    StreamLine,
    StreamOpenSubagent,
    StreamSubagentOpened,
    StreamWelcome,
)
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.websockets import WebSocketDisconnect
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import ClaudeCodeConfig, OctomateConfig
from octomate.config.habitat import HabitatConfig
from octomate.nerve import Impulse
from octomate.schemas.conversation import Conversation
from octomate.schemas.thread import ThreadKey
from octomate.schemas.user import UserProfile
from octomate.types.json import JsonObject
from octomate.types.model import ModelCatalog, ModelMeta
from tentacles.claude import ClaudeTentacle
from tentacles.claude.transcript import (
    CompactBoundary,
    CompactMetadata,
    CompactSummaryAnchor,
)
from tests.agent.claude.test_stream import AUTH, CLIENT_PATH, frames, hello_json
from tests.agent.claude.test_stream import stream_client as a_stream_client
from tests.agent.claude.test_tailer import (
    AGENT_ID,
    SESSION_ID,
    SESSION_KEY,
    SUB_TURN_ONE,
    TURN_ONE,
    TURN_TWO,
    line_bytes,
)
from tests.support.nerve import publish_transcript
from tests.support.users import a_user, auth_config

WHOLE = b"".join(line_bytes(record) for record in TURN_ONE + TURN_TWO)


@pytest.fixture(autouse=True)
async def db(in_memory_engine: AsyncEngine) -> None:
    return


async def a_native_session(
    *,
    habitat: HabitatConfig | None = None,
) -> tuple[Octomate, ClaudeTentacle, UserProfile]:
    config = OctomateConfig(auth=auth_config())
    if habitat is not None:
        config.habitats["native"] = habitat
    octomate = Octomate(config=config)
    tentacle = octomate.connect(
        ClaudeTentacle(octomate, config=ClaudeCodeConfig(), deps=octomate.managers)
    )
    user = await a_user(profiles={SESSION_KEY.channel_tentacle_id: "lu"})
    await octomate.threads.ensure(SESSION_KEY, native=True, owner_id=user.id)
    return octomate, tentacle, UserProfile(channel_user_id="lu", user_id=user.id)


async def kept_bytes(
    octomate: Octomate, conversation: Conversation, owner_id: uuid.UUID
) -> bytes:
    stored = await octomate.conversations.get(conversation.id)
    assert stored.transcript_file_id is not None
    return await octomate.files.read(stored.transcript_file_id, owner_id=owner_id)


async def test_a_native_session_keeps_its_own_bytes_across_a_reconnect(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    """A reconnect resends the turn it dropped in; what is kept already is skipped,
    and a line past a gap is never kept, so the file stays the session's own."""
    octomate, tentacle, sender = await a_native_session()
    assert sender.user_id is not None
    state, _ = await tentacle.session_tailer.attach_remote(
        SESSION_ID,
        CLIENT_PATH,
        sender,
        SESSION_KEY.address(sender.channel_user_id),
        impulses=tail_impulses,
    )
    conversation = state.conversation
    assert conversation is not None
    framed = [
        StreamLine(conversation_id=conversation.id, start=start, end=end, line=line)
        for _, start, end, line in frames(TURN_ONE + TURN_TWO)
    ]
    kept = await tentacle.keep_transcript(
        conversation, framed[: len(TURN_ONE) + 1], 0, owner_id=sender.user_id
    )
    # The reconnect starts over from the end of the last committed turn.
    kept = await tentacle.keep_transcript(
        conversation, framed[len(TURN_ONE) :], kept, owner_id=sender.user_id
    )
    past_a_gap = StreamLine(
        conversation_id=conversation.id, start=kept + 5, end=kept + 7, line="{"
    )
    assert (
        await tentacle.keep_transcript(
            conversation, [past_a_gap], kept, owner_id=sender.user_id
        )
        == kept
    )

    assert kept == len(WHOLE)
    assert await kept_bytes(octomate, conversation, sender.user_id) == WHOLE


def test_lines_over_the_socket_are_kept_for_their_owner() -> None:
    client, tentacle = a_stream_client()
    with client:
        with client.websocket_connect(CLAUDE_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = StreamWelcome.model_validate_json(websocket.receive_text())
            websocket.send_text(StreamOpenSubagent(name=AGENT_ID).model_dump_json())
            child = StreamSubagentOpened.model_validate_json(websocket.receive_text())
            assert child.conversation_id is not None
            assert child.conversation_id != welcome.conversation_id
            assert child.offset == 0
            _, start, end, line = frames(SUB_TURN_ONE)[0]
            websocket.send_text(
                StreamLine(
                    conversation_id=child.conversation_id,
                    start=start,
                    end=end,
                    line=line,
                ).model_dump_json()
            )
            websocket.send_text(StreamOpenSubagent(name=AGENT_ID).model_dump_json())
            seen = StreamSubagentOpened.model_validate_json(websocket.receive_text())
            assert seen.offset == end
            # Drop before EOF. The incomplete turn must replay on the same child UUID.
        with client.websocket_connect(CLAUDE_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            reattached = StreamWelcome.model_validate_json(websocket.receive_text())
            assert reattached.conversation_id == welcome.conversation_id
            assert reattached.subagents == {child.conversation_id: AGENT_ID}
            assert reattached.offsets[child.conversation_id] == 0
            for agent_id, start, end, line in [
                *frames(TURN_ONE + TURN_TWO),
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

        with client.websocket_connect(CLAUDE_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            resumed = StreamWelcome.model_validate_json(websocket.receive_text())
            assert resumed.conversation_id == welcome.conversation_id
            assert resumed.subagents == {child.conversation_id: AGENT_ID}
            assert resumed.offsets == {
                welcome.conversation_id: len(WHOLE),
                child.conversation_id: sum(
                    len(line_bytes(record)) for record in SUB_TURN_ONE
                ),
            }

        async def kept() -> dict[str, bytes]:
            octomate = tentacle.octomate
            thread = await octomate.threads.get(SESSION_KEY, with_messages=False)
            owner = await octomate.users.native_profile("claude", "lu")
            assert thread is not None
            assert owner is not None
            assert owner.user_id is not None
            return {
                conversation.subagent_id: await kept_bytes(
                    octomate, conversation, owner.user_id
                )
                for conversation in await octomate.conversations.for_thread(thread.id)
            }

        assert client.portal is not None
        assert client.portal.call(kept) == {
            "": WHOLE,
            AGENT_ID: b"".join(map(line_bytes, SUB_TURN_ONE)),
        }


def test_reconnect_restores_an_expired_transcript_without_repeating_turns() -> None:
    client, tentacle = a_stream_client()
    app = tentacle.octomate

    def upload(records: list[JsonObject]) -> uuid.UUID:
        with client.websocket_connect(CLAUDE_STREAM_PATH, headers=AUTH) as websocket:
            websocket.send_text(hello_json())
            welcome = StreamWelcome.model_validate_json(websocket.receive_text())
            assert welcome.offsets[welcome.conversation_id] == 0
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
            with pytest.raises(WebSocketDisconnect):
                websocket.receive_text()
            return welcome.conversation_id

    with client:
        assert client.portal is not None
        conversation_id = upload(TURN_ONE)
        owner = client.portal.call(app.users.native_profile, "claude", "lu")
        assert owner is not None
        assert owner.user_id is not None
        conversation = client.portal.call(app.conversations.get, conversation_id)
        assert conversation.transcript_file_id is not None
        assert conversation.native_run_ids == {"p1"}
        client.portal.call(
            partial(
                app.files.delete,
                conversation.transcript_file_id,
                owner_id=owner.user_id,
            )
        )
        assert upload(TURN_ONE + TURN_TWO) == conversation_id
        restored = client.portal.call(app.conversations.get, conversation_id)
        assert [run.id for run in restored.runs] == ["p1", "p2"]
        assert client.portal.call(kept_bytes, app, restored, owner.user_id) == WHOLE


async def test_a_native_session_forks_into_a_session_this_tentacle_drives(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    """The kept history up to the last whole turn is laid where the landed
    thread's workspace files sessions and forked there; the staged copy goes."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    session_id = str(uuid7())
    octomate, tentacle, sender = await a_native_session()
    assert sender.user_id is not None
    tailer = tentacle.session_tailer
    state, _ = await tailer.attach_remote(
        session_id,
        CLIENT_PATH,
        sender,
        ThreadKey(
            channel_tentacle_id="claude", chat_type="thread", chat_id=session_id
        ).address(sender.channel_user_id),
        impulses=tail_impulses,
    )
    conversation = state.conversation
    assert conversation is not None
    kept = 0
    records = [{**record, "sessionId": session_id} for record in TURN_ONE + TURN_TWO]
    for agent_id, start, end, line in frames(records):
        await publish_transcript(
            state, tailer.feed_remote(state, agent_id, line, start, end)
        )
        kept = await tentacle.keep_transcript(
            conversation,
            [
                StreamLine(
                    conversation_id=conversation.id, start=start, end=end, line=line
                )
            ],
            kept,
            owner_id=sender.user_id,
        )
    await tailer.finish_remote(state)
    source = await octomate.conversations.get(conversation.id)
    # The model the session's turns ran, as a transcript records it.
    tentacle.deps.providers.register_models(
        tentacle.id,
        ModelCatalog(
            {"anthropic:claude-opus-4-8": ModelMeta()},
            default_model="anthropic:claude-opus-4-8",
        ),
    )
    await octomate.threads.validate_fork(
        tentacle, source, sender=sender, catalog=tentacle.catalog
    )

    landed = await octomate.threads.fork(
        tentacle,
        source,
        ThreadKey(
            channel_tentacle_id="trunkline",
            chat_type="thread",
            chat_id="lu",
            channel_thread_id="landing",
        ),
        sender=sender,
        conversations=octomate.conversations,
        workspaces=octomate.workspaces,
        invocations=octomate.invocations,
        prepared=await octomate.invocations.prepare(
            sender.user_id, {tentacle.id: tentacle}, {}
        ),
    )

    volume = await octomate.volumes.get(
        sender.user_id, thread_id=landed.id, usage="tree"
    )
    assert volume is not None
    home = await octomate.volumes.slot(sender.user_id, "native")
    project = (
        home.path / ".claude" / "projects" / project_key_for_directory(volume.path)
    )
    assert not (project / f"{session_id}.jsonl").exists()
    [copy] = await octomate.conversations.for_thread(landed.id)
    assert copy.agent_tentacle_id == "claude"
    assert copy.external_id is not None
    assert copy.external_id != session_id
    forked = (project / f"{copy.external_id}.jsonl").read_text()
    assert '"list the files"' in forked
    assert '"Committed."' in forked
    assert not (tmp_path / "claude").exists()


async def test_a_session_on_a_model_this_server_does_not_offer_cannot_fork(
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    """Refused while nothing has moved: resumed here, the session could only run
    on a model its history was never written on."""
    octomate, tentacle, sender = await a_native_session()
    assert sender.user_id is not None
    tailer = tentacle.session_tailer
    state, _ = await tailer.attach_remote(
        SESSION_ID,
        CLIENT_PATH,
        sender,
        SESSION_KEY.address(sender.channel_user_id),
        impulses=tail_impulses,
    )
    conversation = state.conversation
    assert conversation is not None
    kept = 0
    for agent_id, start, end, line in frames(TURN_ONE + TURN_TWO):
        await publish_transcript(
            state, tailer.feed_remote(state, agent_id, line, start, end)
        )
        kept = await tentacle.keep_transcript(
            conversation,
            [
                StreamLine(
                    conversation_id=conversation.id, start=start, end=end, line=line
                )
            ],
            kept,
            owner_id=sender.user_id,
        )
    await tailer.finish_remote(state)
    source = await octomate.conversations.get(conversation.id)
    tentacle.deps.providers.register_models(
        tentacle.id,
        ModelCatalog(
            {"anthropic:claude-sonnet-5-5": ModelMeta()},
            default_model="anthropic:claude-sonnet-5-5",
        ),
    )

    selected = ModelCatalog({"work:claude-opus-4-8": ModelMeta()}, namespace="work")
    await octomate.threads.validate_fork(
        tentacle, source, sender=sender, catalog=selected
    )
    with pytest.raises(ValueError, match="'claude-opus-4-8', which 'claude' does not"):
        await octomate.threads.validate_fork(
            tentacle, source, sender=sender, catalog=tentacle.catalog
        )


async def test_a_native_session_with_nothing_kept_cannot_fork() -> None:
    octomate, tentacle, sender = await a_native_session()
    thread = await octomate.threads.ensure(SESSION_KEY, native=True)
    source = await octomate.conversations.ensure(
        thread.id, agent_tentacle_id=tentacle.id
    )

    with pytest.raises(ValueError, match="has not been uploaded"):
        await octomate.threads.validate_fork(
            tentacle, source, sender=sender, catalog=tentacle.catalog
        )


async def test_native_compaction_reads_the_mounted_owner_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "server-home"))
    app, agent, sender = await a_native_session()
    assert sender.user_id is not None
    thread = await app.threads.ensure(
        ThreadKey(
            channel_tentacle_id="trunkline", chat_type="thread", chat_id="compaction"
        )
    )
    conversation = await app.conversations.ensure(thread.id, agent_tentacle_id=agent.id)
    session_id, summary_id = str(uuid7()), str(uuid7())
    async with app.invocations.invoke(
        agent,
        preferences=await app.invocations.resolve(agent, sender.user_id),
        thread=thread,
        conversation=conversation,
        owner_id=sender.user_id,
    ) as invocation:
        assert invocation.home is not None
        project = (
            Path(invocation.home)
            / ".claude"
            / "projects"
            / project_key_for_directory(str(invocation.cwd))
        )
        project.mkdir(parents=True)
        (project / f"{session_id}.jsonl").write_text(
            json.dumps(
                {
                    "type": "user",
                    "uuid": summary_id,
                    "sessionId": session_id,
                    "parentUuid": None,
                    "isCompactSummary": True,
                    "message": {"role": "user", "content": "Owned summary"},
                }
            )
            + "\n"
        )
        [message] = await agent.ink.compaction_messages(
            CompactBoundary(
                uuid=str(uuid7()),
                session_id=session_id,
                metadata=CompactMetadata(
                    preserved_messages=CompactSummaryAnchor(anchor_uuid=summary_id)
                ),
            ),
            invocation=invocation,
        )
        assert message.message_text == "Owned summary"
        assert message.metadata == {"native_item_ids": [summary_id]}
    assert not (tmp_path / "server-home").exists()
