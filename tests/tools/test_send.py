"""The MCP send tool publishes once through the core nerve and records delivery."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from dataclasses import replace
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar, cast
from unittest.mock import AsyncMock, Mock, call

import httpx2
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from pydantic import SecretStr, TypeAdapter
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.test import TestModel
from slack_sdk.errors import SlackRequestError
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config import ChannelConfig, SlackChannelConfig
from octomate.config.channels import FastapiChannelConfig
from octomate.events import MessageSentEvent
from octomate.habitat import HabitatError, NativeHabitat
from octomate.managers.files import FileManager
from octomate.managers.gateway import GatewayManager, OctomateSession, delivery_groups
from octomate.managers.invocation import Invocation
from octomate.managers.user import UserManager
from octomate.nerve import ChannelTopic, Nerves
from octomate.schemas.conversation import ChannelAddress, ChatType
from octomate.schemas.files import FileVariant
from octomate.schemas.segments import (
    FileSegment,
    HabitatFileData,
    MarkdownSegment,
    ReplySegment,
    StoredFileData,
    TextSegment,
)
from octomate.schemas.triage import DIRECT_TARGET, DirectTarget
from octomate.schemas.user import UserProfile
from octomate.schemas.workspaces import Workspace
from octomate.tentacles.agent import AgentDeps, AgentTentacle
from octomate.tentacles.channel import ChannelSurfaces
from octomate.tentacles.fastapi.base import FastapiTentacle
from octomate.types.json import JsonObject
from tentacles.inkling.agent import Agent
from tentacles.slack import SlackTentacle
from tests.managers.test_file_materialization import destination as destination
from tests.managers.test_file_materialization import files as files
from tests.managers.test_file_materialization import stored as stored
from tests.support.agents import FakeAgent, ScriptedStream, ScriptedTurn
from tests.support.channels import FakeChannelTentacle, FakeOctomate
from tests.support.managers import FakeThreadManager, a_workspace_manager
from tests.support.mcp import core_tool_capabilities, core_tool_server, gateway_schemas
from tests.support.nerve import drawing, held
from tests.support.users import a_user, an_owned_profile

pytestmark = pytest.mark.usefixtures("in_memory_engine")


class _NoDmChannel(FakeChannelTentacle):
    surfaces: ClassVar[ChannelSurfaces] = ChannelSurfaces(sub_thread=True)


def _gate(
    *,
    direct_messages: bool = True,
    already_private: bool = False,
    chat_type: ChatType | None = None,
) -> OctomateSession:
    """A routing-only gate: on a channel with direct messages unless asked
    otherwise, answering from a group unless asked to be in the DM already.

    `chat_type` overrides the type the surface reports without changing whether it
    is private — an assistant pane is a thread only one person can read."""
    threads = FakeThreadManager()
    return OctomateSession(
        user_profile=an_owned_profile(),
        nerves=Nerves(),
        channel_routes={},
        current_agent_id="inkling",
        channels={"im": FakeChannelTentacle() if direct_messages else _NoDmChannel()},
        conversation_address=ChannelAddress(
            channel_tentacle_id="im",
            chat_type=chat_type or ("dm" if already_private else "group"),
            chat_id="room",
            user_id="alice",
            shared=not already_private,
        ),
        files=threads.files,
        projects=a_workspace_manager().projects,
        threads=threads,
        users=threads.users,
    )


async def test_send_reports_publication_and_announces_event() -> None:
    session = _gate()
    threads = FakeThreadManager()
    async with (
        session.nerves.events.subscribe(ChannelTopic("im")) as events,
        Client(core_tool_server(session, threads=threads)) as client,
    ):
        result = await client.call_tool(
            "gateway_send",
            {"segments": [{"type": "markdown", "data": {"text": "halfway there"}}]},
        )
        [sent] = [impulse.event for impulse in held(events)]
    assert result.structured_content == {
        "status": "published",
        "thread_message_id": str(threads.outbounds[0].id),
        "deliveries": [],
        "failure": None,
    }
    assert isinstance(sent, MessageSentEvent)
    assert sent.segments == [MarkdownSegment(data={"text": "halfway there"})]
    assert sent.destination == session.conversation_address
    assert len(threads.outbounds) == 1
    assert sent.thread_message_id == threads.outbounds[0].id


@pytest.mark.parametrize("reply_id", ["", " ", "#msg:", "#msg: "])
async def test_send_rejects_empty_reply_ids_before_publication(reply_id: str) -> None:
    session = _gate()
    threads = FakeThreadManager()
    async with (
        session.nerves.events.subscribe(ChannelTopic("im")) as events,
        Client(core_tool_server(session, threads=threads)) as client,
    ):
        with pytest.raises(ToolError, match="Reply message ID must not be empty"):
            await client.call_tool(
                "gateway_send",
                {
                    "segments": [
                        {"type": "reply", "data": {"id": reply_id}},
                        {"type": "text", "data": {"text": "answer"}},
                    ]
                },
            )
        assert not held(events)
    assert not threads.outbounds


@pytest.fixture
def slack_uploads(monkeypatch: pytest.MonkeyPatch) -> list[httpx2.Request]:
    requests: list[httpx2.Request] = []

    def accept(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200)

    monkeypatch.setattr(
        httpx2,
        "AsyncClient",
        partial(httpx2.AsyncClient, transport=httpx2.MockTransport(accept)),
    )
    return requests


@pytest.fixture
async def slack(
    monkeypatch: pytest.MonkeyPatch, slack_uploads: list[httpx2.Request]
) -> AsyncGenerator[SlackTentacle]:
    host = FakeOctomate()
    channel = SlackTentacle(
        "im",
        host,
        config=SlackChannelConfig(
            app_id="A-test",
            bot_token=SecretStr("xoxb-test"),
            app_token=SecretStr("xapp-test"),
            agents=["inkling"],
        ),
        managers=host.managers,
    )
    channel.self_profile = UserProfile(channel_user_id="bot", name="Bot")

    async def reserve(*, filename: str, length: int) -> JsonObject:
        file_id = f"F{len(slack_uploads) + 1}"
        return {"file_id": file_id, "upload_url": f"https://files.slack.test/{file_id}"}

    monkeypatch.setattr(channel.ink.client, "files_getUploadURLExternal", reserve)
    monkeypatch.setattr(
        channel.ink.client,
        "conversations_open",
        AsyncMock(return_value={"channel": {"id": "D1"}}),
    )
    async with channel.ink:
        yield channel


def test_delivery_groups_preserve_original_indices_across_replies_and_files() -> None:
    reply = ReplySegment(data={"id": "42"})
    intro = TextSegment(data={"text": "Report"})
    details = MarkdownSegment(data={"text": "**Results**"})
    pdf = FileSegment(data=StoredFileData(file_id=uuid7()))
    image = FileSegment(data=StoredFileData(file_id=uuid7()))
    end = TextSegment(data={"text": "Done"})

    assert list(delivery_groups([reply, intro, details, pdf, image, end])) == [
        (1, [intro, details]),
        (3, pdf),
        (4, image),
        (5, [end]),
    ]


@pytest.mark.parametrize("kind", ["here", "dm"])
async def test_send_binds_paths_to_the_source_and_preserves_owned_ids(
    destination: tuple[Invocation, Path],
    files: FileManager,
    stored: FileVariant,
    kind: str,
    slack: SlackTentacle,
    slack_uploads: list[httpx2.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invocation, attachments = destination
    project = attachments.parent / "project"
    project.mkdir()
    if isinstance(invocation.habitat, NativeHabitat):
        invocation.habitat.mounts["working"][invocation.volume.id] = PurePosixPath(
            project
        )
    (project / "result.txt").write_text("result")
    copy = await files.materialize(stored.id, invocation=invocation)
    assert invocation.attachments is not None
    path = invocation.attachments.parent / copy.relative_path
    (attachments / copy.relative_path).write_bytes(b"edited")
    api = Mock()
    api.upload = AsyncMock(
        side_effect=[{"files": [{"id": f"F{i}"}]} for i in range(1, 4)]
    )
    api.post = AsyncMock(return_value={"ts": "123"})
    monkeypatch.setattr(slack.ink.client, "files_completeUploadExternal", api.upload)
    monkeypatch.setattr(slack.ink.client, "chat_postMessage", api.post)
    threads = FakeThreadManager(files=files)
    session = replace(
        _gate(),
        channels={"im": slack},
        nerves=slack.managers.nerves,
        conversation_address=ChannelAddress(
            "im", "thread", "C1", "alice", "101", shared=True
        ),
        user_profile=UserProfile(
            channel_tentacle_id="im",
            channel_user_id="alice",
            user_id=invocation.owner_id,
        ),
        thread_id=invocation.thread_id,
        conversation_id=invocation.conversation.id,
        files=files,
        threads=threads,
    )
    gateway = GatewayManager()
    async with (
        gateway.driving(session),
        gateway.bind_invocation(invocation),
        drawing(slack),
        session.nerves.events.subscribe(ChannelTopic("im")) as events,
        Client(core_tool_server(session, threads=threads)) as client,
    ):
        result = await client.call_tool(
            "gateway_send",
            {
                "destination": {"kind": kind},
                "segments": [
                    {"type": "file", "data": {"file": "result.txt"}},
                    {"type": "markdown", "data": {"text": "report"}},
                    {"type": "file", "data": {"file": str(path)}},
                    {"type": "file", "data": {"file_id": str(stored.id)}},
                ],
            },
        )
        [sent] = [impulse.event for impulse in held(events)]
    assert session.invocation is None
    assert isinstance(sent, MessageSentEvent)
    assert sent.destination is not None
    assert sent.destination.chat_type == ("dm" if kind == "dm" else "thread")
    chat, thread = ("D1", None) if kind == "dm" else ("C1", "101")
    assert [request.content for request in slack_uploads] == [
        b"result",
        b"edited",
        await files.read(stored.id, owner_id=stored.owner_id),
    ]
    assert api.mock_calls == [
        call.upload(
            channel_id=chat,
            files=[{"id": "F1", "title": "result.txt"}],
            thread_ts=thread,
        ),
        call.post(
            channel=chat, text="report", **({"thread_ts": thread} if thread else {})
        ),
        call.upload(
            channel_id=chat,
            files=[{"id": "F2", "title": "diagram.png"}],
            thread_ts=thread,
        ),
        call.upload(
            channel_id=chat,
            files=[{"id": "F3", "title": "diagram.png"}],
            thread_ts=thread,
        ),
    ]
    [recorded] = threads.outbounds
    assert result.structured_content == {
        "status": "delivered",
        "thread_message_id": str(recorded.id),
        "deliveries": [
            {
                "kind": "file",
                "segment_index": 0,
                "filename": "result.txt",
                "platform_id": "F1",
            },
            {"kind": "message", "segment_index": 1, "platform_id": "123"},
            {
                "kind": "file",
                "segment_index": 2,
                "filename": "diagram.png",
                "platform_id": "F2",
            },
            {
                "kind": "file",
                "segment_index": 3,
                "filename": "diagram.png",
                "platform_id": "F3",
            },
        ],
        "failure": None,
    }
    assert recorded.platform_message_id == "F1"
    assert recorded.segments == sent.segments
    assert sent.segments == [
        FileSegment(
            data=HabitatFileData(
                thread_id=invocation.thread_id,
                volume_id=invocation.volume.id,
                relative_path=PurePosixPath("result.txt"),
            )
        ),
        MarkdownSegment(data={"text": "report"}),
        FileSegment(
            data=HabitatFileData(
                thread_id=invocation.thread_id,
                volume_id=copy.volume_id,
                relative_path=copy.relative_path,
            )
        ),
        FileSegment(data=StoredFileData(file_id=stored.id)),
    ]


async def test_turn_waits_for_an_external_file_send_before_releasing_its_invocation(
    destination: tuple[Invocation, Path],
    files: FileManager,
    stored: FileVariant,
    slack: SlackTentacle,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invocation, _ = destination
    copy = await files.materialize(stored.id, invocation=invocation)
    assert invocation.attachments is not None
    path = invocation.attachments.parent / copy.relative_path
    threads = FakeThreadManager(files=files)
    session = replace(
        _gate(),
        channels={"im": slack},
        files=files,
        threads=threads,
        conversation_id=invocation.conversation.id,
    )
    assert invocation.owner_id is not None
    session.owner_id = invocation.owner_id
    gateway = GatewayManager()
    uploading = asyncio.Event()
    ending = asyncio.Event()

    async def upload(
        *, channel_id: str, files: list[dict[str, str]], thread_ts: str | None
    ) -> JsonObject:
        uploading.set()
        await ending.wait()
        assert session.invocation is invocation
        assert not threads.outbounds
        return {"files": [{"id": "F1"}]}

    monkeypatch.setattr(slack.ink.client, "files_completeUploadExternal", upload)
    async with (
        gateway.driving(session),
        session.nerves.events.subscribe(ChannelTopic("im")) as events,
        Client(core_tool_server(session, threads=threads)) as client,
        asyncio.timeout(5),
        asyncio.TaskGroup() as tasks,
    ):
        async with gateway.bind_invocation(invocation):
            tasks.create_task(
                client.call_tool(
                    "gateway_send",
                    {"segments": [{"type": "file", "data": {"file": str(path)}}]},
                )
            )
            await uploading.wait()
            ending.set()
        assert session.invocation is None
        [sent] = held(events)
        [recorded] = threads.outbounds
        assert isinstance(sent.event, MessageSentEvent)
        assert sent.event.thread_message_id == recorded.id


async def test_unsupported_upload_refuses_instead_of_publishing_a_file_placeholder(
    files: FileManager, stored: FileVariant
) -> None:
    threads = FakeThreadManager(files=files)
    session = replace(_gate(), files=files, threads=threads)
    assert stored.owner_id is not None
    session.owner_id = stored.owner_id
    async with (
        session.nerves.events.subscribe(ChannelTopic("im")) as events,
        Client(core_tool_server(session, threads=threads)) as client,
    ):
        with pytest.raises(ToolError, match="does not support file uploads"):
            await client.call_tool(
                "gateway_send",
                {"segments": [{"type": "file", "data": {"file_id": str(stored.id)}}]},
            )
        assert not held(events)
    assert not threads.outbounds
    assert not files.lock(stored.id).locked()


async def test_trunkline_receives_file_references_without_platform_upload(
    files: FileManager, stored: FileVariant
) -> None:
    host = FakeOctomate()
    channel = FastapiTentacle(
        "im",
        host,
        config=FastapiChannelConfig(agents=["inkling"]),
        managers=host.managers,
    )
    channel.self_profile = await channel.ink.inspect()
    threads = FakeThreadManager(files=files)
    session = replace(_gate(), channels={"im": channel}, files=files, threads=threads)
    assert stored.owner_id is not None
    session.owner_id = stored.owner_id
    async with (
        session.nerves.events.subscribe(ChannelTopic("im")) as events,
        Client(core_tool_server(session, threads=threads)) as client,
    ):
        result = await client.call_tool(
            "gateway_send",
            {"segments": [{"type": "file", "data": {"file_id": str(stored.id)}}]},
        )
        [sent] = held(events)
    assert isinstance(sent.event, MessageSentEvent)
    assert result.data.status == "published"
    assert result.data.deliveries == []
    assert result.data.thread_message_id == str(sent.event.thread_message_id)
    assert not sent.event.presented
    assert sent.event.segments == [FileSegment(data=StoredFileData(file_id=stored.id))]


@pytest.mark.parametrize("rejected", [True, False])
async def test_unconfirmed_upload_leaves_no_success_event_or_ledger_row(
    files: FileManager,
    stored: FileVariant,
    slack: SlackTentacle,
    monkeypatch: pytest.MonkeyPatch,
    rejected: bool,
) -> None:
    upload = AsyncMock(
        return_value={"files": []},
        side_effect=SlackRequestError("upload failed") if rejected else None,
    )
    monkeypatch.setattr(slack.ink.client, "files_completeUploadExternal", upload)
    threads = FakeThreadManager(files=files)
    session = replace(_gate(), channels={"im": slack}, files=files, threads=threads)
    assert stored.owner_id is not None
    session.owner_id = stored.owner_id
    async with (
        session.nerves.events.subscribe(ChannelTopic("im")) as events,
        Client(core_tool_server(session, threads=threads)) as client,
    ):
        with pytest.raises(ToolError, match="did not confirm"):
            await client.call_tool(
                "gateway_send",
                {
                    "segments": [
                        {"type": "reply", "data": {"id": "42"}},
                        {"type": "file", "data": {"file_id": str(stored.id)}},
                    ]
                },
            )
        assert not held(events)
    assert upload.await_args is not None
    assert upload.await_args.kwargs["thread_ts"] == "42"
    assert not threads.outbounds
    assert not files.lock(stored.id).locked()


@pytest.mark.parametrize("failure", ["message", "file", "exception"])
async def test_partial_send_reports_and_records_only_confirmed_segments(
    files: FileManager,
    stored: FileVariant,
    slack: SlackTentacle,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    upload = AsyncMock(
        side_effect=[
            {"files": [{"id": "F1"}]},
            RuntimeError("/private/path") if failure == "exception" else {"files": []},
        ]
    )
    post = AsyncMock(return_value={} if failure == "message" else {"ts": "123"})
    monkeypatch.setattr(slack.ink.client, "files_completeUploadExternal", upload)
    monkeypatch.setattr(slack.ink.client, "chat_postMessage", post)
    threads = FakeThreadManager(files=files)
    session = replace(_gate(), channels={"im": slack}, files=files, threads=threads)
    assert stored.owner_id is not None
    session.owner_id = stored.owner_id
    file = {"type": "file", "data": {"file_id": str(stored.id)}}
    async with (
        session.nerves.events.subscribe(ChannelTopic("im")) as events,
        Client(core_tool_server(session, threads=threads)) as client,
    ):
        result = await client.call_tool(
            "gateway_send",
            {
                "segments": [
                    {"type": "reply", "data": {"id": "#msg:42"}},
                    file,
                    {"type": "markdown", "data": {"text": "report"}},
                    file,
                    file,
                ]
            },
            raise_on_error=False,
        )
        [sent] = [impulse.event for impulse in held(events)]
    assert result.is_error
    assert result.structured_content is not None
    report = result.structured_content
    assert report["status"] == "partial"
    assert "/private/path" not in str(result.content)
    confirmed = [
        {
            "kind": "file",
            "segment_index": 1,
            "filename": stored.name,
            "platform_id": "F1",
        },
        {"kind": "message", "segment_index": 2, "platform_id": "123"},
    ]
    failed_index = 2 if failure == "message" else 3
    assert report["failure"]["segment_index"] == failed_index
    assert report["deliveries"] == confirmed[: failed_index - 1]
    assert isinstance(sent, MessageSentEvent)
    assert sent.presented
    [recorded] = threads.outbounds
    assert str(recorded.id) == report["thread_message_id"]
    assert recorded.platform_message_id == "F1"
    assert recorded.reply_id == "42"
    assert recorded.segments[0] == ReplySegment(data={"id": "#msg:42"})
    assert upload.await_args_list[0].kwargs["thread_ts"] == "42"
    assert recorded.segments == sent.segments
    assert len(recorded.segments) == failed_index
    assert upload.await_count == (1 if failure == "message" else 2)
    assert not files.lock(stored.id).locked()


async def test_invalid_files_refuse_the_entire_send_before_opening_a_dm(
    destination: tuple[Invocation, Path],
    files: FileManager,
    stored: FileVariant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invocation, attachments = destination
    copy = await files.materialize(stored.id, invocation=invocation)
    assert invocation.attachments is not None
    path = invocation.attachments.parent / copy.relative_path
    (attachments / "private").write_bytes(b"another thread")
    (attachments / copy.relative_path.parent / "escape").symlink_to(
        attachments / "private"
    )
    threads = FakeThreadManager(files=files)
    channel = FakeChannelTentacle()
    session = replace(_gate(), channels={"im": channel}, files=files, threads=threads)
    async with (
        session.nerves.events.subscribe(ChannelTopic("im")) as events,
        Client(core_tool_server(session, threads=threads)) as client,
    ):

        async def refuse(
            data: JsonObject, reason: str = "Attachment unavailable"
        ) -> None:
            with pytest.raises(ToolError, match=reason):
                await client.call_tool(
                    "gateway_send",
                    {
                        "destination": {"kind": "dm"},
                        "segments": [
                            {"type": "markdown", "data": {"text": "private"}},
                            {"type": "file", "data": data},
                        ],
                    },
                )

        await refuse({"file_id": str(stored.id)})
        await refuse({"file": str(path)}, "active workspace")
        session.invocation = invocation
        await refuse({"file": str(path)}, "active workspace")
        assert invocation.owner_id is not None
        session.owner_id = invocation.owner_id
        await refuse(
            {
                "thread_id": str(copy.thread_id),
                "volume_id": str(copy.volume_id),
                "relative_path": str(copy.relative_path),
            },
            "Supply a file path or file_id",
        )
        await refuse({"file": str(path.parent)})
        await refuse({"file": str(path.parent / "missing")})
        await refuse({"file": str(path.parent / "escape")})
        await refuse({"file": str(path.parent / ".." / path.parent.name / path.name)})
        await refuse({"file": "/outside"})
        with monkeypatch.context() as patched:
            patched.setattr(
                Workspace,
                "open_file",
                Mock(side_effect=HabitatError("Habitat RPC is unavailable")),
            )
            await refuse({"file": str(path)})
        await files.storage.delete(stored.key)
        await refuse({"file_id": str(stored.id)})
        assert not held(events)
    assert not threads.outbounds
    assert not channel.opened_dms


async def test_send_tool_exposes_no_channel_fields() -> None:
    schema = (await gateway_schemas(_gate()))["send"]
    properties = schema["properties"]
    assert isinstance(properties, dict)
    assert set(properties) == {"segments", "destination"}
    destination = TypeAdapter(JsonObject).validate_python(properties["destination"])
    variants = TypeAdapter(list[JsonObject]).validate_python(destination["oneOf"])
    kinds = []
    for variant in variants:
        fields = TypeAdapter(dict[str, JsonObject]).validate_python(
            variant["properties"]
        )
        kinds.append(fields["kind"]["const"])
    assert set(kinds) == {"dm", "here"}
    rendered = json.dumps(schema)
    assert '"reply"' in rendered
    assert '"review"' in rendered
    for runtime_state in ("im", "alice", "room", "lark"):
        assert f'"{runtime_state}"' not in rendered


async def test_send_carries_the_named_destination() -> None:
    session = _gate()
    async with (
        session.nerves.events.subscribe(ChannelTopic("im")) as events,
        Client(core_tool_server(session)) as client,
    ):
        await client.call_tool(
            "gateway_send",
            {
                "segments": [{"type": "markdown", "data": {"text": "summary"}}],
                "destination": {"kind": "dm"},
            },
        )
        [sent] = [impulse.event for impulse in held(events)]
    assert isinstance(sent, MessageSentEvent)
    assert sent.destination is not None
    assert sent.destination.chat_type == "dm"
    assert sent.destination.user_id == "alice"


async def test_inkling_agent_send_tool_publishes_once_end_to_end() -> None:
    session = _gate()
    agent = Agent(
        TestModel(), deps_type=AgentDeps, capabilities=core_tool_capabilities(session)
    )
    script = ScriptedStream(
        turns=[
            ScriptedTurn(
                tool_name="gateway_send",
                args={"segments": [{"type": "markdown", "data": {"text": "progress"}}]},
                tool_call_id="call_send_1",
            ),
            "done",
        ]
    )
    async with session.nerves.events.subscribe(ChannelTopic("im")) as events:
        result = await agent.run(
            "send something",
            deps=Octomate().managers,
            conversation_id=str(uuid7()),
            model=FunctionModel(stream_function=script, model_name="scripted"),
        )
        [sent] = [impulse.event for impulse in held(events)]
    assert result.output == "done"
    assert isinstance(sent, MessageSentEvent)
    assert [str(segment) for segment in sent.segments] == ["progress"]


async def test_send_to_dm_is_refused_where_there_are_none() -> None:
    session = _gate(direct_messages=False)
    async with Client(core_tool_server(session)) as client:
        with pytest.raises(ToolError, match="no direct messages"):
            await client.call_tool(
                "gateway_send", {"segments": [], "destination": {"kind": "dm"}}
            )
        result = await client.call_tool("gateway_send", {"segments": []})
        assert result.data.status == "published"


@pytest.mark.parametrize("chat_type", ["dm", "thread"])
async def test_send_to_dm_from_a_private_surface_stays_here(
    chat_type: ChatType,
) -> None:
    session = _gate(already_private=True, chat_type=chat_type)
    assert session.private_blocked_by == "already_private"
    assert await session.resolve_send(DIRECT_TARGET) is None
    async with (
        session.nerves.events.subscribe(ChannelTopic("im")) as events,
        Client(core_tool_server(session)) as client,
    ):
        await client.call_tool(
            "gateway_send", {"segments": [], "destination": {"kind": "dm"}}
        )
        [sent] = [impulse.event for impulse in held(events)]
    assert isinstance(sent, MessageSentEvent)
    assert sent.destination == session.conversation_address


async def test_send_reaches_another_channel_the_asker_is_registered_on(
    in_memory_engine: None,
) -> None:
    await a_user("luhui", profiles={"im": "alice", "lark": "ou_alice"})
    users = UserManager()
    profile = await users.ensure_profile("im", UserProfile(channel_user_id="alice"))
    session = replace(_gate(), users=users, user_profile=profile)
    session.channels["lark"] = FakeChannelTentacle(
        "lark", config=ChannelConfig(type="fake", agents=["other"])
    )
    session.destination_cache = []
    assert await session.resolve_send(DirectTarget(channel="lark")) == ChannelAddress(
        "lark", "dm", "", "ou_alice"
    )
    async with (
        session.nerves.events.subscribe(ChannelTopic("lark")) as events,
        Client(core_tool_server(session)) as client,
    ):
        await client.call_tool(
            "gateway_send",
            {"segments": [], "destination": {"kind": "dm", "channel": "lark"}},
        )
        [sent] = [impulse.event for impulse in held(events)]
        with pytest.raises(ToolError, match="No connected channel 'napcat'"):
            await client.call_tool(
                "gateway_send",
                {"segments": [], "destination": {"kind": "dm", "channel": "napcat"}},
            )
    assert isinstance(sent, MessageSentEvent)
    assert sent.destination is not None
    assert sent.destination.channel_tentacle_id == "lark"
    assert sent.destination.user_id == "ou_alice"


async def test_inspect_reveals_where_else_the_asker_can_be_reached() -> None:
    lark = ChannelAddress("lark", "dm", "", "ou_123")
    session = _gate()
    session.destination_cache = [lark]
    assert lark in await session.inspect("destinations")


async def test_the_gate_works_out_where_else_the_asker_is(
    in_memory_engine: None,
) -> None:
    """The computation the gate now owns: registry link → reachable destination.

    Only channels that are connected, have direct messages, and serve an agent —
    somewhere nobody could answer from is not somewhere this can go.
    """
    await a_user(
        "luhui", profiles={"im": "alice", "lark": "ou_alice", "mute": "m_alice"}
    )
    users = UserManager()
    here = await users.ensure_profile("im", UserProfile(channel_user_id="alice"))

    lark = FakeChannelTentacle(
        id="lark",
        config=ChannelConfig(type="fake", agents=["other"]),
    )
    # Routes only to an agent this gate does not have, so it is not offered
    # however reachable it looks.
    mute = FakeChannelTentacle(
        id="mute",
        config=ChannelConfig(type="fake", agents=["absent"]),
    )

    session = replace(_gate(), users=users, user_profile=here)
    session.channels = {"im": FakeChannelTentacle(), "lark": lark, "mute": mute}
    session.agents = {"other": cast(AgentTentacle[Any, Any], FakeAgent(id="other"))}

    assert await session.destinations() == [
        ChannelAddress("im", "dm", "", "alice"),
        ChannelAddress("lark", "dm", "", "ou_alice"),
    ]
    # Computed once and kept: a gateway lasts one turn.
    assert await session.destinations() is await session.destinations()
