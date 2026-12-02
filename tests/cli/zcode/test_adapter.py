"""ACP clients exercise a real adapter and a scripted ZCode child process."""

import asyncio
import sys
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import AsyncMock

import acp
import pytest
from acp import schema
from acp.utils import notify_model, request_model
from octomate_cli.tentacles.zcode.adapter import ZcodeAdapter
from octomate_cli.tentacles.zcode.wire import object_adapter
from pydantic import JsonValue, SecretStr
from uuid_utils.compat import uuid7

from octomate.config.acp import AcpProvider
from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat.sbx import SbxHabitat
from octomate.tentacles.acp.client import NativeAcpClient
from tests.habitat.agents.test_claude import executable as executable
from tests.habitat.test_contracts import IMAGE


async def test_resume_rejects_native_workspace_mismatch(tmp_path: Path) -> None:
    adapter = ZcodeAdapter()
    adapter.backend = AsyncMock()
    adapter.backend.send_request.return_value = {
        "session": {
            "sessionId": "forked",
            "workspace": {
                "workspacePath": str(tmp_path / "other"),
                "workspaceKey": "other",
            },
        },
        "settings": {
            "model": {"available": []},
            "thoughtLevel": {"enabled": False, "available": []},
            "mode": {"current": "build"},
        },
    }
    with pytest.raises(ValueError, match="another workspace"):
        await adapter.open_session(
            "session/resume", {"sessionId": "forked", "cwd": str(tmp_path)}
        )
    assert not adapter.sessions
    adapter.backend.send_request.assert_awaited_once()


@dataclass
class Client:
    updated: asyncio.Event = field(default_factory=asyncio.Event)
    answered: asyncio.Event = field(default_factory=asyncio.Event)
    tool_finished: asyncio.Event = field(default_factory=asyncio.Event)
    notifications: list[schema.SessionNotification] = field(default_factory=list)
    permissions: list[schema.RequestPermissionRequest] = field(default_factory=list)
    forms: list[schema.CreateFormSessionElicitationRequest] = field(
        default_factory=list
    )

    async def handle(
        self, method: str, params: JsonValue | None, notification: bool
    ) -> JsonValue | None:
        if method == "session/update" and notification:
            self.notifications.append(schema.SessionNotification.model_validate(params))
            self.updated.set()
            update = self.notifications[-1].update
            if isinstance(update, schema.AgentMessageChunk):
                self.answered.set()
            if (
                isinstance(update, schema.ToolCallProgress)
                and update.status == "completed"
            ):
                self.tool_finished.set()
            return None
        if method == "session/request_permission":
            self.permissions.append(
                schema.RequestPermissionRequest.model_validate(params)
            )
            return {"outcome": {"outcome": "selected", "optionId": "once"}}
        if method == "elicitation/create":
            self.forms.append(
                schema.CreateFormSessionElicitationRequest.model_validate(params)
            )
            return {"action": "accept", "content": {"answer_0": "one"}}
        raise acp.RequestError.method_not_found(method)


@pytest.fixture
def provider(tmp_path: Path) -> AcpProvider:
    return AcpProvider(
        command=sys.executable,
        args=[
            "-c",
            "from octomate_cli.main import app; app()",
            "zcode",
            "acp",
            "--command",
            sys.executable,
            "--arg",
            str(Path(__file__).with_name("fixtures") / "server.py"),
        ],
        env={"ZCODE_TEST_ROOT": SecretStr(str(tmp_path))},
    )


@pytest.fixture
def initialize() -> schema.InitializeRequest:
    return schema.InitializeRequest(
        protocol_version=1,
        client_capabilities=schema.ClientCapabilities(
            elicitation=schema.ElicitationCapabilities(
                form=schema.ElicitationFormCapabilities()
            )
        ),
    )


async def test_stdio_callbacks_streaming_settings_and_resume(
    provider: AcpProvider, initialize: schema.InitializeRequest, tmp_path: Path
) -> None:
    callbacks = Client()
    async with (
        asyncio.timeout(20),
        NativeAcpClient.connect(provider, callbacks.handle, initialize) as client,
    ):
        session = await client.new_session(
            schema.NewSessionRequest(
                cwd=str(tmp_path),
                mcp_servers=[
                    schema.HttpMcpServer(
                        type="http",
                        name="octomate",
                        url="https://example.com/mcp",
                        headers=[
                            schema.HttpHeader(name="Authorization", value="fixture")
                        ],
                    )
                ],
            )
        )
        assert [model.value for model in session.models] == [
            "personal/model",
            "personal/other",
        ]
        await session.select_mode(client.connection, "guarded")
        await session.select_model(client.connection, "personal/other")
        assert [model.value for model in session.models] == [
            "personal/model",
            "personal/other",
        ]
        await session.select_model(client.connection, "personal/model")
        await session.select_model(client.connection, "personal/other")
        result = await request_model(
            client.connection,
            "session/prompt",
            schema.PromptRequest(
                session_id=session.session_id, prompt=[acp.text_block("hello")]
            ),
            schema.PromptResponse,
        )
        assert result.stop_reason == "end_turn"
        await callbacks.answered.wait()
        await callbacks.tool_finished.wait()
        text = [
            item.update.content.text
            for item in callbacks.notifications
            if isinstance(item.update, schema.AgentMessageChunk)
            and isinstance(item.update.content, schema.TextContentBlock)
        ]
        assert text == ["answer"]
        assert callbacks.permissions[0].options[1].kind == "reject_once"
        assert callbacks.forms[0].requested_schema.required == ["answer_0"]
        assert [
            item.update.status
            for item in callbacks.notifications
            if isinstance(item.update, schema.ToolCallStart | schema.ToolCallProgress)
        ] == ["in_progress", "completed"]
    async with NativeAcpClient.connect(
        provider, callbacks.handle, initialize
    ) as client:
        resumed = await request_model(
            client.connection,
            "session/resume",
            schema.ResumeSessionRequest(
                session_id=session.session_id, cwd=str(tmp_path), mcp_servers=[]
            ),
            schema.ResumeSessionResponse,
        )
        assert resumed.config_options
        assert resumed.config_options[0].current_value == "guarded"
    records = [
        object_adapter.validate_json(line)
        for line in (tmp_path / "requests.jsonl").read_text().splitlines()
    ]
    create = next(
        object_adapter.validate_python(record["params"])
        for record in records
        if record.get("method") == "session/create"
    )
    assert create["mcpServers"] == [
        {
            "type": "http",
            "name": "octomate",
            "url": "https://example.com/mcp",
            "headers": [{"name": "Authorization", "value": "fixture"}],
        }
    ]
    model_request = next(
        object_adapter.validate_python(record["params"])
        for record in records
        if record.get("method") == "session/setModel"
    )
    assert model_request["model"] == {
        "providerId": "personal",
        "modelId": "other",
        "options": {"reasoningLevel": "high"},
    }
    answers = [
        record["result"]
        for record in records
        if record.get("id") in {"permission", "question"}
    ]
    assert answers == [
        {"decision": "allow"},
        {"action": "accept", "content": {"answer_0": "one"}},
    ]


@pytest.mark.parametrize("prompt", ["failed", "malformed", "disconnect"])
async def test_failure_completes_prompt(
    provider: AcpProvider,
    initialize: schema.InitializeRequest,
    tmp_path: Path,
    prompt: str,
) -> None:
    async with (
        asyncio.timeout(20),
        NativeAcpClient.connect(provider, Client().handle, initialize) as client,
    ):
        session = await client.new_session(
            schema.NewSessionRequest(cwd=str(tmp_path), mcp_servers=[])
        )
        with pytest.raises(acp.RequestError):
            await request_model(
                client.connection,
                "session/prompt",
                schema.PromptRequest(
                    session_id=session.session_id, prompt=[acp.text_block(prompt)]
                ),
                schema.PromptResponse,
            )


async def test_cancel_pending_prompt(
    provider: AcpProvider, initialize: schema.InitializeRequest, tmp_path: Path
) -> None:
    callbacks = Client()
    async with (
        asyncio.timeout(20),
        NativeAcpClient.connect(provider, callbacks.handle, initialize) as client,
    ):
        session = await client.new_session(
            schema.NewSessionRequest(cwd=str(tmp_path), mcp_servers=[])
        )
        prompt = asyncio.create_task(
            request_model(
                client.connection,
                "session/prompt",
                schema.PromptRequest(
                    session_id=session.session_id, prompt=[acp.text_block("wait")]
                ),
                schema.PromptResponse,
            )
        )
        await callbacks.updated.wait()
        await notify_model(
            client.connection,
            "session/cancel",
            schema.CancelNotification(session_id=session.session_id),
        )
        assert (await prompt).stop_reason == "cancelled"


@pytest.mark.timeout(20)
async def test_hosted_provider_uses_guest_stream(
    provider: AcpProvider,
    initialize: schema.InitializeRequest,
    executable: Path,
    tmp_path: Path,
) -> None:
    habitat = SbxHabitat(
        config=SbxHabitatConfig(image=IMAGE, executable=str(executable)),
        user_id=uuid7(),
        root=tmp_path,
        config_dir=tmp_path,
    )
    callbacks = Client()
    async with NativeAcpClient.connect(
        provider, callbacks.handle, initialize, habitat=habitat, cwd=str(tmp_path)
    ) as client:
        session = await client.new_session(
            schema.NewSessionRequest(cwd=str(tmp_path), mcp_servers=[])
        )
        result = await request_model(
            client.connection,
            "session/prompt",
            schema.PromptRequest(
                session_id=session.session_id, prompt=[acp.text_block("hello")]
            ),
            schema.PromptResponse,
        )
        assert result.stop_reason == "end_turn"
        assert callbacks.permissions


async def test_plan_is_independent_of_permission_policy(
    provider: AcpProvider, initialize: schema.InitializeRequest, tmp_path: Path
) -> None:
    callbacks = Client()
    async with NativeAcpClient.connect(
        provider, callbacks.handle, initialize
    ) as client:
        session = await client.new_session(
            schema.NewSessionRequest(cwd=str(tmp_path), mcp_servers=[])
        )
        assert {mode.value for mode in session.permission_modes} == {
            "build",
            "edit",
            "guarded",
            "yolo",
        }
        with pytest.raises(ValueError, match="does not offer mode"):
            await session.select_mode(client.connection, "plan")
        await session.select_mode(client.connection, "guarded")
        for enabled in ("on", "off"):
            response = await request_model(
                client.connection,
                "session/set_config_option",
                schema.SetSessionConfigOptionSelectRequest(
                    session_id=session.session_id, config_id="plan", value=enabled
                ),
                schema.SetSessionConfigOptionResponse,
            )
            options = {option.id: option for option in response.config_options}
            assert options["mode"].current_value == "guarded"
            assert options["plan"].current_value == enabled
        records = [
            object_adapter.validate_json(line)
            for line in (tmp_path / "requests.jsonl").read_text().splitlines()
        ]
        assert not any(record.get("method") == "session/send" for record in records)
        assert sum(
            record.get("method") == "v4/conversation/subscribe" for record in records
        ) == sum(
            record.get("method") == "v4/conversation/unsubscribe" for record in records
        )
