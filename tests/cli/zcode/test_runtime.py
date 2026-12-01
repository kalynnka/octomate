"""Runtime qualification fails before any model request and keeps errors safe."""

import os
import sys
from pathlib import Path

import acp
import pytest
from acp import schema
from octomate_cli.main import app
from octomate_cli.tentacles.zcode.auth import Credentials
from octomate_cli.tentacles.zcode.runtime import check_runtime, serve
from pydantic import SecretStr
from typer.testing import CliRunner

from octomate.config.acp import AcpProvider
from octomate.tentacles.acp.client import NativeAcpClient
from tests.cli.zcode.test_adapter import Client
from tests.cli.zcode.test_adapter import initialize as initialize
from tests.cli.zcode.test_adapter import provider as provider

SERVER = Path(__file__).with_name("fixtures") / "server.py"


def test_startup_error_does_not_dump_environment(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        app,
        ["zcode", "acp", "--command", str(tmp_path / "missing")],
        env={"ZCODE_CREDENTIAL_SECRET": "private-runtime-secret"},
    )
    assert result.exit_code == 1
    assert "ZCode startup failed" in result.output
    assert "private-runtime-secret" not in result.output
    assert "Traceback" not in result.output


@pytest.mark.parametrize("version", ["0.17.0", "0.19.0", "secret-value"])
async def test_runtime_version_is_qualified(version: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"requires Agent CLI 0\.18\.0") as error:
        await check_runtime(
            sys.executable,
            [str(SERVER)],
            {
                **os.environ,
                "ZCODE_TEST_ROOT": str(tmp_path),
                "ZCODE_TEST_VERSION": version,
            },
        )
    assert version not in str(error.value)


async def test_missing_executable_is_actionable(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="configured runtime command"):
        await check_runtime(str(tmp_path / "missing"), [], {})


@pytest.mark.parametrize("contents", [None, "secret-value", "{}"])
async def test_missing_or_malformed_builtin_is_safe(
    tmp_path: Path, contents: str | None
) -> None:
    path = tmp_path / "builtin.json"
    if contents is not None:
        path.write_text(contents)
    with pytest.raises(ValueError, match="builtin provider configuration") as error:
        await serve(sys.executable, [], path, "bigmodel")
    assert "secret-value" not in str(error.value)


async def test_missing_credentials_are_actionable(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="sign in"):
        await Credentials(tmp_path / "missing").read()


async def test_required_app_server_capability_is_checked(
    provider: AcpProvider, initialize: schema.InitializeRequest
) -> None:
    provider.env["ZCODE_TEST_INCOMPATIBLE"] = SecretStr("1")
    with pytest.raises(acp.RequestError) as error:
        async with NativeAcpClient.connect(provider, Client().handle, initialize):
            pytest.fail("An incompatible app-server must not initialize")
    assert "sessionLifecycleWorkspace" in str(error.value.data)


async def test_unavailable_model_and_effort_are_rejected_before_prompt(
    provider: AcpProvider, initialize: schema.InitializeRequest, tmp_path: Path
) -> None:
    async with NativeAcpClient.connect(provider, Client().handle, initialize) as client:
        session = await client.new_session(
            schema.NewSessionRequest(cwd=str(tmp_path), mcp_servers=[])
        )
        with pytest.raises(ValueError, match="does not offer model"):
            await session.select_model(client.connection, "removed/model")
        with pytest.raises(ValueError, match="does not offer effort"):
            await session.select_effort(client.connection, "unavailable")
    assert '"method": "session/send"' not in (tmp_path / "requests.jsonl").read_text()
