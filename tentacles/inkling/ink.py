"""Provider-native file uploads for Inkling's multimodal prompts."""

from collections.abc import Sequence
from dataclasses import replace
from io import BytesIO
from mimetypes import guess_extension

from anthropic import AsyncAnthropic
from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import (
    BinaryContent,
    ModelMessage,
    ModelRequest,
    UploadedFile,
    UserContent,
    UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestContext
from pydantic_ai.models._unwrap import unwrap_model
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.google import GoogleModel
from pydantic_ai.models.openai import OpenAIResponsesModel

from octomate.tentacles.agent import AgentInk


class InklingInk(AgentInk):
    """Upload through the selected model's client when it accepts file references."""

    @staticmethod
    async def prepare_prompt(
        prompt: str | Sequence[UserContent], model: Model
    ) -> str | Sequence[UserContent]:
        if isinstance(prompt, str):
            return prompt
        parts: list[UserContent] = []
        for part in prompt:
            if not isinstance(part, BinaryContent):
                parts.append(part)
                continue
            parts.append(await InklingInk.upload(part, model))
        return parts

    @staticmethod
    async def upload(
        content: BinaryContent, model: Model
    ) -> BinaryContent | UploadedFile:
        model = unwrap_model(model)
        filename = f"{content.identifier}{guess_extension(content.media_type) or ''}"
        if isinstance(model, GoogleModel) and not model.client.vertexai:
            uploaded = await model.client.aio.files.upload(
                file=BytesIO(content.data), config={"mime_type": content.media_type}
            )
            if uploaded.uri is None:
                raise ValueError("Google file upload returned no URI")
            return UploadedFile(
                file_id=uploaded.uri,
                provider_name="google",
                media_type=content.media_type,
            )
        if isinstance(model, AnthropicModel) and isinstance(
            model.client, AsyncAnthropic
        ):
            uploaded = await model.client.beta.files.upload(
                file=(filename, content.data, content.media_type)
            )
            return UploadedFile(
                file_id=uploaded.id,
                provider_name="anthropic",
                media_type=content.media_type,
            )
        if isinstance(model, OpenAIResponsesModel) and model.system == "openai":
            uploaded = await model.client.files.create(
                file=(filename, content.data, content.media_type),
                purpose="user_data",
            )
            return UploadedFile(
                file_id=uploaded.id,
                provider_name="openai",
                media_type=content.media_type,
            )
        return content


class InklingUploads[DepsT](AbstractCapability[DepsT]):
    """Keep durable content in history and prepare uploads only for the outgoing request."""

    async def before_model_request(
        self, ctx: RunContext[DepsT], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        messages: list[ModelMessage] = []
        for message in request_context.messages:
            if not isinstance(message, ModelRequest):
                messages.append(message)
                continue
            parts = [
                replace(
                    part,
                    content=await InklingInk.prepare_prompt(
                        part.content, request_context.model
                    ),
                )
                if isinstance(part, UserPromptPart)
                else part
                for part in message.parts
            ]
            messages.append(replace(message, parts=parts))
        return replace(request_context, messages=messages)
