"""The actual bridge process feeds shared history and presentation unchanged."""

import asyncio
from pathlib import Path

import acp
import pytest
from acp import schema
from acp.utils import request_model
from octomate_protocol.acp import RUN_METADATA_KEY
from pydantic_ai.messages import (
    FunctionToolResultEvent,
    NativeToolCallPart,
    NativeToolReturnPart,
    PartStartEvent,
    TextPart,
)

from octomate.config.acp import AcpProvider
from octomate.tentacles.acp.adapter import AcpTranslator
from octomate.tentacles.acp.client import NativeAcpClient
from octomate.tentacles.acp.history import AcpHistory
from tests.cli.zcode.test_adapter import Client
from tests.cli.zcode.test_adapter import initialize as initialize
from tests.cli.zcode.test_adapter import provider as provider


@pytest.mark.parametrize("text", ["rich", "fallback", "rich-cancelled"])
async def test_bridge_preserves_content_usage_provenance_and_completion(
    provider: AcpProvider,
    initialize: schema.InitializeRequest,
    tmp_path: Path,
    text: str,
) -> None:
    callbacks = Client()
    async with (
        asyncio.timeout(20),
        NativeAcpClient.connect(provider, callbacks.handle, initialize) as client,
    ):
        session = await client.new_session(
            schema.NewSessionRequest(cwd=str(tmp_path), mcp_servers=[])
        )
        request = schema.PromptRequest(
            session_id=session.session_id,
            prompt=[acp.text_block(text), acp.image_block("aW1hZ2U=", "image/png")],
        )
        result = await request_model(
            client.connection, "session/prompt", request, schema.PromptResponse
        )
    history = AcpHistory(request)
    translator = AcpTranslator()
    events = [
        event
        for notification in callbacks.notifications
        for event in history.feed(notification)
    ]
    presented = [update for event in events for update in translator.translate(event)]
    assert history.answer == "commentary\n\nanswer"
    assert sum(isinstance(event, FunctionToolResultEvent) for event in events) == 1
    assert [
        event.part.content
        for event in events
        if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart)
    ] == ["commentary", "answer"]
    assert (
        len(
            [
                update
                for update in presented
                if isinstance(update, schema.ToolCallProgress)
                and update.status == "completed"
            ]
        )
        == 1
    )
    call = next(part for part in history.parts if isinstance(part, NativeToolCallPart))
    returned = next(
        part for part in history.parts if isinstance(part, NativeToolReturnPart)
    )
    assert call.args == {"path": "report.txt"}
    assert returned.outcome == "success"
    presented_tool = next(
        update
        for update in presented
        if isinstance(update, schema.ToolCallProgress) and update.status == "completed"
    )
    assert presented_tool.content == history.tools["rich-tool"].content
    assert history.response.usage.input_tokens == 100
    assert history.response.usage.cache_read_tokens == 40
    assert history.response.usage.cache_write_tokens == 10
    assert history.response.usage.details == {"reasoning_tokens": 5}
    assert history.usage.requests == 2
    assert result.stop_reason == (
        "cancelled" if text == "rich-cancelled" else "end_turn"
    )
    assert result.usage is not None
    assert result.usage.output_tokens == 20
    assert history.response.timestamp is not None
    assert history.request.timestamp is not None
    assert history.request.timestamp < history.response.timestamp
    assert history.run_metadata is not None
    assert history.run_metadata.trace_id == "fixture-trace"
    assert history.run_metadata.permission_mode == "build"
    assert history.response.metadata is not None
    assert RUN_METADATA_KEY in history.response.metadata
    assert any(
        isinstance(item, schema.ContentToolCallContent)
        and isinstance(item.content, schema.ImageContentBlock)
        for item in history.tools["rich-tool"].content or []
    )


@pytest.mark.parametrize(
    "text", ["private-error", "bad-usage", "closed-stream", "rich-max"]
)
async def test_failure_retains_partial_output_without_secret_error(
    provider: AcpProvider,
    initialize: schema.InitializeRequest,
    tmp_path: Path,
    text: str,
) -> None:
    callbacks = Client()
    async with (
        asyncio.timeout(20),
        NativeAcpClient.connect(provider, callbacks.handle, initialize) as client,
    ):
        session = await client.new_session(
            schema.NewSessionRequest(cwd=str(tmp_path), mcp_servers=[])
        )
        request = schema.PromptRequest(
            session_id=session.session_id, prompt=[acp.text_block(text)]
        )
        with pytest.raises(acp.RequestError) as caught:
            await request_model(
                client.connection, "session/prompt", request, schema.PromptResponse
            )
    assert "private-fixture-secret" not in str(caught.value)
    history = AcpHistory(request)
    for notification in callbacks.notifications:
        history.feed(notification)
    if text == "rich-max":
        assert history.response.usage.input_tokens == 100
        assert history.usage.requests == 2
    assert history.answer.startswith("commentary")
    assert history.run_metadata is not None
    assert history.run_metadata.trace_id == "fixture-trace"
    assert "private-fixture-secret" not in str(history.messages)
