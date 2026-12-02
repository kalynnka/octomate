"""Command intent is validated against native identity, never guessed from chat text."""

from pathlib import Path

import acp
import pytest
from acp import schema
from acp.utils import request_model
from octomate_cli.tentacles.zcode.wire import object_adapter
from octomate_protocol.acp import COMMAND_METADATA_KEY, AcpCommand
from octomate_protocol.zcode import ZcodeCommandProbe, ZcodeCommands

from octomate.config.acp import AcpProvider
from octomate.tentacles.acp.client import NativeAcpClient
from tests.cli.zcode.test_adapter import Client
from tests.cli.zcode.test_adapter import initialize as initialize
from tests.cli.zcode.test_adapter import provider as provider


async def test_discovery_does_not_open_or_resume_a_session(
    provider: AcpProvider, initialize: schema.InitializeRequest, tmp_path: Path
) -> None:
    async with NativeAcpClient.connect(provider, Client().handle, initialize) as client:
        catalog = await request_model(
            client.connection,
            "_zcode/commands",
            ZcodeCommandProbe(cwd=str(tmp_path)),
            ZcodeCommands,
        )
    assert catalog.skills.authority == "workspace"
    assert len({skill.command_id for skill in catalog.skills.skills}) == 2
    assert {skill.name for skill in catalog.skills.skills} == {"review"}
    methods = [
        object_adapter.validate_json(line).get("method")
        for line in (tmp_path / "requests.jsonl").read_text().splitlines()
    ]
    assert "skills/referenceCatalog" in methods
    assert "workspace/readPresentation" in methods
    assert not any(
        isinstance(method, str) and method.startswith("session/") for method in methods
    )


@pytest.mark.parametrize(
    ("command_id", "expected"),
    [
        ("slash:custom:hello", '/hello   raw "args"\n next  '),
        (
            "skill:plugin-skill",
            '[$review](</config/plugins/review/SKILL.md>)   raw "args"\n next  ',
        ),
    ],
)
async def test_exact_identity_and_raw_arguments_reach_native_dispatch(
    command_id: str,
    expected: str,
    provider: AcpProvider,
    initialize: schema.InitializeRequest,
    tmp_path: Path,
) -> None:
    async with NativeAcpClient.connect(provider, Client().handle, initialize) as client:
        session = await client.new_session(
            schema.NewSessionRequest(cwd=str(tmp_path), mcp_servers=[])
        )
        result = await request_model(
            client.connection,
            "session/prompt",
            schema.PromptRequest(
                session_id=session.session_id,
                prompt=[
                    schema.TextContentBlock(
                        type="text",
                        text="display only",
                        field_meta={
                            COMMAND_METADATA_KEY: AcpCommand(
                                command_id=command_id, arguments='  raw "args"\n next  '
                            ).model_dump(mode="json")
                        },
                    ),
                    acp.image_block("eA==", "image/png"),
                ],
            ),
            schema.PromptResponse,
        )
        assert result.stop_reason == "end_turn"
    records = [
        object_adapter.validate_json(line)
        for line in (tmp_path / "requests.jsonl").read_text().splitlines()
    ]
    sends = [
        object_adapter.validate_python(record["params"])
        for record in records
        if record.get("method") == "session/send"
    ]
    assert len(sends) == 1
    assert sends[0]["content"] == expected
    assert sends[0]["attachments"]
    assert any(
        record.get("method") == "skills/referenceCatalog"
        and object_adapter.validate_python(record["params"]).get("sessionId")
        == session.session_id
        for record in records
    )


@pytest.mark.parametrize(
    "command_id",
    [
        "slash:custom:deleted",
        "slash:builtin:goal",
        "slash:builtin:workflow",
        "slash:builtin:unknown",
        "skill:unknown",
    ],
)
async def test_unknown_or_unsupported_command_never_becomes_chat(
    command_id: str,
    provider: AcpProvider,
    initialize: schema.InitializeRequest,
    tmp_path: Path,
) -> None:
    async with NativeAcpClient.connect(provider, Client().handle, initialize) as client:
        session = await client.new_session(
            schema.NewSessionRequest(cwd=str(tmp_path), mcp_servers=[])
        )
        with pytest.raises(acp.RequestError):
            await request_model(
                client.connection,
                "session/prompt",
                schema.PromptRequest(
                    session_id=session.session_id,
                    prompt=[
                        schema.TextContentBlock(
                            type="text",
                            text="do not send",
                            field_meta={
                                COMMAND_METADATA_KEY: AcpCommand(
                                    command_id=command_id
                                ).model_dump(mode="json")
                            },
                        )
                    ],
                ),
                schema.PromptResponse,
            )
    assert '"method": "session/send"' not in (tmp_path / "requests.jsonl").read_text()


async def test_compact_uses_native_control_and_completion_stream(
    provider: AcpProvider, initialize: schema.InitializeRequest, tmp_path: Path
) -> None:
    callbacks = Client()
    async with NativeAcpClient.connect(
        provider, callbacks.handle, initialize
    ) as client:
        session = await client.new_session(
            schema.NewSessionRequest(cwd=str(tmp_path), mcp_servers=[])
        )
        result = await request_model(
            client.connection,
            "session/prompt",
            schema.PromptRequest(
                session_id=session.session_id,
                prompt=[
                    schema.TextContentBlock(
                        type="text",
                        text="/compact keep details",
                        field_meta={
                            COMMAND_METADATA_KEY: AcpCommand(
                                command_id="slash:builtin:compact",
                                arguments="keep details",
                            ).model_dump(mode="json")
                        },
                    )
                ],
            ),
            schema.PromptResponse,
        )
        assert result.stop_reason == "end_turn"
    records = [
        object_adapter.validate_json(line)
        for line in (tmp_path / "requests.jsonl").read_text().splitlines()
    ]
    compact = [
        object_adapter.validate_python(record["params"])
        for record in records
        if record.get("method") == "session/compact"
    ]
    assert len(compact) == 1
    assert compact[0]["instructions"] == "keep details"
    assert compact[0]["inputId"]
    assert not any(record.get("method") == "session/send" for record in records)
    assert callbacks.notifications
