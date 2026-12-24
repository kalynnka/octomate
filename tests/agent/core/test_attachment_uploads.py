"""SDK boundaries upload when supported and preserve inline image input otherwise."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx2
import pytest
from acp import schema
from anthropic import AsyncAnthropic
from anthropic.types.beta import BetaFileMetadata
from google.genai.types import File
from openai.types import FileObject
from pydantic import HttpUrl
from pydantic_ai import BinaryContent, UploadedFile
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.google import GoogleModel
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIResponsesModel
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.providers.google import GoogleProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider

from octomate.tentacles.acp.ink import AcpInk
from tentacles.deepseek.client import DeepseekApiClient
from tentacles.deepseek.ink import DeepseekInk
from tentacles.inkling.ink import InklingInk

IMAGE = BinaryContent(data=b"image", media_type="image/png")


@pytest.mark.parametrize("supported", [True, False, None])
def test_acp_uses_negotiated_image_capability(supported: bool | None) -> None:
    capabilities = schema.AgentCapabilities(
        prompt_capabilities=schema.PromptCapabilities(image=supported)
    )
    if not supported:
        with pytest.raises(ValueError, match="does not support image"):
            AcpInk.prepare_prompt(["describe", IMAGE], capabilities)
        return
    blocks = AcpInk.prepare_prompt(["describe", IMAGE], capabilities)
    assert blocks == [
        schema.TextContentBlock(type="text", text="describe"),
        schema.ImageContentBlock(
            type="image", data=IMAGE.base64, mime_type="image/png"
        ),
    ]


@pytest.mark.parametrize("status", [200, 404, 401, 500])
async def test_dsh_uploads_bytes_and_only_falls_back_for_missing_endpoint(
    status: int,
) -> None:
    requests: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(
            status, json={"ok": True, "value": {"receiptId": "receipt"}}
        )

    async with httpx2.AsyncClient(
        base_url="http://dsh.test", transport=httpx2.MockTransport(respond)
    ) as http:
        client = DeepseekApiClient(
            base_url=HttpUrl("http://dsh.test"), http_client=http
        )
        if status in {401, 500}:
            with pytest.raises(httpx2.HTTPStatusError):
                await DeepseekInk.prepare_prompt(client, "session", "describe", [IMAGE])
        else:
            content = await DeepseekInk.prepare_prompt(
                client, "session", "describe", [IMAGE]
            )
            assert content == [
                {"type": "text", "text": "describe"},
                {"type": "file", "receiptId": "receipt"}
                if status == 200
                else {"type": "image", "data": IMAGE.base64, "mediaType": "image/png"},
            ]
    [request] = requests
    assert request.url.path == "/api/session/uploadFileBinary"
    assert request.url.params["sessionId"] == "session"
    assert request.url.params["mediaType"] == "image/png"
    assert request.content == b"image"


async def test_google_upload_uses_the_selected_models_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = GoogleModel(
        "gemini-2.5-flash", provider=GoogleProvider(api_key="synthetic")
    )
    upload = AsyncMock(
        return_value=File(
            uri="https://generativelanguage.googleapis.com/v1beta/files/image"
        )
    )
    monkeypatch.setattr(model.client.aio.files, "upload", upload)
    try:
        prompt = await InklingInk.prepare_prompt(["describe", IMAGE], model)
        assert prompt == [
            "describe",
            UploadedFile(
                file_id="https://generativelanguage.googleapis.com/v1beta/files/image",
                provider_name="google",
                media_type="image/png",
            ),
        ]
        upload.assert_awaited_once()
        assert upload.call_args.kwargs["file"].getvalue() == IMAGE.data
        assert upload.call_args.kwargs["config"] == {"mime_type": "image/png"}
    finally:
        await model.client.aio.aclose()
        model.client.close()


@pytest.mark.parametrize("responses", [True, False])
@pytest.mark.parametrize("wrapped", [False, True])
async def test_openai_only_uploads_images_for_responses(
    monkeypatch: pytest.MonkeyPatch, responses: bool, wrapped: bool
) -> None:
    provider = OpenAIProvider(api_key="synthetic")
    model = (
        OpenAIResponsesModel("gpt-5", provider=provider)
        if responses
        else OpenAIChatModel("gpt-5", provider=provider)
    )
    upload = AsyncMock(
        return_value=FileObject(
            id="file-image",
            bytes=5,
            created_at=1,
            filename="image.png",
            object="file",
            purpose="user_data",
            status="processed",
        )
    )
    monkeypatch.setattr(provider.client.files, "create", upload)
    try:
        prompt = await InklingInk.prepare_prompt(
            ["describe", IMAGE], WrapperModel(model) if wrapped else model
        )
        assert prompt == [
            "describe",
            UploadedFile(
                file_id="file-image", provider_name="openai", media_type="image/png"
            )
            if responses
            else IMAGE,
        ]
        if responses:
            upload.assert_awaited_once_with(
                file=(f"{IMAGE.identifier}.png", IMAGE.data, IMAGE.media_type),
                purpose="user_data",
            )
        else:
            upload.assert_not_called()
    finally:
        await provider.client.close()


async def test_named_responses_provider_keeps_images_inline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = OpenAICompatibleProvider(
        "work", base_url="https://gateway.example/v1", api_key="synthetic"
    )
    model = OpenAIResponsesModel("gpt-5", provider=provider)
    upload = AsyncMock()
    monkeypatch.setattr(provider.client.files, "create", upload)
    try:
        assert await InklingInk.upload(IMAGE, model) is IMAGE
        upload.assert_not_called()
    finally:
        await provider.client.close()


async def test_provider_upload_failure_is_not_silently_retried_inline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = OpenAIProvider(api_key="synthetic")
    model = OpenAIResponsesModel("gpt-5", provider=provider)
    upload = AsyncMock(side_effect=RuntimeError("upload failed"))
    monkeypatch.setattr(provider.client.files, "create", upload)
    try:
        with pytest.raises(RuntimeError, match="upload failed"):
            await InklingInk.prepare_prompt(["describe", IMAGE], model)
        upload.assert_awaited_once()
    finally:
        await provider.client.close()


async def test_anthropic_upload_references_the_returned_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = AnthropicProvider(api_key="synthetic")
    model = AnthropicModel("claude-sonnet-4-5", provider=provider)
    upload = AsyncMock(
        return_value=BetaFileMetadata(
            id="file-image",
            created_at=datetime.now(UTC),
            filename="image.png",
            mime_type="image/png",
            size_bytes=5,
            type="file",
        )
    )
    assert isinstance(provider.client, AsyncAnthropic)
    monkeypatch.setattr(provider.client.beta.files, "upload", upload)
    try:
        prompt = await InklingInk.prepare_prompt(["describe", IMAGE], model)
        assert prompt == [
            "describe",
            UploadedFile(
                file_id="file-image", provider_name="anthropic", media_type="image/png"
            ),
        ]
        upload.assert_awaited_once_with(
            file=(f"{IMAGE.identifier}.png", IMAGE.data, IMAGE.media_type)
        )
    finally:
        await provider.client.close()
