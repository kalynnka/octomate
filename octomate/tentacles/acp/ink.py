"""ACP runtime session capabilities and prompt conversion."""

from collections.abc import Sequence
from typing import ClassVar

import acp
from acp import schema
from acp.helpers import ContentBlock
from pydantic_ai.messages import BinaryContent, TextContent, UserContent

from octomate.tentacles.agent import AgentInk


class AcpInk(AgentInk):
    """Adapt content to the connected agent's advertised ACP capabilities."""

    supports_session_fork: ClassVar[bool] = False

    @staticmethod
    def prepare_prompt(
        prompt: str | Sequence[UserContent] | None,
        capabilities: schema.AgentCapabilities | None,
        *,
        context: str | None = None,
    ) -> list[ContentBlock]:
        blocks: list[ContentBlock] = []
        if context:
            blocks.append(acp.text_block(context))
        supported = (
            capabilities.prompt_capabilities if capabilities is not None else None
        )
        for part in [prompt] if isinstance(prompt, str) else prompt or []:
            if isinstance(part, str | TextContent):
                blocks.append(
                    acp.text_block(
                        part.content if isinstance(part, TextContent) else part
                    )
                )
            elif isinstance(part, BinaryContent) and part.is_image:
                if supported is None or not supported.image:
                    raise ValueError("This ACP agent does not support image prompts")
                blocks.append(
                    schema.ImageContentBlock(
                        type="image", data=part.base64, mime_type=part.media_type
                    )
                )
            else:
                raise ValueError("ACP accepts text and supported inline images")
        if not blocks:
            raise ValueError("ACP requires a non-empty prompt")
        return blocks
