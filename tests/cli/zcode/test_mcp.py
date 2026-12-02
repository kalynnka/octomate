"""Native MCP configuration preserves unrelated settings and native auth ownership."""

import json
from pathlib import Path

import pytest
from octomate_cli.config import CLISettings
from octomate_cli.main import app
from octomate_cli.tentacles import mcp
from typer.testing import CliRunner


@pytest.mark.parametrize("oauth", [True, False])
def test_install_show_and_remove(
    oauth: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        mcp,
        "cli_settings",
        lambda: CLISettings.model_construct(
            url="http://localhost:8000", token="test-secret"
        ),
    )
    path = tmp_path / "config.json"
    original = {
        "model": "keep",
        "mcp": {"custom": True, "servers": {"other": {"command": "keep"}}},
    }
    path.write_text(json.dumps(original))
    runner = CliRunner()
    options = ["--config-file", str(path)]
    for _ in range(2):
        result = runner.invoke(
            app,
            ["zcode", "mcp", "install", "--oauth" if oauth else "--api-key", *options],
        )
        assert result.exit_code == 0, result.output
        assert "test-secret" not in result.output
    installed = json.loads(path.read_text())
    entry = installed["mcp"]["servers"].pop("octomate")
    assert installed == original
    assert entry["url"] == "http://localhost:8000/octomate/mcp"
    assert entry["headers"]["X-Octomate-Client"] == "zcode"
    assert path.stat().st_mode & 0o777 == 0o600
    if oauth:
        assert entry["oauth"] == {"type": "authorization_code", "scope": "mcp"}
        assert "Authorization" not in entry["headers"]
    else:
        assert entry["headers"]["Authorization"] == "Bearer test-secret"
        assert "oauth" not in entry
    shown = runner.invoke(app, ["zcode", "mcp", "show", *options])
    assert shown.exit_code == 0
    assert "test-secret" not in shown.output
    removed = runner.invoke(app, ["zcode", "mcp", "uninstall", *options])
    assert removed.exit_code == 0
    assert json.loads(path.read_text()) == original


def test_invalid_config_is_preserved(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text('{"mcp": "invalid"}')
    result = CliRunner().invoke(
        app,
        [
            "zcode",
            "mcp",
            "install",
            "--url",
            "http://localhost:8000",
            "--oauth",
            "--config-file",
            str(path),
        ],
    )
    assert result.exit_code != 0
    assert path.read_text() == '{"mcp": "invalid"}'


def test_oauth_replaces_an_embedded_key(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "mcp": {
                    "servers": {
                        "octomate": {"headers": {"Authorization": "Bearer old-secret"}}
                    }
                }
            }
        )
    )
    result = CliRunner().invoke(
        app,
        [
            "zcode",
            "mcp",
            "install",
            "--url",
            "http://localhost:8000",
            "--oauth",
            "--config-file",
            str(path),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "old-secret" not in path.read_text()
