"""ChannelTentacle base pipeline: ingest, drawing a run on the timeline, sub-threads."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Literal
from unittest.mock import ANY, AsyncMock, Mock

import httpx2
import opendal
import pytest
from fastapi import UploadFile
from PIL import Image
from pydantic import UUID7, ByteSize
from pydantic_ai import AgentRunResult, AgentRunResultEvent
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ToolCallPart,
)
from pydantic_ai.result import FinalResult
from pydantic_ai.tools import DeferredToolRequests
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.events import (
    ActionBatchEvent,
    StreamEvents,
)
from octomate.schemas.conversation import ChannelAddress, ChatType
from octomate.schemas.deferred import (
    ApprovalRequest,
    DeferredApproval,
    DeferredQuestion,
)
from octomate.schemas.events import MessageEvent
from octomate.schemas.files import FileVariant
from octomate.schemas.segments import (
    AtData,
    AtSegment,
    FileData,
    FileSegment,
    HabitatFileData,
    ReplySegment,
    StoredFileData,
    TextSegment,
)
from octomate.schemas.thread import ThreadMessage
from octomate.schemas.todos import TodoEntry
from octomate.schemas.user import UserProfile
from octomate.signals import DrivenAwakeSignal
from octomate.tentacles.channel import (
    ChannelOutput,
    ChannelTentacle,
)
from tests.support.channels import (
    FakeChannelTentacle,
    FakeChromo,
    FakeOctomate,
    NativeMessage,
    RawMessage,
    RecordingDeferredActions,
    RecordingTimeline,
    bound,
    carried,
    drive,
)
from tests.support.managers import a_loaded_thread
from tests.support.scenarios import (
    action_batch,
    checklist,
    message_sent,
    mid_run_notice,
    plain_segments,
    plan_tool_noise,
    play,
    segments_reply,
    showcase,
    streamed_text,
)
from tests.support.users import a_user


@pytest.fixture
def channel() -> FakeChannelTentacle:
    return FakeChannelTentacle(id="chan1")


def download_response(*chunks: bytes) -> httpx2.Response:
    async def body() -> AsyncIterator[bytes]:
        for chunk in chunks:
            yield chunk

    return httpx2.Response(200, content=body())


def _key(
    channel_id: str = "chan1",
    *,
    chat_type: ChatType = "dm",
    chat_id: str = "alice",
    user_id: str = "alice",
    thread_id: str | None = None,
) -> ChannelAddress:
    return ChannelAddress(
        channel_tentacle_id=channel_id,
        chat_type=chat_type,
        chat_id=chat_id,
        user_id=user_id,
        channel_thread_id=thread_id,
    )


async def test_ingest_dispatches_event_to_octomate(
    channel: FakeChannelTentacle,
    in_memory_engine: AsyncEngine,
) -> None:
    raw: RawMessage = {
        "message_id": "m42",
        "user_id": "alice",
        "chat_id": "lobby",
        "chat_type": "group",
        "segments": [
            AtSegment(data=AtData(user_id="bot")),
            TextSegment(data={"text": "hello"}),
        ],
    }

    await channel.ingest(raw)

    octomate = channel.octomate
    assert isinstance(octomate, FakeOctomate)
    assert len(octomate.kicks) == 1
    signal = octomate.kicks[0]
    assert isinstance(signal, DrivenAwakeSignal)
    address = signal.address
    assert signal.trigger_message is not None

    assert address.channel_tentacle_id == "chan1"
    assert address.chat_id == "lobby"
    assert address.chat_type == "group"
    assert address.user_id == "alice"

    event = signal.messages[0]
    assert event.tentacle_id == "chan1"
    assert event.self_id == "bot"
    assert event.sender.channel_user_id == "alice"

    thread = await a_loaded_thread(octomate.threads, address)
    assert thread.messages[-1].id == signal.trigger_message.id
    assert thread.messages[-1].message_text == "hello"


async def test_start_thread_replies_under_the_trigger_without_an_opener(
    channel: FakeChannelTentacle,
) -> None:
    address = _key(chat_type="group", chat_id="lobby")
    root = ThreadMessage(
        thread_id=uuid7(),
        sender_id=uuid7(),
        direction="inbound",
        actor_kind="human",
        platform_message_id="m42",
    )
    opened = await channel.start_thread(address, "User's request", root_message=root)
    assert opened.chat_type == "thread"
    assert opened.channel_thread_id == "m42"
    assert opened.chat_id == address.chat_id
    assert opened.user_id == address.user_id
    assert channel.sent == []
    assert channel.sub_threads == []


@pytest.mark.parametrize("previous_title", [None, "Old opening line"])
async def test_ingest_dm_titles_follow_the_inspected_bot_name(
    channel: FakeChannelTentacle,
    in_memory_engine: AsyncEngine,
    previous_title: str | None,
) -> None:
    address = _key()
    owner = await a_user("alice", profiles={channel.id: address.user_id})
    if previous_title is not None:
        await channel.octomate.threads.ensure(
            address, title=previous_title, owner_id=owner.id
        )

    for index, bot_name in enumerate(["Bot", "Renamed bot"]):
        channel.recording_ink.self_profile.name = bot_name
        await channel.probe()
        await channel.ingest(
            {
                "message_id": f"m{index}",
                "user_id": "alice",
                "chat_id": "alice",
                "chat_type": "dm",
                "segments": [TextSegment(data={"text": "An opening line"})],
            }
        )
        thread = await a_loaded_thread(channel.octomate.threads, address)
        assert thread.title == bot_name
        assert len(thread.messages) == index + 1


async def test_ingest_swallows_chromo_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class ExplodingChromo(FakeChromo):
        async def sip(self, raw: RawMessage) -> None:
            raise RuntimeError("decode boom")

    channel = FakeChannelTentacle(id="chan1", chromo=ExplodingChromo())

    with caplog.at_level("ERROR"):
        await channel.ingest({"message_id": "m1"})

    octomate = channel.octomate
    assert isinstance(octomate, FakeOctomate)
    assert octomate.kicks == []
    assert "error in ingest" in caplog.text


async def test_ingest_preserves_unlink_after_dm_owner_lookup(
    channel: FakeChannelTentacle,
    in_memory_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = await a_user("alice", profiles={channel.id: "alice"})
    octomate = channel.octomate
    assert isinstance(octomate, FakeOctomate)
    lookup_profile = octomate.users.profile

    async def unlink_after_lookup(
        channel_tentacle_id: str, channel_user_id: str
    ) -> UserProfile | None:
        profile = await lookup_profile(channel_tentacle_id, channel_user_id)
        assert profile is not None
        await octomate.users.unlink_profile(owner, profile.id)
        monkeypatch.setattr(octomate.users, "profile", lookup_profile)
        return profile

    monkeypatch.setattr(octomate.users, "profile", unlink_after_lookup)
    download = AsyncMock()
    monkeypatch.setattr(channel.ink, "download_file", download)
    await channel.ingest(
        {
            "message_id": "m1",
            "user_id": "alice",
            "chat_id": "alice",
            "chat_type": "dm",
            "segments": [
                TextSegment(data={"text": "hello"}),
                FileSegment(data=FileData(file="remote")),
            ],
        }
    )

    download.assert_not_awaited()
    profile = await lookup_profile(channel.id, "alice")
    assert profile is not None
    assert profile.user_id is None
    assert octomate.kicks == []
    thread = await a_loaded_thread(octomate.threads, _key())
    assert thread.owner_id == owner.id
    assert [message.message_text for message in thread.messages] == ["hello"]


async def test_group_mention_filter_records_unmentioned_events_before_ignore(
    in_memory_engine: AsyncEngine,
) -> None:
    channel = FakeChannelTentacle(id="chan1")
    await channel.ingest(
        {
            "message_id": "m42",
            "user_id": "alice",
            "chat_id": "lobby",
            "chat_type": "group",
            "segments": [TextSegment(data={"text": "hello"})],
        }
    )

    octomate = channel.octomate
    assert isinstance(octomate, FakeOctomate)
    assert octomate.kicks == []

    thread = await a_loaded_thread(
        octomate.threads, _key(chat_type="group", chat_id="lobby")
    )
    assert [message.message_text for message in thread.messages] == ["hello"]


@pytest.mark.parametrize("caller", ["alice", "bob"])
@pytest.mark.parametrize("task_entry", [False, True])
async def test_group_quote_addresses_a_task_entry_without_a_mention(
    channel: FakeChannelTentacle,
    in_memory_engine: AsyncEngine,
    caller: str,
    task_entry: bool,
) -> None:
    owner = await a_user("alice", profiles={channel.id: "alice"})
    await a_user("bob", profiles={channel.id: "bob"})
    await channel.ingest(
        {
            "message_id": "entry",
            "user_id": "alice",
            "chat_id": "lobby",
            "chat_type": "group",
            "segments": [TextSegment(data={"text": "public request"})],
        }
    )
    app = channel.octomate
    assert isinstance(app, FakeOctomate)
    surface = await a_loaded_thread(
        app.threads, _key(chat_type="group", chat_id="lobby")
    )
    if task_entry:
        await app.threads.open_sub_thread(
            surface, owner_id=owner.id, entry_message_id=surface.messages[0].id
        )
    await channel.ingest(
        {
            "message_id": "quote",
            "reply_id": "entry",
            "user_id": caller,
            "chat_id": "lobby",
            "chat_type": "group",
            "segments": [TextSegment(data={"text": "follow up"})],
        }
    )
    assert len(app.kicks) == int(task_entry)
    if task_entry:
        signal = app.kicks[0]
        assert isinstance(signal, DrivenAwakeSignal)
        assert signal.messages[0].reply_id == "entry"
        assert signal.messages[0].user_id == caller
    surface = await a_loaded_thread(
        app.threads, _key(chat_type="group", chat_id="lobby")
    )
    assert len(surface.messages) == 2


@pytest.mark.parametrize("mode", ["never", "addressed", "all"])
async def test_attachment_archiving_preserves_group_history_and_routing(
    channel: FakeChannelTentacle,
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: Literal["never", "addressed", "all"],
) -> None:
    await a_user("alice", profiles={channel.id: "alice"})
    assert channel.config.attachment_policy == "addressed"
    channel.config.attachment_policy = mode
    channel.managers.files.storage = opendal.AsyncOperator("fs", root=str(tmp_path))
    download = AsyncMock(wraps=channel.ink.download_file)
    monkeypatch.setattr(channel.ink, "download_file", download)
    for name in ("ambient", "mentioned"):
        channel.recording_ink.downloads[name] = download_response(b"abc")
        raw: RawMessage = {
            "message_id": name,
            "user_id": "alice",
            "chat_id": "lobby",
            "chat_type": "group",
            "segments": [
                TextSegment(data={"text": name}),
                FileSegment(data=FileData(file=name, name=f"{name}.txt")),
            ],
        }
        if name == "mentioned":
            raw["segments"].append(AtSegment(data=AtData(user_id="bot")))
        await channel.ingest(raw)

    host = channel.octomate
    assert isinstance(host, FakeOctomate)
    [signal] = host.kicks
    assert isinstance(signal, DrivenAwakeSignal)
    thread = await a_loaded_thread(
        host.threads, _key(chat_type="group", chat_id="lobby")
    )
    ambient, mentioned = thread.messages
    assert signal.messages[0].segments == mentioned.segments
    expected = {
        "never": [],
        "addressed": ["mentioned"],
        "all": ["ambient", "mentioned"],
    }[mode]
    assert [call.args[0].file for call in download.await_args_list] == expected
    for message, name in ((ambient, "ambient"), (mentioned, "mentioned")):
        text, *rest = message.segments
        assert isinstance(text, TextSegment)
        assert text.data["text"] == name
        if name in expected:
            assert isinstance(rest[0], FileSegment)
            assert isinstance(rest[0].data, StoredFileData)
        else:
            assert not any(isinstance(segment, FileSegment) for segment in rest)
            assert "annotations" in text.data
            [notice] = text.data["annotations"].references
            assert notice.path == f"{name}.txt"
            assert notice.note == "Attachment skipped by channel policy."


@pytest.mark.parametrize("chat_type", ["dm", "thread", "group"])
async def test_owned_task_records_observers_without_dispatching_their_input(
    channel: FakeChannelTentacle,
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
    chat_type: ChatType,
) -> None:
    owner = await a_user("alice", profiles={channel.id: "alice"})
    await a_user("bob", profiles={channel.id: "bob"})
    channel.config.attachment_policy = "all"
    channel.recording_ink.user_profiles["unlinked"] = UserProfile(
        channel_user_id="alice", user_id=owner.id
    )
    channel.managers.files.storage = opendal.AsyncOperator("fs", root=str(tmp_path))
    channel.recording_ink.downloads["alice"] = download_response(b"owner")
    if chat_type == "group":
        channel.recording_ink.downloads["bob"] = download_response(b"member")
    address = _key(
        chat_type=chat_type,
        chat_id="shared",
        thread_id="t1" if chat_type == "thread" else None,
    )
    await channel.octomate.threads.ensure(address, owner_id=owner.id)
    for sender in ("bob", "unlinked", "alice"):
        await channel.ingest(
            {
                "message_id": sender,
                "user_id": sender,
                "chat_id": address.chat_id,
                "chat_type": chat_type,
                "thread_id": address.channel_thread_id or "",
                "segments": [
                    AtSegment(data=AtData(user_id="bot")),
                    TextSegment(data={"text": sender}),
                    FileSegment(data=FileData(file=sender)),
                ],
            }
        )

    octomate = channel.octomate
    assert isinstance(octomate, FakeOctomate)
    callers = []
    for signal in octomate.kicks:
        assert isinstance(signal, DrivenAwakeSignal)
        callers.append(signal.address.user_id)
    assert callers == (
        ["bob", "unlinked", "alice"] if chat_type == "group" else ["alice"]
    )
    thread = await a_loaded_thread(octomate.threads, address)
    assert thread.owner_id == owner.id
    visitor = await octomate.users.profile(channel.id, "unlinked")
    assert visitor is not None
    assert visitor.user_id is None
    assert [message.user_id for message in thread.messages] == [
        "bob",
        "unlinked",
        "alice",
    ]
    assert [
        message.user_id
        for message in thread.messages
        if any(isinstance(segment, FileSegment) for segment in message.segments)
    ] == (["bob", "alice"] if chat_type == "group" else ["alice"])


async def test_a_re_delivery_is_recorded_once_and_woken_once(
    in_memory_engine: AsyncEngine,
) -> None:
    """A platform re-sends on a missed ack. Answering twice is what the ledger's
    refusal is for — without it the second delivery is a second turn."""
    channel = FakeChannelTentacle(id="chan1")
    await a_user("alice", profiles={channel.id: "alice"})
    delivery: RawMessage = {
        "message_id": "m42",
        "user_id": "alice",
        "chat_id": "alice",
        "chat_type": "dm",
        "segments": [TextSegment(data={"text": "hello"})],
    }

    await channel.ingest(delivery)
    await channel.ingest(delivery)

    octomate = channel.octomate
    assert isinstance(octomate, FakeOctomate)
    assert len(octomate.kicks) == 1
    thread = await a_loaded_thread(octomate.threads, _key())
    assert [message.message_text for message in thread.messages] == ["hello"]


async def test_group_mention_filter_answers_a_reply_to_the_bot(
    in_memory_engine: AsyncEngine,
) -> None:
    channel = FakeChannelTentacle(id="chan1")

    await channel.ingest(
        {
            "message_id": "m42",
            "user_id": "alice",
            "chat_id": "lobby",
            "chat_type": "group",
            "segments": [
                ReplySegment(data={"id": "bot-message", "user_id": "bot"}),
                TextSegment(data={"text": "continue"}),
            ],
        }
    )

    octomate = channel.octomate
    assert isinstance(octomate, FakeOctomate)
    assert len(octomate.kicks) == 1


async def test_mention_filter_answers_an_unmentioned_private_thread(
    in_memory_engine: AsyncEngine,
) -> None:
    """A thread inside a DM — a Slack assistant chat, a Lark topic in a p2p — is a
    thread by `chat_type` and private by surface. Nobody else is there to address."""
    channel = FakeChannelTentacle(id="chan1")
    await channel.ingest(
        {
            "message_id": "m42",
            "user_id": "alice",
            "chat_id": "alice",
            "chat_type": "thread",
            "thread_id": "t1",
            "shared": False,
            "segments": [TextSegment(data={"text": "hello"})],
        }
    )

    octomate = channel.octomate
    assert isinstance(octomate, FakeOctomate)
    assert len(octomate.kicks) == 1


@pytest.mark.parametrize("shared", [True, False])
async def test_ingest_carries_the_surfaces_privacy_onto_the_address(
    in_memory_engine: AsyncEngine,
    shared: bool,
) -> None:
    """Both ingests are `chat_type="thread"`; only the surface around them differs.
    The gate and the OAuth feeler decide on `shared`, so it has to survive the trip
    from the chromo's judgement to the address they are handed."""
    channel = FakeChannelTentacle(id="chan1")
    await channel.ingest(
        {
            "message_id": "m42",
            "user_id": "alice",
            "chat_id": "lobby",
            "chat_type": "thread",
            "thread_id": "t1",
            "shared": shared,
            "segments": [
                AtSegment(data=AtData(user_id="bot")),
                TextSegment(data={"text": "hello"}),
            ],
        }
    )

    octomate = channel.octomate
    assert isinstance(octomate, FakeOctomate)
    signal = octomate.kicks[0]
    assert isinstance(signal, DrivenAwakeSignal)
    assert signal.address.shared is shared


async def test_mention_filter_ignores_an_unowned_shared_thread(
    in_memory_engine: AsyncEngine,
) -> None:
    channel = FakeChannelTentacle(id="chan1")
    await channel.ingest(
        {
            "message_id": "m42",
            "user_id": "alice",
            "chat_id": "lobby",
            "chat_type": "thread",
            "thread_id": "t1",
            "shared": True,
            "segments": [TextSegment(data={"text": "hello"})],
        }
    )

    octomate = channel.octomate
    assert isinstance(octomate, FakeOctomate)
    assert octomate.kicks == []


async def test_mention_filter_answers_a_shared_thread_an_agent_owns(
    in_memory_engine: AsyncEngine,
) -> None:
    """Once a handoff has pinned an owner to a thread, its follow-ups continue that
    agent's work — asking for the mention again would strand the conversation."""
    channel = FakeChannelTentacle(id="chan1")
    octomate = channel.octomate
    assert isinstance(octomate, FakeOctomate)
    await octomate.threads.record_handoff(
        _key(chat_type="thread", chat_id="lobby", thread_id="t1"),
        to_agent_tentacle_id="inkling",
    )

    await channel.ingest(
        {
            "message_id": "m42",
            "user_id": "alice",
            "chat_id": "lobby",
            "chat_type": "thread",
            "thread_id": "t1",
            "shared": True,
            "segments": [TextSegment(data={"text": "carry on"})],
        }
    )

    assert len(octomate.kicks) == 1


async def test_group_trigger_leaves_earlier_messages_for_the_recap(
    in_memory_engine: AsyncEngine,
) -> None:
    channel = FakeChannelTentacle(id="chan1")
    await channel.ingest(
        {
            "message_id": "m42",
            "user_id": "alice",
            "chat_id": "lobby",
            "chat_type": "group",
            "segments": [TextSegment(data={"text": "quiet context"})],
        }
    )
    await channel.ingest(
        {
            "message_id": "m43",
            "user_id": "alice",
            "chat_id": "lobby",
            "chat_type": "group",
            "segments": [
                AtSegment(data=AtData(user_id="bot")),
                TextSegment(data={"text": "wake now"}),
            ],
        }
    )

    octomate = channel.octomate
    assert isinstance(octomate, FakeOctomate)
    assert len(octomate.kicks) == 1
    signal = octomate.kicks[0]
    assert isinstance(signal, DrivenAwakeSignal)
    assert signal.trigger_message is not None

    thread = await octomate.threads.ensure(_key(chat_type="group", chat_id="lobby"))
    pending = await octomate.threads.pending_prompt_messages(
        thread,
        active_agent_id="inkling",
        trigger_message_id=signal.trigger_message.id,
        trigger_only=True,
    )
    assert [message.message_text for message in pending] == ["wake now"]
    recap = await octomate.threads.chat_messages_before(
        thread.id, signal.trigger_message.id, actor_kind="human"
    )
    assert [message.message_text for message in recap] == ["quiet context"]


@pytest.mark.parametrize("kind", ["image", "file"])
async def test_ingest_stores_images_and_dispatches_durable_references(
    channel: FakeChannelTentacle,
    tmp_path: Path,
    kind: str,
    in_memory_engine: AsyncEngine,
) -> None:
    user = await a_user("alice", profiles={channel.id: "alice"})
    channel.managers.files.storage = opendal.AsyncOperator("fs", root=str(tmp_path))
    source = BytesIO()
    Image.new("RGB", (720, 360), "red").save(source, "PNG")
    original = source.getvalue()
    address = f"remote-{kind}-address"
    response = download_response(original)
    response.headers["content-type"] = "image/png"
    channel.recording_ink.downloads[address] = response
    await channel.ingest(
        {
            "message_id": "m7",
            "user_id": "alice",
            "chat_id": "alice",
            "chat_type": "dm",
            "segments": [FileSegment(data=FileData(file=address, name="pic.png"))],
        }
    )

    octomate = channel.octomate
    assert isinstance(octomate, FakeOctomate)
    signal = octomate.kicks[0]
    assert isinstance(signal, DrivenAwakeSignal)
    segment = signal.messages[0].segments[0]
    assert isinstance(segment, FileSegment)
    assert isinstance(segment.data, StoredFileData)
    stored = await octomate.files.get(segment.data.file_id, owner_id=user.id)
    assert stored.name == "pic.png"
    assert stored.media_type == "image/png"
    assert await octomate.files.read(stored.id, owner_id=user.id) == original
    assert stored.thumbnail_id is not None
    preview = await octomate.files.read(stored.thumbnail_id, owner_id=user.id)
    with Image.open(BytesIO(preview)) as image:
        assert image.format == "WEBP"
        assert image.size == (360, 180)
    assert signal.trigger_message is not None
    assert signal.trigger_message.segments == [segment]
    reloaded = await octomate.threads.find_message(
        signal.trigger_message.thread_id, "m7", "inbound"
    )
    assert reloaded is not None
    assert reloaded.segments == [segment]
    assert response.is_closed
    with pytest.raises(FileNotFoundError):
        await octomate.files.read(stored.id)
    await channel.ingest(
        {
            "message_id": "m7",
            "user_id": "alice",
            "chat_id": "alice",
            "chat_type": "dm",
            "segments": [FileSegment(data=FileData(file="missing"))],
        }
    )
    assert len(octomate.kicks) == 1


async def test_markdown_feeler_encodes_final_agent_result_and_sends_native_messages(
    channel: FakeChannelTentacle,
) -> None:
    await channel.feelers.markdown.present(_key(), "hi alice")

    assert len(channel.sent) == 1
    chat_id, chat_type, messages, reply_to, _, channel_thread_id = channel.sent[0]
    assert chat_id == "alice"
    assert chat_type == "dm"
    assert messages[0]["text"] == "hi alice"
    assert reply_to is None
    assert channel_thread_id == "alice"


async def test_markdown_feeler_passes_conversation_thread_as_destination(
    channel: FakeChannelTentacle,
) -> None:
    address = _key(chat_type="group", chat_id="lobby", thread_id="m1")

    await channel.feelers.markdown.present(address, "after reply")

    assert len(channel.sent) == 1
    assert channel.sent[0][3] is None
    assert channel.sent[0][5] == "m1"
    assert channel.sent[0][2][0]["text"] == "after reply"


async def test_consume_renders_answer_and_drains_stream(
    channel: FakeChannelTentacle,
    caplog: pytest.LogCaptureFixture,
) -> None:
    drained = False

    async def events() -> AsyncIterator[
        StreamEvents[ChannelOutput] | AgentRunResultEvent[ChannelOutput]
    ]:
        nonlocal drained
        # Thinking + tool passthrough exercise the dispatch; the Default timeline
        # (no streaming transport) drops them and only accumulates the answer text.
        yield PartStartEvent(index=0, part=ThinkingPart(content="hmm"))
        yield FunctionToolCallEvent(
            part=ToolCallPart(tool_name="search", args={"q": "x"}, tool_call_id="t1")
        )
        yield PartStartEvent(index=1, part=TextPart(content="stream "))
        yield PartDeltaEvent(index=1, delta=TextPartDelta(content_delta="me"))
        yield FinalResult[ChannelOutput](output="stream me")
        # Reached only if consume() drains the whole stream past FinalResult.
        drained = True

    with caplog.at_level("WARNING"):
        message_id = await drive(channel, _key(), events())

    assert message_id is not None
    assert len(channel.sent) == 1
    assert channel.sent[0][2][0]["text"] == "stream me"
    assert "no streaming transport" in caplog.text
    assert drained


async def test_consume_renders_raw_text_answer(
    channel: FakeChannelTentacle,
) -> None:
    async def events() -> AsyncIterator[
        StreamEvents[ChannelOutput] | AgentRunResultEvent[ChannelOutput]
    ]:
        # The react graph streams the reply as raw text parts (no normalizer).
        yield PartStartEvent(index=0, part=TextPart(content="raw "))
        yield PartDeltaEvent(index=0, delta=TextPartDelta(content_delta="answer"))
        yield AgentRunResultEvent(AgentRunResult("raw answer"))

    await drive(channel, _key(), events())

    assert len(channel.sent) == 1
    assert channel.sent[0][2][0]["text"] == "raw answer"


async def test_consume_falls_back_to_final_output_when_no_text_streamed(
    channel: FakeChannelTentacle,
) -> None:
    async def events() -> AsyncIterator[
        StreamEvents[ChannelOutput] | AgentRunResultEvent[ChannelOutput]
    ]:
        # No streamed answer text — only the terminal result carries the reply.
        yield AgentRunResultEvent(AgentRunResult("just the final"))

    await drive(channel, _key(), events())

    assert len(channel.sent) == 1
    assert channel.sent[0][2][0]["text"] == "just the final"


async def test_consume_falls_back_to_stringified_final_output(
    channel: FakeChannelTentacle,
) -> None:
    """A run whose answer never streamed still says it once, so the turn is not
    left blank — the result carries the text even when no part event did."""

    async def events() -> AsyncIterator[
        StreamEvents[ChannelOutput] | AgentRunResultEvent[ChannelOutput]
    ]:
        yield AgentRunResultEvent(AgentRunResult("said once, at the end"))

    await drive(channel, _key(), events())

    assert len(channel.sent) == 1
    assert channel.sent[0][2][0]["text"] == "said once, at the end"


async def test_consume_falls_back_to_final_segments_when_no_segments_streamed(
    channel: FakeChannelTentacle,
) -> None:
    await drive(channel, _key(), play(plain_segments(image_file=None)))

    assert len(channel.sent) == 1
    text = channel.sent[0][2][0]["text"]
    assert "## Scenario" in text
    assert "[card]" in text


async def test_consume_renders_streamed_segments(
    channel: FakeChannelTentacle,
) -> None:
    await drive(channel, _key(), play(segments_reply(image_file=None)))

    assert len(channel.sent) == 1
    text = channel.sent[0][2][0]["text"]
    assert "## Scenario" in text
    assert "[card]" in text


async def test_consume_appends_todo_checklist_to_final_message(
    channel: FakeChannelTentacle,
) -> None:
    todo = TodoEntry(
        ref="T1",
        content="Find the docs",
        status="completed",
    )

    async def events() -> AsyncIterator[
        StreamEvents[ChannelOutput] | AgentRunResultEvent[ChannelOutput]
    ]:
        yield checklist(TodoEntry(content="Replaced", status="pending"))
        yield checklist(todo)
        yield PartStartEvent(index=0, part=TextPart(content="done"))

    await drive(channel, _key(), events())

    # The answer-only timeline has no live transport: the latest todo snapshot
    # rides under the final message as a checklist.
    assert len(channel.sent) == 1
    text = channel.sent[0][2][0]["text"]
    assert text.startswith("done")
    assert "Tasks:" in text
    assert "- [x] Find the docs" in text
    assert "Replaced" not in text


async def test_consume_renders_and_marks_action_batch(
    channel: FakeChannelTentacle,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    question = DeferredQuestion(
        tool_name="ask_questions",
        tool_call_id="c1",
        args={"question": "Pick one?"},
    )
    approval = DeferredApproval(
        tool_name="do_thing",
        tool_call_id="c2",
        args=ApprovalRequest(tool_name="do_thing"),
    )
    actions = RecordingDeferredActions()
    monkeypatch.setattr(
        channel.octomate.deferred_actions,
        "mark_action_presented",
        actions.mark_action_presented,
    )

    async def events() -> AsyncIterator[
        StreamEvents[ChannelOutput] | AgentRunResultEvent[ChannelOutput]
    ]:
        yield ActionBatchEvent(
            batch_id="b1", questions=[question], approvals=[approval]
        )

    await drive(channel, _key(), events())

    # The batch renders through the channel's (plaintext) question/approval feelers
    # as a unit, and each presented action is marked with its message id.
    assert len(channel.sent) == 2
    assert "Pick one?" in channel.sent[0][2][0]["text"]
    assert "do_thing" in channel.sent[1][2][0]["text"]
    marked = {str(action_id): message_id for action_id, message_id in actions.marked}
    assert marked[str(question.id)] == "sent-1"
    assert marked[str(approval.id)] == "sent-2"


async def test_consume_renders_streamed_deferred_requests_once(
    channel: FakeChannelTentacle,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    question = DeferredQuestion(
        tool_name="ask_questions",
        tool_call_id="c1",
        args={"question": "Pick one?"},
    )
    approval = DeferredApproval(
        tool_name="do_thing",
        tool_call_id="c2",
        args=ApprovalRequest(tool_name="do_thing"),
    )
    actions = RecordingDeferredActions()
    monkeypatch.setattr(
        channel.octomate.deferred_actions,
        "mark_action_presented",
        actions.mark_action_presented,
    )

    await drive(
        channel,
        _key(),
        play(action_batch(batch_id="b1", questions=[question], approvals=[approval])),
    )

    assert len(channel.sent) == 2
    assert "DeferredToolRequests" not in "\n".join(
        message[2][0]["text"] for message in channel.sent
    )


async def test_consume_skips_plan_tool_events(
    channel: FakeChannelTentacle,
) -> None:
    state = RecordingTimeline()

    await bound(state, channel, _key()).drive(carried(play(plan_tool_noise())))

    # The plan tool call AND its paired result are both dropped.
    assert "tool_start" not in state.names()
    assert "tool_end" not in state.names()
    assert "answer_delta" in state.names()


async def test_drive_timeline_renders_message_sent_and_skips_the_tool(
    channel: FakeChannelTentacle,
) -> None:
    state = RecordingTimeline()

    await bound(state, channel, _key()).drive(carried(play(message_sent())))

    # The `send` tool call/result render nothing (skipped); the
    # MessageSentEvent renders its segments as reply content.
    names = state.names()
    assert "tool_start" not in names
    assert "tool_end" not in names
    sent = [segment for name, segment in state.calls if name == "answer_segment"]
    assert any(str(segment) == "progress update" for segment in sent)


async def test_drive_timeline_dispatches_each_event_kind(
    channel: FakeChannelTentacle,
) -> None:
    state = RecordingTimeline()

    await bound(state, channel, _key()).drive(carried(play(showcase())))

    assert state.names() == [
        "thinking_start",
        "thinking_delta",  # PartStart carries initial content
        "thinking_delta",
        "thinking_end",
        "tool_start",
        "tool_end",
        "todo",  # created x2
        "todo",
        "todo",  # updated
        "todo",  # status changed
        "todo",  # completed
        "todo",  # deleted
        "answer_segment",  # mid-run message
        "answer_segment",  # markdown + card segments
        "answer_segment",
    ]


async def test_drive_timeline_rotates_on_mid_run_notice(
    channel: FakeChannelTentacle,
) -> None:
    state = RecordingTimeline()

    await bound(state, channel, _key()).drive(carried(play(mid_run_notice())))

    # Rotation fires exactly once: after the notice deltas, before the new
    # round's thinking — never for the in-flight tool's result.
    names = state.names()
    assert names.count("rotate") == 1
    assert names.index("rotate") == names.index("answer_delta") + 2
    assert names[names.index("rotate") + 1] == "thinking_start"


async def test_default_timeline_sends_mid_run_notice_as_own_message(
    channel: FakeChannelTentacle,
) -> None:
    await drive(channel, _key(), play(mid_run_notice()))

    # No streaming transport: the notice flushes as its own message when the
    # run continues, and the final answer arrives separately.
    assert len(channel.sent) == 2
    assert "trying another way" in channel.sent[0][2][0]["text"]
    assert "pinning the dependency" in channel.sent[1][2][0]["text"]


async def test_drive_timeline_keeps_draining_after_render_failure(
    channel: FakeChannelTentacle,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class ExplodingTimeline(RecordingTimeline):
        async def answer_delta(self, text: str) -> None:
            raise RuntimeError("render boom")

    state = ExplodingTimeline()
    drained = False

    async def events() -> AsyncIterator[
        StreamEvents[ChannelOutput] | AgentRunResultEvent[ChannelOutput]
    ]:
        nonlocal drained
        for event in streamed_text("a", "b"):
            yield event
        drained = True

    with caplog.at_level("WARNING"):
        await bound(state, channel, _key()).drive(carried(events()))

    assert drained
    assert "timeline render failed" in caplog.text
    # Everything after the failing event is skipped, including the fallback.
    assert state.names() == ["answer_start"]


async def test_start_sub_thread_falls_back_to_main_target(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class MainTargetChannel(FakeChannelTentacle):
        async def start_sub_thread(
            self,
            address: ChannelAddress,
            hint_text: str,
        ) -> ChannelAddress:
            return await ChannelTentacle[RawMessage, NativeMessage].start_sub_thread(
                self, address, hint_text
            )

    channel = MainTargetChannel(id="chan1")
    address = _key()

    with caplog.at_level("WARNING"):
        returned = await channel.start_sub_thread(address, "summon")

    assert returned == address
    assert "does not support sub-thread startup" in caplog.text
    assert len(channel.sent) == 1
    assert channel.sent[0][2][0]["text"] == "summon"


async def test_channel_context_manager_probes_on_enter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = FakeChannelTentacle(id="chan1")
    probed: list[bool] = []
    original = channel.probe

    async def probe() -> None:
        probed.append(True)
        await original()

    monkeypatch.setattr(channel, "probe", probe)

    async with channel as entered:
        assert entered is channel

    assert probed == [True]


async def test_consume_says_nothing_for_a_run_that_parked(
    channel: FakeChannelTentacle,
) -> None:
    """A deferral is not an answer. The backup that renders a final output when
    nothing streamed used to `str()` this one straight into the chat — the whole
    `DeferredToolRequests(calls=[ToolCallPart(...)], metadata={...})` repr, tool
    args and all. A `teleport` hits it every time: it defers with no text before
    it, and resumes wherever it moved to rather than replying here."""

    async def events() -> AsyncIterator[
        StreamEvents[ChannelOutput] | AgentRunResultEvent[ChannelOutput]
    ]:
        requests = DeferredToolRequests(
            calls=[
                ToolCallPart(
                    tool_name="teleport",
                    args={"hint": "Back on Lark!"},
                    tool_call_id="call_teleport",
                )
            ]
        )
        yield AgentRunResultEvent(AgentRunResult(requests))

    await drive(channel, _key(), events())

    assert channel.sent == []


async def test_submerge_returns_text_without_looking_up_an_attachment_owner(
    channel: FakeChannelTentacle, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = AsyncMock()
    monkeypatch.setattr(channel.managers.users, "profile", profile)
    event = MessageEvent(segments=[TextSegment(data={"text": "hello"})])

    result = await channel.submerge(event, addressed=True, required_owner=None)

    assert result is event
    assert result.text_parts() == ["hello"]
    profile.assert_not_awaited()


async def test_attachments_download_and_store_concurrently_without_reordering(
    channel: FakeChannelTentacle,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
) -> None:
    user = await a_user("alice", profiles={channel.id: "alice"})
    files = channel.managers.files
    files.config.max_files_per_message = 2
    files.storage = opendal.AsyncOperator("fs", root=str(tmp_path))
    downloads = channel.recording_ink.downloads
    uploads: list[UploadFile] = []
    started: set[str] = set()
    downloads_ready = asyncio.Event()
    second_stored = asyncio.Event()
    write = files.write

    async def chunks(name: str) -> AsyncIterator[bytes]:
        started.add(name)
        if len(started) == 2:
            downloads_ready.set()
        await downloads_ready.wait()
        yield name.encode()

    for name in ("first.txt", "second.txt"):
        downloads[name] = httpx2.Response(200, content=chunks(name))

    async def store(
        upload: UploadFile, *, owner_id: UUID7 | None = None
    ) -> FileVariant:
        uploads.append(upload)
        if upload.filename == "first.txt":
            await second_stored.wait()
        stored = await write(upload, owner_id=owner_id)
        if upload.filename == "second.txt":
            second_stored.set()
        return stored

    preview = Mock()
    monkeypatch.setattr(channel.ink, "thumbnail_resource", preview)
    monkeypatch.setattr(files, "write", store)
    segments = [FileSegment(data=FileData(file=name)) for name in downloads]
    event = MessageEvent(
        message_id="concurrent",
        user_id="alice",
        segments=[*segments],
    )
    async with asyncio.timeout(2):
        await channel.submerge(event, addressed=True, required_owner=None)
    preview.assert_not_called()
    assert event.segments == segments
    for segment, name in zip(segments, downloads, strict=True):
        assert isinstance(segment.data, StoredFileData)
        assert await files.read(segment.data.file_id, owner_id=user.id) == name.encode()
    assert all(response.is_closed for response in downloads.values())
    assert len(uploads) == 2
    assert all(upload.file.closed for upload in uploads)


async def test_im_resources_cannot_supply_stored_or_workspace_references(
    channel: FakeChannelTentacle,
    in_memory_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    await a_user("alice", profiles={channel.id: "alice"})
    channel.managers.files.storage = opendal.AsyncOperator("fs", root=str(tmp_path))
    channel.recording_ink.downloads["remote"] = download_response(b"ok")
    await channel.ingest(
        {
            "user_id": "alice",
            "chat_id": "alice",
            "segments": [
                TextSegment(data={"text": "hello"}),
                FileSegment(data=StoredFileData(file_id=uuid7())),
                FileSegment(
                    data=HabitatFileData(
                        thread_id=uuid7(),
                        volume_id=uuid7(),
                        relative_path=PurePosixPath("private"),
                    )
                ),
                FileSegment(data=FileData(file="remote")),
            ],
        }
    )
    host = channel.octomate
    assert isinstance(host, FakeOctomate)
    [signal] = host.kicks
    assert isinstance(signal, DrivenAwakeSignal)
    [message] = (await a_loaded_thread(host.threads, signal.address)).messages
    assert signal.messages[0].segments == message.segments
    text, file = message.segments
    assert isinstance(text, TextSegment)
    assert text.data["text"] == "hello"
    assert "annotations" in text.data
    assert [ref.path for ref in text.data["annotations"].references] == [
        "Attachment 1",
        "Attachment 2",
    ]
    assert isinstance(file, FileSegment)
    assert isinstance(file.data, StoredFileData)
    assert channel.recording_ink.downloads["remote"].is_closed


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("policy", ["never", "addressed", "all"])
async def test_channel_checks_attachment_count_before_downloading(
    channel: FakeChannelTentacle,
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
    mixed: bool,
    policy: Literal["never", "addressed", "all"],
) -> None:
    await a_user("alice", profiles={channel.id: "alice"})
    channel.config.attachment_policy = policy
    channel.managers.files.config.max_files_per_message = 1
    second = StoredFileData(file_id=uuid7()) if mixed else FileData(file="second.txt")
    event = MessageEvent(
        user_id="alice",
        segments=[
            FileSegment(data=FileData(file="first.txt")),
            FileSegment(data=second),
        ],
    )
    download = AsyncMock(side_effect=AssertionError("unexpected download"))
    monkeypatch.setattr(channel.ink, "download_file", download)
    await channel.submerge(event, addressed=True, required_owner=None)
    download.assert_not_awaited()
    [notice] = event.segments
    assert isinstance(notice, TextSegment)
    assert notice.data["text"] == ""
    assert "annotations" in notice.data
    [reference] = notice.data["annotations"].references
    assert reference.path == "2 attachments"
    assert reference.note == "Attachment count limit exceeded."


@pytest.mark.parametrize("with_text", [False, True])
async def test_channel_skips_only_oversized_files_and_dispatches_the_message(
    channel: FakeChannelTentacle,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
    with_text: bool,
) -> None:
    user = await a_user("alice", profiles={channel.id: "alice"})
    channel.managers.files.config.max_file_size = ByteSize(3)
    channel.managers.files.storage = opendal.AsyncOperator("fs", root=str(tmp_path))
    oversized = download_response(b"123", b"4")
    oversized.headers.update({"content-length": "1", "content-type": "video/mp4"})
    channel.recording_ink.downloads["remote"] = oversized
    preview = Mock()
    monkeypatch.setattr(channel.ink, "thumbnail_resource", preview)
    raw: RawMessage = {
        "message_id": "oversized",
        "user_id": "alice",
        "chat_id": "alice",
        "segments": [
            FileSegment(data=FileData(file="private-url", name="big.txt", size=4)),
            FileSegment(data=FileData(file="remote", size=1)),
            FileSegment(data=FileData(file="another-url", name="big.txt", size=5)),
        ],
    }
    if with_text:
        channel.recording_ink.downloads["small"] = download_response(b"abc")
        raw["segments"].extend(
            [
                TextSegment(data={"text": "read this"}),
                FileSegment(data=FileData(file="small", name="small.txt", size=3)),
            ]
        )

    await channel.ingest(raw)

    host = channel.octomate
    assert isinstance(host, FakeOctomate)
    [signal] = host.kicks
    assert isinstance(signal, DrivenAwakeSignal)
    [message] = signal.messages
    [saved] = (await a_loaded_thread(host.threads, signal.address)).messages
    assert saved.segments == message.segments
    assert saved.message_text == ("read this" if with_text else "")
    text, *kept = saved.segments
    assert isinstance(text, TextSegment)
    assert "annotations" in text.data
    notices = text.data["annotations"].references
    assert [ref.path for ref in notices] == ["big.txt", "Attachment 2", "big.txt (3)"]
    assert all(ref.note == "Attachment size limit exceeded." for ref in notices)
    assert len(kept) == int(with_text)
    if with_text:
        [file] = kept
        assert isinstance(file, FileSegment)
        assert isinstance(file.data, StoredFileData)
        assert (
            await channel.managers.files.read(file.data.file_id, owner_id=user.id)
            == b"abc"
        )
    preview.assert_not_called()
    assert oversized.is_closed


async def test_oversized_channel_preview_keeps_the_original(
    channel: FakeChannelTentacle,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
) -> None:
    user = await a_user("alice", profiles={channel.id: "alice"})
    channel.managers.files.config.max_file_size = ByteSize(3)
    channel.managers.files.storage = opendal.AsyncOperator("fs", root=str(tmp_path))
    original = download_response(b"123")
    channel.recording_ink.downloads["remote"] = original
    thumbnail = download_response(b"123", b"4")
    channel.recording_ink.downloads["thumbnail"] = thumbnail
    preview = Mock(return_value=FileData(file="thumbnail", size=1))
    store = AsyncMock(wraps=channel.managers.files.store_attachment)
    monkeypatch.setattr(channel.ink, "thumbnail_resource", preview)
    monkeypatch.setattr(channel.managers.files, "store_attachment", store)
    event = MessageEvent(
        user_id="alice",
        segments=[FileSegment(data=FileData(file="remote", name="clip.mp4"))],
    )

    await channel.submerge(event, addressed=True, required_owner=None)

    preview.assert_called_once()
    assert thumbnail.is_closed
    store.assert_awaited_once_with(ANY, owner_id=user.id, preview=None)
    [file] = event.segments
    assert isinstance(file, FileSegment)
    assert isinstance(file.data, StoredFileData)
    assert (
        await channel.managers.files.read(file.data.file_id, owner_id=user.id) == b"123"
    )
    assert original.is_closed


async def test_attachment_failure_closes_pending_downloads_and_writes(
    channel: FakeChannelTentacle,
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
) -> None:
    await a_user("alice", profiles={channel.id: "alice"})
    reading = asyncio.Event()

    async def slow_download() -> AsyncIterator[bytes]:
        yield b"partial"
        reading.set()
        await asyncio.Event().wait()

    downloads = channel.recording_ink.downloads
    downloads["reading.txt"] = httpx2.Response(200, content=slow_download())
    for name in ("pending.txt", "failed.txt"):
        downloads[name] = download_response(b"content")
    uploads: list[UploadFile] = []
    pending = asyncio.Event()
    cancelled = asyncio.Event()

    async def store(
        upload: UploadFile, *, owner_id: UUID7 | None = None
    ) -> FileVariant:
        uploads.append(upload)
        if upload.filename == "failed.txt":
            await reading.wait()
            await pending.wait()
            raise RuntimeError("storage failed")
        pending.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        raise AssertionError("The pending write should have been cancelled")

    monkeypatch.setattr(channel.managers.files, "write", store)
    event = MessageEvent(
        user_id="alice",
        segments=[FileSegment(data=FileData(file=name)) for name in downloads],
    )
    async with asyncio.timeout(2):
        with pytest.raises(ExceptionGroup) as caught:
            await channel.submerge(event, addressed=True, required_owner=None)
    assert len(caught.value.exceptions) == 1
    assert str(caught.value.exceptions[0]) == "storage failed"
    assert cancelled.is_set()
    assert all(response.is_closed for response in downloads.values())
    assert len(uploads) == 2
    assert all(upload.file.closed for upload in uploads)


async def test_failed_attachment_download_does_not_dispatch_an_incomplete_prompt(
    channel: FakeChannelTentacle,
    in_memory_engine: AsyncEngine,
) -> None:
    await a_user("alice", profiles={channel.id: "alice"})
    await channel.ingest(
        {
            "message_id": "failed-download",
            "user_id": "alice",
            "chat_id": "alice",
            "chat_type": "dm",
            "segments": [
                TextSegment(data={"text": "read this"}),
                FileSegment(data=FileData(file="missing")),
            ],
        }
    )
    host = channel.octomate
    assert isinstance(host, FakeOctomate)
    assert not host.kicks
    thread = await host.threads.ensure(_key(channel_id=channel.id))
    assert (
        await host.threads.find_message(thread.id, "failed-download", "inbound") is None
    )
