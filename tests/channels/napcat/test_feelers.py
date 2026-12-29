from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from pathlib import Path

import httpx2
import pytest
from pydantic import TypeAdapter
from pydantic_ai import AgentRunResult, AgentRunResultEvent
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models.function import (
    AgentInfo,
    DeltaToolCall,
    DeltaToolCalls,
    FunctionModel,
)

from octomate import Octomate
from octomate.config import NapcatChannelConfig
from octomate.events import (
    MessageSentEvent,
    ResultSegmentEvent,
    ResultTextDeltaEvent,
)
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.segments import (
    AtData,
    AtSegment,
    MarkdownSegment,
    MessageSegment,
    ReplySegment,
)
from octomate.schemas.todos import TodoEntry
from octomate.types.json import JsonObject
from tentacles.inkling import InklingTentacle
from tentacles.inkling.prompts import SYSTEM_PROMPT
from tentacles.napcat import NapcatTentacle
from tentacles.napcat.ink import NapcatInk
from tests.support.agents import inkling_config
from tests.support.channels import drive, stored_segment
from tests.support.scenarios import ChannelScript, checklist, play, streamed_text
from tests.support.users import a_user


@pytest.fixture
async def napcat_output() -> AsyncIterator[
    tuple[NapcatTentacle, ChannelAddress, list[JsonObject]]
]:
    host = Octomate()
    channel = NapcatTentacle(
        "napcat",
        host,
        config=NapcatChannelConfig(
            agents=["inkling"],
            ws_url="ws://napcat.test",
            http_url="http://napcat.test",
        ),
        managers=host.managers,
    )
    assert isinstance(channel.ink, NapcatInk)
    await channel.ink.httpx.aclose()
    posts: list[JsonObject] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        posts.append(TypeAdapter(JsonObject).validate_json(request.content))
        return httpx2.Response(
            200,
            json={"status": "ok", "retcode": 0, "data": {"message_id": "msg-1"}},
        )

    async with httpx2.AsyncClient(
        base_url=channel.ink.http_url, transport=httpx2.MockTransport(respond)
    ) as client:
        channel.ink.httpx = client
        yield (
            channel,
            ChannelAddress("napcat", "group", "2002", "3003"),
            posts,
        )


@pytest.mark.parametrize("streamed", [True, False])
@pytest.mark.usefixtures("in_memory_engine")
async def test_timeline_preserves_native_segments(
    napcat_output: tuple[NapcatTentacle, ChannelAddress, list[JsonObject]],
    tmp_path: Path,
    streamed: bool,
) -> None:
    channel, address, posts = napcat_output
    owner = await a_user()
    image = await stored_segment(
        channel, owner.id, tmp_path / "pic.png", b"image-bytes"
    )
    file = await stored_segment(
        channel, owner.id, tmp_path / "report.pdf", b"file-bytes"
    )
    segments: list[MessageSegment] = [
        ReplySegment(data={"id": "1001"}),
        AtSegment(data=AtData(user_id="3003", name="Alice")),
        MarkdownSegment(data={"text": "hello **Alice**"}),
        image,
        file,
    ]
    events: ChannelScript = (
        [ResultSegmentEvent(segment=segment) for segment in segments]
        if streamed
        else []
    )
    events.append(AgentRunResultEvent(AgentRunResult(segments)))

    assert await drive(channel, address, play(events), owner_id=owner.id) == "msg-1"

    assert posts == [
        {
            "group_id": "2002",
            "message": [
                {"type": "reply", "data": {"id": "1001"}},
                {"type": "at", "data": {"qq": "3003"}},
                {"type": "text", "data": {"text": "hello Alice"}},
            ],
        },
        {
            "group_id": "2002",
            "message": [
                {"type": "reply", "data": {"id": "1001"}},
                {
                    "type": "image",
                    "data": {
                        "file": f"base64://{base64.b64encode(b'image-bytes').decode()}"
                    },
                },
            ],
        },
        {
            "group_id": "2002",
            "message": [
                {"type": "reply", "data": {"id": "1001"}},
                {
                    "type": "file",
                    "data": {
                        "file": f"base64://{base64.b64encode(b'file-bytes').decode()}",
                        "name": "report.pdf",
                    },
                },
            ],
        },
    ]


async def test_timeline_preserves_text_chunks_and_todos_between_segments(
    napcat_output: tuple[NapcatTentacle, ChannelAddress, list[JsonObject]],
) -> None:
    channel, address, posts = napcat_output
    events: ChannelScript = [
        checklist(TodoEntry(ref="1", content="plan the trip", status="pending")),
        ResultTextDeltaEvent(delta="before **"),
        ResultTextDeltaEvent(delta="Alice**"),
        ResultSegmentEvent(segment=AtSegment(data=AtData(user_id="3003"))),
        ResultTextDeltaEvent(delta="after **"),
        ResultTextDeltaEvent(delta="Alice**"),
    ]

    await drive(channel, address, play(events))

    assert posts == [
        {
            "group_id": "2002",
            "message": [
                {"type": "text", "data": {"text": "before Alice"}},
                {"type": "at", "data": {"qq": "3003"}},
                {
                    "type": "text",
                    "data": {"text": "after Alice\n\nTasks:\n- [ ] plan the trip"},
                },
            ],
        }
    ]


async def test_timeline_rotates_native_notice_before_final_answer(
    napcat_output: tuple[NapcatTentacle, ChannelAddress, list[JsonObject]],
) -> None:
    channel, address, posts = napcat_output
    events: ChannelScript = [
        MessageSentEvent(
            segments=[
                AtSegment(data=AtData(user_id="3003")),
                MarkdownSegment(data={"text": "**working**"}),
            ]
        ),
        *streamed_text("**done", "**"),
    ]

    await drive(channel, address, play(events))

    assert posts == [
        {
            "group_id": "2002",
            "message": [
                {"type": "at", "data": {"qq": "3003"}},
                {"type": "text", "data": {"text": "working"}},
            ],
        },
        {
            "group_id": "2002",
            "message": [{"type": "text", "data": {"text": "done"}}],
        },
    ]


@pytest.mark.parametrize("structured", [True, False])
async def test_inkling_output_reaches_napcat(
    napcat_output: tuple[NapcatTentacle, ChannelAddress, list[JsonObject]],
    structured: bool,
) -> None:
    channel, address, posts = napcat_output

    async def respond(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        if not structured:
            yield "hello **"
            yield "Alice**"
            return
        segments = [
            {"type": "reply", "data": {"id": "1001"}},
            {"type": "at", "data": {"user_id": "3003", "name": "Alice"}},
            {"type": "markdown", "data": {"text": "hello **Alice**"}},
        ]
        yield {
            0: DeltaToolCall(
                name=info.output_tools[0].name,
                json_args=json.dumps({"response": segments}),
            )
        }

    host = Octomate()
    inkling = InklingTentacle(
        "inkling",
        host,
        config=inkling_config("scripted"),
        models={
            "scripted": FunctionModel(stream_function=respond, model_name="scripted")
        },
        system_prompt=SYSTEM_PROMPT,
        deps=host.managers,
    )

    await drive(channel, address, inkling.agent.stream_events("Reply to Alice."))

    message: list[JsonObject] = [{"type": "text", "data": {"text": "hello Alice"}}]
    if structured:
        message = [
            {"type": "reply", "data": {"id": "1001"}},
            {"type": "at", "data": {"qq": "3003"}},
            *message,
        ]
    assert posts == [{"group_id": "2002", "message": message}]
