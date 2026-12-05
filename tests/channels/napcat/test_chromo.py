from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from octomate.schemas.segments import (
    AtSegment,
    CardData,
    CardSegment,
    FileData,
    FileSegment,
    MarkdownSegment,
    MessageSegment,
    ReplySegment,
    TextSegment,
)
from octomate.tentacles.napcat import NapcatChromo
from octomate.tentacles.napcat.schema import NapcatFileResource, NapcatOutboundMessage
from octomate.types.json import JsonObject


async def test_napcat_chromo_decodes_group_message_segments() -> None:
    chromo = NapcatChromo()
    event = await chromo.sip(
        json.dumps(
            {
                "post_type": "message",
                "message_type": "group",
                "time": 1710000000,
                "self_id": 42,
                "message_id": 1001,
                "group_id": 2002,
                "group_name": "Our group",
                "user_id": 3003,
                "sender": {"user_id": 3003, "nickname": "Alice"},
                "raw_message": "hello",
                "message": [
                    {"type": "reply", "data": {"id": "999"}},
                    {"type": "text", "data": {"text": "hello "}},
                    {"type": "at", "data": {"qq": "42", "name": "Octomate"}},
                    {
                        "type": "image",
                        "data": {"file": "image-address", "url": "https://image"},
                    },
                    {"type": "face", "data": {"id": "14"}},
                ],
            }
        )
    )

    assert event is not None
    assert event.chat_type == "group"
    assert event.chat_id == "2002"
    assert event.chat_name == "Our group"
    assert event.user_id == "3003"
    assert event.self_id == "42"
    assert event.message_id == "1001"
    assert event.reply_id == "999"
    assert event.channel_thread_id is None
    assert event.shared is True
    assert [type(seg) for seg in event.segments] == [
        ReplySegment,
        TextSegment,
        AtSegment,
        FileSegment,
    ]
    at_seg = event.segments[2]
    image_seg = event.segments[3]
    assert isinstance(at_seg, AtSegment)
    assert isinstance(image_seg, FileSegment)
    assert isinstance(image_seg.data, FileData)
    assert at_seg.data.user_id == "42"
    assert image_seg.data.file == "image-address"


async def test_napcat_chromo_decodes_private_message() -> None:
    chromo = NapcatChromo()
    event = await chromo.sip(
        json.dumps(
            {
                "post_type": "message",
                "message_type": "private",
                "time": 1710000000,
                "self_id": 42,
                "message_id": 1001,
                "user_id": 3003,
                "raw_message": "hello",
                "message": [{"type": "text", "data": {"text": "hello"}}],
            }
        )
    )

    assert event is not None
    # OneBot's wire `message_type` is "private"; the event it decodes into is a dm.
    assert event.chat_type == "dm"
    assert event.chat_id == "3003"
    assert event.chat_name is None
    assert event.user_id == "3003"
    assert event.channel_thread_id is None
    assert event.shared is False
    assert [type(seg) for seg in event.segments] == [TextSegment]


async def test_napcat_chromo_ignores_responses_and_non_message_events(
    caplog: pytest.LogCaptureFixture,
) -> None:
    chromo = NapcatChromo()

    response = await chromo.sip(json.dumps({"status": "ok", "retcode": 0}))
    notice = await chromo.sip(
        json.dumps(
            {
                "post_type": "notice",
                "notice_type": "group_recall",
                "message_id": 1,
            }
        )
    )

    assert response is None
    assert notice is None
    assert not caplog.records


@pytest.mark.parametrize(
    "payload",
    [
        {
            "meta_event_type": "heartbeat",
            "status": {"online": False, "good": True},
            "interval": 30000,
        },
        {
            "meta_event_type": "heartbeat",
            "status": {"online": True, "good": True},
            "interval": 30000,
        },
        {"meta_event_type": "lifecycle", "sub_type": "connect"},
    ],
    ids=["offline-heartbeat", "online-heartbeat", "lifecycle"],
)
async def test_napcat_chromo_ignores_meta_events_without_warnings(
    payload: JsonObject, caplog: pytest.LogCaptureFixture
) -> None:
    raw = json.dumps(
        {"post_type": "meta_event", "time": 1710000000, "self_id": 42, **payload}
    )

    assert await NapcatChromo().sip(raw) is None
    assert not caplog.records


@pytest.mark.parametrize(
    "raw",
    ["{", '{"post_type": "message"}', '{"status": {"online": false}}'],
    ids=["invalid-json", "invalid-message", "invalid-response"],
)
async def test_napcat_chromo_warns_on_invalid_frames(
    raw: str, caplog: pytest.LogCaptureFixture
) -> None:
    assert await NapcatChromo().sip(raw) is None
    assert "NapcatChromo: failed to parse frame" in caplog.text


def test_napcat_chromo_renders_markdown_as_plain_text() -> None:
    chromo = NapcatChromo()

    messages = chromo.outbound_markdown("hello **napcat**")

    assert messages == [
        NapcatOutboundMessage(
            segments=[{"type": "text", "data": {"text": "hello napcat"}}]
        )
    ]


async def test_napcat_chromo_outbound_segments_native_media(tmp_path: Path) -> None:
    chromo = NapcatChromo()
    image = tmp_path / "pic.png"
    image.write_bytes(b"image-bytes")
    doc = tmp_path / "report.pdf"
    doc.write_bytes(b"file-bytes")

    segments: list[MessageSegment] = [
        TextSegment(data={"text": "before"}),
        MarkdownSegment(data={"text": "and **after**"}),
        FileSegment(data=FileData(file=str(image))),
        FileSegment(data=FileData(file=str(doc), name="report.pdf")),
        CardSegment(data=CardData(payload={})),
    ]
    messages = await chromo.outbound_segments(segments)

    image_b64 = base64.b64encode(b"image-bytes").decode()
    file_b64 = base64.b64encode(b"file-bytes").decode()
    assert messages == [
        NapcatOutboundMessage(
            segments=[
                {"type": "text", "data": {"text": "before"}},
                {"type": "text", "data": {"text": "and after"}},
                {"type": "image", "data": {"file": f"base64://{image_b64}"}},
                {
                    "type": "file",
                    "data": {"file": f"base64://{file_b64}", "name": "report.pdf"},
                },
                {"type": "text", "data": {"text": "[card]"}},
            ]
        )
    ]


async def test_napcat_chromo_outbound_segments_skips_empty_and_returns_nothing() -> (
    None
):
    chromo = NapcatChromo()

    assert await chromo.outbound_segments([TextSegment(data={"text": ""})]) == []
    assert await chromo.outbound_segments([]) == []


async def test_napcat_chromo_outbound_segments_missing_file_raises(
    tmp_path: Path,
) -> None:
    chromo = NapcatChromo()
    missing = tmp_path / "gone.png"

    segments: list[MessageSegment] = [FileSegment(data=FileData(file=str(missing)))]
    with pytest.raises(FileNotFoundError):
        await chromo.outbound_segments(segments)


@pytest.mark.parametrize("message_type", ["private", "group"])
async def test_napcat_decodes_files_with_native_id_and_chat_context(
    message_type: str,
) -> None:
    event = await NapcatChromo().sip(
        json.dumps(
            {
                "post_type": "message",
                "message_type": message_type,
                "message_id": 1001,
                "user_id": 3003,
                "group_id": 2002,
                "message": [
                    {"type": "text", "data": {"text": "read this"}},
                    {
                        "type": "file",
                        "data": {
                            "file": "report.pdf",
                            "file_id": "file-key",
                            "file_size": 42,
                        },
                    },
                ],
            }
        )
    )
    assert event is not None
    assert isinstance(event.segments[0], TextSegment)
    assert event.segments[1] == FileSegment(
        data=NapcatFileResource(
            file="file-key",
            name="report.pdf",
            size=42,
            user_id="3003",
            group_id="2002" if message_type == "group" else None,
        )
    )
