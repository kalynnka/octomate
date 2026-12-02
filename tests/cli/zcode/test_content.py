"""Attachment boundaries preserve bytes and reject content the runtime would drop."""

import acp
import pytest
from acp import schema
from octomate_cli.tentacles.zcode.content import (
    ToolResult,
    prompt_content,
    tool_content,
)

from octomate.tentacles.acp.history import ContentBlock


@pytest.mark.parametrize(
    ("mime", "data", "kind"),
    [
        ("image/png", "aW1hZ2U=", "image"),
        ("application/pdf", "cGRm", "pdf"),
        ("video/mp4", "dmlkZW8=", "video"),
        ("text/plain", "aGVsbG8=", "file"),
    ],
)
def test_inline_attachments(mime: str, data: str, kind: str) -> None:
    result = prompt_content(
        schema.PromptRequest(
            session_id="test",
            prompt=[
                schema.EmbeddedResourceContentBlock(
                    type="resource",
                    resource=schema.BlobResourceContents(
                        uri="file:///workspace/input", mime_type=mime, blob=data
                    ),
                ),
            ],
        )
    )
    attachments = result["attachments"]
    assert isinstance(attachments, list)
    attachment = attachments[0]
    assert isinstance(attachment, dict)
    assert attachment["kind"] == kind
    assert attachment["filename"] == "input"
    assert attachment.get("textContent", attachment.get("dataBase64")) == (
        "hello" if kind == "file" else data
    )


@pytest.mark.parametrize(
    "block",
    [
        acp.image_block("!invalid!", "image/png"),
        schema.AudioContentBlock(type="audio", mime_type="audio/wav", data="aGVsbG8="),
        schema.ResourceContentBlock(
            type="resource_link", uri="file:///private/credential", name="secret"
        ),
        schema.EmbeddedResourceContentBlock(
            type="resource",
            resource=schema.BlobResourceContents(
                uri="file:///x", blob="aGVsbG8=", mime_type="application/octet-stream"
            ),
        ),
        schema.EmbeddedResourceContentBlock(
            type="resource",
            resource=schema.BlobResourceContents(
                uri="file:///x", blob="/w==", mime_type="text/plain"
            ),
        ),
    ],
)
def test_unsupported_content_fails_explicitly(block: ContentBlock) -> None:
    with pytest.raises(acp.RequestError):
        prompt_content(schema.PromptRequest(session_id="test", prompt=[block]))


def test_text_resource_preserves_name_and_whitespace() -> None:
    result = prompt_content(
        schema.PromptRequest(
            session_id="test",
            prompt=[
                acp.text_block(" explain "),
                schema.EmbeddedResourceContentBlock(
                    type="resource",
                    resource=schema.TextResourceContents(
                        uri="file:///work/code.py",
                        text="  code\n",
                        mime_type="text/x-python",
                    ),
                ),
            ],
        )
    )
    assert result["content"] == " explain "
    assert result["attachments"] == [
        {
            "kind": "file",
            "filename": "code.py",
            "textContent": "  code\n",
            "mimeType": "text/x-python",
        }
    ]


def test_tool_display_and_artifact_are_typed_without_opening_paths() -> None:
    blocks = tool_content(
        ToolResult(
            content="result",
            artifact_path="/does/not/exist/report.txt",
            display={
                "kind": "node_repl_images",
                "images": [{"base64": "aW1hZ2U=", "mimeType": "image/png"}],
            },
        )
    )
    assert isinstance(blocks[0].content, schema.TextContentBlock)
    assert isinstance(blocks[1].content, schema.ImageContentBlock)
    assert blocks[1].content.data == "aW1hZ2U="
    assert isinstance(blocks[2].content, schema.ResourceContentBlock)
    assert blocks[2].content.uri == "file:///does/not/exist/report.txt"


def test_relative_artifact_is_rejected() -> None:
    with pytest.raises(ValueError, match="absolute workspace paths"):
        tool_content(ToolResult(artifact_path="../private"))
