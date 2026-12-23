"""How a segment reads when something renders it as text — a prompt's transcript,
or a channel with no native form for it."""

from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path, PurePosixPath

import pytest
from PIL import Image
from pydantic import TypeAdapter, ValidationError
from pydantic.json_schema import JsonSchemaMode
from pydantic_ai import BinaryContent
from uuid_utils.compat import uuid7

from octomate.schemas.annotations import FileReference, MessageAnnotations
from octomate.schemas.segments import (
    AtData,
    AtSegment,
    CardData,
    CardSegment,
    FileData,
    FileSegment,
    HabitatFileData,
    MarkdownSegment,
    MessageSegment,
    ReplyData,
    ReplySegment,
    StoredFileData,
    TextSegment,
    replace_attachments_with_limit_notice,
)
from octomate.types.json import JsonObject

# Slack hangs a card's words off `text`, under blocks; Lark hangs them off
# `content`, under a header and elements. Both are here because the rendering has to
# find them without knowing which platform wrote the payload.
SLACK_CARD: JsonObject = {
    "blocks": [
        {"type": "header", "text": {"type": "plain_text", "text": "Deploy?"}},
        {"type": "section", "text": {"type": "mrkdwn", "text": "v2.1 to production"}},
        {
            "type": "actions",
            "elements": [{"type": "button", "text": {"text": "Approve"}}],
        },
    ]
}

LARK_CARD: JsonObject = {
    "header": {"title": {"tag": "plain_text", "content": "Deploy?"}},
    "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": "v2.1"}}],
}


@pytest.mark.parametrize("segment_type", [TextSegment, MarkdownSegment])
def test_harness_annotations_persist_without_becoming_tool_arguments(
    segment_type: type[TextSegment] | type[MarkdownSegment],
) -> None:
    annotations = MessageAnnotations(
        raw="IDE context followed by hello",
        source="codex",
        references=[FileReference(path="src/main.py", roles=["Active file"])],
    )
    segment = segment_type(data={"text": "hello", "annotations": annotations})

    restored = segment_type.model_validate_json(segment.model_dump_json())

    assert "annotations" in restored.data
    assert restored.data["annotations"] == annotations
    assert str(restored) == "hello"
    assert '"annotations"' not in json.dumps(segment_type.model_json_schema())


def test_attachment_limit_notice_preserves_reply_and_existing_references() -> None:
    annotations = MessageAnnotations(source="codex", raw="original prompt")
    annotations.reference("main.py", "Active file")
    body = MarkdownSegment(data={"text": "**review**", "annotations": annotations})
    reply = ReplySegment(data={"id": "m1"})
    segments: list[MessageSegment] = [
        reply,
        FileSegment(data=FileData(file="report.pdf")),
        body,
        FileSegment(data=StoredFileData(file_id=uuid7())),
    ]

    replace_attachments_with_limit_notice(segments)

    target, text = segments
    assert target == reply
    assert isinstance(text, MarkdownSegment)
    assert text.data["text"] == "**review**"
    assert "annotations" in text.data
    original, notice = text.data["annotations"].references
    assert annotations.references == [original]
    assert notice.path == "2 attachments"
    assert notice.note == "Attachment count limit exceeded."


def test_every_segment_type_says_more_than_its_name() -> None:
    """The base `__str__` prints `[type]` and nothing else. A segment that falls
    back to it is a hole in the transcript, so each one carries its own."""
    segments: list[MessageSegment] = [
        TextSegment(data={"text": "hello"}),
        MarkdownSegment(data={"text": "## hello"}),
        AtSegment(data=AtData(user_id="U1", name="alice")),
        FileSegment(data=FileData(file="/tmp/shot.png", name="shot.png")),
        FileSegment(data=FileData(file="/tmp/report.pdf", name="report.pdf")),
        ReplySegment(data=ReplyData(id="m1", content="earlier")),
        CardSegment(data=CardData(payload=SLACK_CARD)),
    ]

    for segment in segments:
        assert str(segment) != f"[{segment.type}]"


def test_a_file_shows_its_name_and_where_it_is() -> None:
    """As an image does. A named file used to hide the path, which is the half a
    reader needs to open it."""
    segment = FileSegment(data=FileData(file="/tmp/x9.pdf", name="report.pdf"))

    assert str(segment) == "[file: report.pdf | /tmp/x9.pdf]"


def test_an_unnamed_file_still_says_where_it_is() -> None:
    segment = FileSegment(data=FileData(file="/tmp/x9.pdf"))

    assert str(segment) == "[file: file | /tmp/x9.pdf]"


def test_a_slack_card_reads_as_the_words_it_shows() -> None:
    segment = CardSegment(data=CardData(payload=SLACK_CARD))

    assert str(segment) == "[card]\nDeploy?\nv2.1 to production\nApprove"


def test_a_lark_card_reads_the_same_way() -> None:
    segment = CardSegment(data=CardData(payload=LARK_CARD))

    assert str(segment) == "[card]\nDeploy?\nv2.1"


def test_a_buttons_callback_is_not_what_the_button_says() -> None:
    """Slack puts the label under `text` and the payload it sends back under
    `value`. The second is an internal id, and a transcript that printed it would be
    quoting the wiring rather than the card."""
    segment = CardSegment(
        data=CardData(
            payload={
                "elements": [
                    {
                        "type": "button",
                        "text": {"text": "Approve"},
                        "value": "approve_deploy_7f3a",
                    }
                ]
            }
        )
    )

    assert str(segment) == "[card]\nApprove"


def test_a_cards_layout_is_not_its_content() -> None:
    """`tag`, `type` and `template` are how a card is drawn, not what it says."""
    segment = CardSegment(
        data=CardData(payload={"tag": "div", "template": "blue", "type": "section"})
    )

    assert str(segment) == "[card]"


def test_a_card_with_nothing_on_it_is_still_marked() -> None:
    segment = CardSegment(data=CardData(payload={}))

    assert str(segment) == "[card]"


SEGMENT_ADAPTER = TypeAdapter(MessageSegment)


@pytest.mark.parametrize("name", [None, "opaque-image-key"])
def test_file_segments_preserve_image_content(name: str | None, tmp_path: Path) -> None:
    path = tmp_path / "picture.png"
    source = BytesIO()
    Image.new("RGB", (20, 10)).save(source, "JPEG")
    path.write_bytes(source.getvalue())
    segment = SEGMENT_ADAPTER.validate_python(
        {"type": "file", "data": {"file": str(path), "name": name, "url": None}}
    )
    assert isinstance(segment, FileSegment)
    assert isinstance(segment.data, FileData)
    assert segment.data.path == path
    assert segment.content == BinaryContent(
        data=source.getvalue(), media_type="image/jpeg"
    )
    path.write_bytes(b"not an image")
    assert segment.content == str(segment)
    assert json.loads(SEGMENT_ADAPTER.dump_json(segment))["type"] == "file"


def test_stored_file_reference_round_trips_without_becoming_a_path() -> None:
    file_id = uuid7()
    segment = SEGMENT_ADAPTER.validate_json(
        json.dumps({"type": "file", "data": {"file_id": str(file_id)}})
    )
    assert isinstance(segment, FileSegment)
    assert segment.data == StoredFileData(file_id=file_id)
    assert segment.content == f"[file: {file_id}]"
    assert SEGMENT_ADAPTER.validate_json(SEGMENT_ADAPTER.dump_json(segment)) == segment


def test_habitat_file_reference_round_trips_and_renders_only_the_filename() -> None:
    reference = HabitatFileData(
        thread_id=uuid7(),
        volume_id=uuid7(),
        relative_path=PurePosixPath("private/plot.png"),
    )
    segment = FileSegment(data=reference)
    restored = SEGMENT_ADAPTER.validate_json(SEGMENT_ADAPTER.dump_json(segment))
    assert isinstance(restored, FileSegment)
    assert restored.data == reference
    assert str(restored) == restored.content == "[file: plot.png]"


@pytest.mark.parametrize(
    "path", ["", ".", "/absolute", "../file", "dir/../file", "a\x00b"]
)
def test_habitat_file_requires_a_path_within_the_volume(path: str) -> None:
    data = {"thread_id": uuid7(), "volume_id": uuid7(), "relative_path": path}
    with pytest.raises(ValidationError, match="within their volume"):
        FileSegment.model_validate({"data": data})


@pytest.mark.parametrize("extra", [{"file": "plot.png"}, {"file_id": str(uuid7())}])
def test_habitat_file_cannot_also_name_another_source(extra: dict[str, str]) -> None:
    data = {"thread_id": uuid7(), "volume_id": uuid7(), "relative_path": "plot.png"}
    with pytest.raises(ValidationError):
        FileSegment.model_validate({"data": {**data, **extra}})


def test_file_location_and_stored_id_are_mutually_exclusive() -> None:
    with pytest.raises(ValidationError):
        FileSegment.model_validate(
            {"data": {"file": "/tmp/picture.png", "file_id": str(uuid7())}}
        )


def test_segment_schema_exposes_only_one_file_kind() -> None:
    schema = SEGMENT_ADAPTER.json_schema()
    assert "HabitatFileData" not in schema["$defs"]
    mapping = schema["discriminator"]["mapping"]
    assert "file" in mapping
    assert "image" not in mapping
    assert "attachment" not in mapping


@pytest.mark.parametrize("mode", ["validation", "serialization"])
def test_segment_schema_includes_reviews(mode: JsonSchemaMode) -> None:
    mapping = SEGMENT_ADAPTER.json_schema(mode=mode)["discriminator"]["mapping"]
    assert "review" in mapping
    assert "reply" in mapping


def test_diff_reviews_reject_file_ranges() -> None:
    volume = str(uuid7())
    for target in [
        {"source": "agent", "time": "12:00"},
        {
            "source": "git",
            "context": 3,
            "git": {
                "volume": volume,
                "repository": ".",
                "path": "a.py",
                "scope": "staged",
                "original": None,
            },
        },
    ]:
        with pytest.raises(ValidationError, match="side"):
            SEGMENT_ADAPTER.validate_python(
                {
                    "type": "review",
                    "data": {
                        **target,
                        "path": f"/{volume}/a.py",
                        "revision": "1",
                        "comment": "",
                        "range": {
                            "side": "file",
                            "start": 1,
                            "end": 1,
                            "excerpt": "one",
                        },
                    },
                }
            )


@pytest.mark.parametrize(
    ("side", "start", "end"),
    [("old", 1, 1), ("file", 0, 0), ("file", 2, 1), ("file", 1, 2)],
)
def test_file_review_requires_a_matching_range(side: str, start: int, end: int) -> None:
    with pytest.raises(ValidationError):
        SEGMENT_ADAPTER.validate_python(
            {
                "type": "review",
                "data": {
                    "source": "file",
                    "path": "a.py",
                    "revision": "1",
                    "comment": "",
                    "range": {
                        "side": side,
                        "start": start,
                        "end": end,
                        "excerpt": "one",
                    },
                },
            }
        )


def test_mime_type_controls_image_delivery_before_filename() -> None:
    assert FileData(file="opaque", media_type="image/jpeg").is_image
    assert not FileData(
        file="picture.png", media_type="application/octet-stream"
    ).is_image


def test_image_segment_requires_migration() -> None:
    with pytest.raises(ValidationError, match="union_tag_invalid"):
        SEGMENT_ADAPTER.validate_python(
            {"type": "image", "data": {"file": "image.png"}}
        )
