"""Translate inline prompt attachments and tool output without opening host files."""

import base64
import binascii
from pathlib import PurePosixPath
from urllib.parse import urlparse

import acp
from acp import schema
from pydantic import BaseModel, Field, JsonValue

from octomate_cli.tentacles.zcode.wire import WireModel


class DisplayImage(WireModel):
    base64: str = Field(min_length=1, max_length=200 * 1024)
    mime_type: str = Field(pattern=r"^image/[a-zA-Z0-9.+-]+$")


class ImageDisplay(BaseModel):
    images: list[DisplayImage] = Field(min_length=1, max_length=2)


class ToolResult(WireModel):
    success: bool | None = None
    content: str | None = None
    display: dict[str, JsonValue] | None = None
    artifact_path: str | None = None


def prompt_content(request: schema.PromptRequest) -> dict[str, JsonValue]:
    """Transfer images, PDF/video bytes and UTF-8 files through the upstream inline contract."""
    text: list[str] = []
    attachments: list[JsonValue] = []
    for block in request.prompt:
        if isinstance(block, schema.TextContentBlock):
            text.append(block.text)
            continue
        attachment = prompt_attachment(block)
        attachments.append(attachment)
    if not any(item.strip() for item in text) and not attachments:
        raise acp.RequestError.invalid_params({"reason": "Prompt carried no content"})
    return {
        "sessionId": request.session_id,
        "content": "\n".join(text),
        "attachments": attachments,
    }


def prompt_attachment(
    block: schema.ImageContentBlock
    | schema.AudioContentBlock
    | schema.ResourceContentBlock
    | schema.EmbeddedResourceContentBlock,
) -> dict[str, JsonValue]:
    """Reject unsupported media rather than let the upstream silently drop it."""
    if isinstance(block, schema.EmbeddedResourceContentBlock):
        resource = block.resource
        name = PurePosixPath(urlparse(resource.uri).path).name or "attachment"
        if isinstance(resource, schema.TextResourceContents):
            return {
                "kind": "file",
                "filename": name,
                "textContent": resource.text,
                "mimeType": resource.mime_type or "text/plain",
            }
        data, mime = resource.blob, resource.mime_type or "application/octet-stream"
    elif isinstance(block, schema.ImageContentBlock):
        data, mime, name = block.data, block.mime_type, "image"
    else:
        raise acp.RequestError.invalid_params(
            {"reason": f"Unsupported ZCode prompt content: {block.type}"}
        )
    try:
        decoded = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise acp.RequestError.invalid_params(
            {"reason": "Invalid attachment base64"}
        ) from None
    kind = (
        "image"
        if mime.startswith("image/")
        else "pdf"
        if mime == "application/pdf"
        else "video"
        if mime.startswith("video/")
        else "file"
    )
    if kind != "file":
        return {
            "kind": kind,
            "filename": name,
            "mimeType": mime,
            "dataBase64": data,
            "sizeBytes": len(decoded),
        }
    if not (
        mime.startswith("text/") or mime in {"application/json", "application/xml"}
    ):
        raise acp.RequestError.invalid_params(
            {"reason": f"Unsupported ZCode attachment MIME type: {mime}"}
        )
    try:
        content = decoded.decode("utf-8")
    except UnicodeDecodeError:
        raise acp.RequestError.invalid_params(
            {"reason": "Text attachments must be UTF-8"}
        ) from None
    return {"kind": "file", "filename": name, "mimeType": mime, "textContent": content}


def tool_content(result: ToolResult) -> list[schema.ContentToolCallContent]:
    """Keep display images and inert artifact references alongside text results."""
    blocks: list[
        schema.TextContentBlock | schema.ImageContentBlock | schema.ResourceContentBlock
    ] = []
    if result.content:
        blocks.append(acp.text_block(result.content))
    if result.display is not None and result.display.get("kind") == "node_repl_images":
        display = ImageDisplay.model_validate(result.display)
        for item in display.images:
            base64.b64decode(item.base64, validate=True)
            blocks.append(acp.image_block(item.base64, item.mime_type))
    if result.artifact_path:
        path = PurePosixPath(result.artifact_path)
        if not path.is_absolute():
            raise ValueError(
                "ZCode artifact references must be absolute workspace paths"
            )
        blocks.append(
            schema.ResourceContentBlock(
                type="resource_link", uri=path.as_uri(), name=path.name
            )
        )
    return [
        schema.ContentToolCallContent(type="content", content=block) for block in blocks
    ]
