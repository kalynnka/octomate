"""SlackChromo: inbound event decoding and outbound markdown rendering."""

from __future__ import annotations

import pytest

from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.segments import AtSegment, FileSegment, TextSegment
from octomate.tentacles.slack import SlackChromo
from octomate.tentacles.slack.schema import SlackFileResource, SlackMessageEvent
from octomate.types.conversations import ChatType
from tests.channels.slack.fakes import FakeSlackInk, slack_channel


async def test_slack_chromo_decodes_mentions_and_images() -> None:
    chromo = SlackChromo()
    event = await chromo.sip(
        {
            "ts": "1710000000.000100",
            "user": "U1",
            "channel": "C1",
            "channel_type": "channel",
            "text": "hi <@U2>",
            "files": [
                {
                    "mimetype": "image/png",
                    "url_private": "https://files/image.png",
                    "name": "image.png",
                },
                {
                    "mimetype": "video/mp4",
                    "url_private": "https://files/clip",
                    "thumb_video": "https://files.slack.com/clip.jpg",
                    "name": "clip.mp4",
                    "size": 123456,
                },
                {
                    "mimetype": "application/pdf",
                    "url_private": "https://files/report",
                    "thumb_pdf": "https://files.slack.com/report.png",
                    "name": "report.pdf",
                },
            ],
        }
    )

    assert event is not None
    assert event.chat_type == "group"
    assert [type(seg) for seg in event.segments] == [
        TextSegment,
        AtSegment,
        FileSegment,
        FileSegment,
        FileSegment,
    ]
    video = event.segments[-2]
    assert isinstance(video, FileSegment)
    assert isinstance(video.data, SlackFileResource)
    assert video.data.thumbnail_url == "https://files.slack.com/clip.jpg"
    assert video.data.size == 123456
    document = event.segments[-1]
    assert isinstance(document, FileSegment)
    assert isinstance(document.data, SlackFileResource)
    assert document.data.thumbnail_url == "https://files.slack.com/report.png"
    assert document.data.name == "report.pdf"
    assert document.data.size == 0
    assert document.data.media_type == "application/pdf"


@pytest.mark.parametrize(
    ("channel_type", "channel_id", "thread_ts", "chat_type", "shared"),
    [
        ("im", "D1", "", "dm", False),
        # The assistant pane: a DM whose every message is a thread reply.
        ("im", "D1", "1710000000.000001", "thread", False),
        ("app_home", "D1", "", "dm", False),
        ("channel", "C1", "", "group", True),
        ("channel", "C1", "1710000000.000001", "thread", True),
        ("group", "G1", "", "group", True),
        ("mpim", "G2", "", "group", True),
    ],
)
async def test_slack_chromo_reads_the_surface_a_thread_sits_in(
    channel_type: str,
    channel_id: str,
    thread_ts: str,
    chat_type: ChatType,
    shared: bool,
) -> None:
    chromo = SlackChromo()
    event = await chromo.sip(
        {
            "ts": "1710000000.000100",
            "user": "U1",
            "channel": channel_id,
            "channel_type": channel_type,
            "thread_ts": thread_ts,
            "text": "hi",
        }
    )

    assert event is not None
    assert event.chat_type == chat_type
    assert event.shared is shared
    # A thread's row has only its address, and the channel must read the same
    # answer off it as the message gave.
    address = ChannelAddress(
        "slack", event.chat_type, event.chat_id, "U1", event.channel_thread_id
    )
    assert slack_channel(FakeSlackInk()).is_shared(address) is shared


async def test_a_top_level_dm_keeps_its_surface_until_task_routing() -> None:
    chromo = SlackChromo()
    dm: SlackMessageEvent = {
        "user": "U1",
        "channel": "D1",
        "channel_type": "im",
        "text": "hi",
    }
    root = await chromo.sip({**dm, "ts": "1710000000.000100"})
    reply = await chromo.sip(
        {**dm, "ts": "1710000000.000200", "thread_ts": "1710000000.000100"}
    )

    assert root is not None
    assert reply is not None
    assert root.chat_type == "dm"
    assert root.channel_thread_id is None
    assert reply.chat_type == "thread"
    assert reply.channel_thread_id == "1710000000.000100"
    assert root.reply_id == ""
    assert [type(seg) for seg in root.segments] == [TextSegment]
    address = ChannelAddress(
        "slack", reply.chat_type, "D1", "U1", reply.channel_thread_id
    )
    assert chromo.thread_context(address).thread_ts == "1710000000.000100"


def test_slack_chromo_renders_markdown_result() -> None:
    chromo = SlackChromo()
    markdown = (
        "# Hello Slack\n\n"
        "Keep **bold**, [links](https://example.com), and tables intact.\n\n"
        "| a | b |\n| - | - |\n| 1 | 2 |"
    )

    messages = chromo.outbound_markdown(markdown)

    assert len(messages) == 1
    assert messages[0].text == markdown
    assert messages[0].markdown_text == markdown
    assert messages[0].blocks is None


@pytest.mark.parametrize("text", ["<@B1> look at this", "just chatting"])
async def test_group_main_messages_keep_their_ledger_address(text: str) -> None:
    chromo = SlackChromo()
    event = await chromo.sip(
        {
            "ts": "1710000000.000100",
            "user": "U1",
            "channel": "C1",
            "channel_type": "channel",
            "text": text,
        }
    )

    assert event is not None
    assert event.shared is True
    assert (event.chat_type, event.channel_thread_id) == ("group", None)
