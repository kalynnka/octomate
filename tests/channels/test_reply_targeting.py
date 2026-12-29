"""Outbound reply-to, thread-destination, and mention segments.

`ReplySegment` and `AtSegment` are part of the `MessageSegment` output vocabulary.
The first reply anywhere in the list becomes the platform `reply_to` without
discarding the conversation's thread destination (and every reply is stripped
from the body, never rendered as `[reply: …]` text); a mention encodes to each
platform's native ping token.
"""

from __future__ import annotations

from typing import Any, cast

import pytest
from fastmcp import Client

from octomate.events import MessageSentEvent
from octomate.managers.gateway import OctomateSession
from octomate.nerve import ChannelTopic, Nerves
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.segments import (
    AtData,
    AtSegment,
    MarkdownSegment,
    ReplySegment,
    TextSegment,
)
from octomate.tentacles.feelers.output import (
    DefaultSegmentsFeeler,
    split_reply,
)
from tentacles.lark.chromo import LarkChromo
from tentacles.napcat.chromo import NapcatChromo
from tentacles.slack.chromo import SlackChromo
from tests.support.channels import FakeChannelTentacle, FakeChromo, RecordingInk
from tests.support.managers import FakeThreadManager, a_workspace_manager
from tests.support.mcp import core_tool_server
from tests.support.nerve import held
from tests.support.users import an_owned_profile


def _key() -> ChannelAddress:
    return ChannelAddress(
        channel_tentacle_id="im",
        chat_type="thread",
        chat_id="alice",
        user_id="alice",
        channel_thread_id="thread-1",
    )


def test_resolving_a_reply_preserves_the_original_handle() -> None:
    reply = ReplySegment(data={"id": "#msg:700", "content": "quoted"})
    assert split_reply([reply]) == ("700", [])
    assert reply.data == {"id": "#msg:700", "content": "quoted"}
    assert ReplySegment.model_validate_json(reply.model_dump_json()) == reply


def test_split_reply_takes_first_reply_anywhere_and_strips_all() -> None:
    body = [TextSegment(data={"text": "hi"}), MarkdownSegment(data={"text": "bye"})]
    # A reply mid-list still wins, and every reply is stripped from the body.
    segments = [
        body[0],
        ReplySegment(data={"id": "msg-7"}),
        body[1],
        ReplySegment(data={"id": "msg-9"}),
    ]
    assert split_reply(segments) == ("msg-7", body)
    # No reply: id is None, body unchanged.
    assert split_reply(body) == (None, body)


@pytest.mark.usefixtures("in_memory_engine")
async def test_send_tool_accepts_reply_and_mention() -> None:
    threads = FakeThreadManager()
    session = OctomateSession(
        user_profile=an_owned_profile(),
        channel_routes={},
        current_agent_id="inkling",
        channels={"im": FakeChannelTentacle()},
        conversation_address=_key(),
        nerves=Nerves(),
        files=threads.files,
        projects=a_workspace_manager().projects,
        threads=threads,
        users=threads.users,
    )
    segments = [
        ReplySegment(data={"id": "msg-3"}),
        AtSegment(data=AtData(user_id="U42")),
        MarkdownSegment(data={"text": "over to you"}),
    ]

    async with (
        session.nerves.events.subscribe(ChannelTopic("im")) as events,
        Client(core_tool_server(session)) as client,
    ):
        await client.call_tool(
            "gateway_send",
            {"segments": [segment.model_dump(mode="json") for segment in segments]},
        )
        [sent] = [impulse.event for impulse in held(events)]
    assert isinstance(sent, MessageSentEvent)
    assert sent.segments == segments
    assert sent.destination == _key()


@pytest.mark.parametrize(
    ("reply_id", "platform_id"),
    [("msg-42", "msg-42"), ("#msg:11.123", "11.123"), ("#msg:om_42", "om_42")],
)
async def test_default_segments_feeler_keeps_thread_destination_with_reply(
    reply_id: str, platform_id: str
) -> None:
    ink = RecordingInk()
    feeler = DefaultSegmentsFeeler(ink=ink, chromo=FakeChromo())

    await feeler.present(
        _key(),
        [
            ReplySegment(data={"id": reply_id}),
            MarkdownSegment(data={"text": "answer"}),
        ],
    )

    chat_id, _chat_type, messages, reply_to, _in_thread, channel_thread_id = ink.sent[0]
    assert chat_id == "alice"
    assert reply_to == platform_id
    assert channel_thread_id == "thread-1"
    assert messages == [{"text": "answer"}]  # body excludes the reply token


async def test_default_segments_feeler_falls_back_to_thread() -> None:
    ink = RecordingInk()
    feeler = DefaultSegmentsFeeler(ink=ink, chromo=FakeChromo())

    await feeler.present(_key(), [MarkdownSegment(data={"text": "answer"})])

    assert ink.sent[0][3] is None
    assert ink.sent[0][5] == "thread-1"


async def test_napcat_segments_feeler_threads_leading_reply() -> None:
    ink = RecordingInk()
    feeler = DefaultSegmentsFeeler(ink=cast(Any, ink), chromo=NapcatChromo())

    await feeler.present(
        _key(),
        [
            ReplySegment(data={"id": "999"}),
            TextSegment(data={"text": "hi"}),
        ],
    )

    _chat_id, _chat_type, messages, reply_to, _in_thread, channel_thread_id = ink.sent[
        0
    ]
    assert reply_to == "999"
    assert channel_thread_id == "thread-1"
    assert cast(Any, messages[0]).segments == [{"type": "text", "data": {"text": "hi"}}]


async def test_napcat_chromo_renders_native_mention() -> None:
    messages = await NapcatChromo().outbound_segments(
        [AtSegment(data=AtData(user_id="123"))]
    )
    assert messages[0].segments == [{"type": "at", "data": {"qq": "123"}}]


async def test_slack_chromo_renders_native_mention() -> None:
    messages = await SlackChromo().outbound_segments(
        [AtSegment(data=AtData(user_id="U42"))]
    )
    assert messages[0].text == "<@U42>"


async def test_lark_chromo_renders_native_mention() -> None:
    messages = await LarkChromo().outbound_segments(
        [AtSegment(data=AtData(user_id="ou_7"))]
    )
    assert "<at id=ou_7></at>" in messages[0].content
