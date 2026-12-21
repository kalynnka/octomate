from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from click import unstyle
from octomate_cli.main import app
from typer.testing import CliRunner


def test_service_serve_help_is_available() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "octomate_cli.main", "service", "serve", "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--port" in unstyle(result.stdout)
    assert "--reload" in unstyle(result.stdout)


@pytest.mark.parametrize("reload", [True, False])
def test_foreground_run_passes_bind_and_reload_options(
    monkeypatch: pytest.MonkeyPatch, reload: bool
) -> None:
    monkeypatch.setenv("OCTOMATE__PORT", "8000")
    with (
        patch("octomate.server.run") as run,
        patch("uvicorn.config.logger.warning") as warning,
    ):
        result = CliRunner().invoke(
            app,
            ["service", "serve", "--host", "127.0.0.1", "--port", "9000"]
            + (["--reload"] if reload else []),
        )
    assert result.exit_code == 0, result.output
    warning.assert_not_called()
    run.assert_called_once()
    config = run.call_args.args[0]
    assert config.app == "octomate.app:create_app"
    assert config.factory is True
    assert config.lifespan == "on"
    assert config.ws == "websockets-sansio"
    assert config.host == "127.0.0.1"
    assert config.port == 9000
    assert config.should_reload is reload
    assert os.environ["OCTOMATE__PORT"] == "9000"


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("127.0.0.1", "127.0.0.1"),
        ("::1", "::1"),
        ("localhost", "127.0.0.1"),
        ("0.0.0.0", None),
        ("::", None),
        ("server.example", None),
    ],
)
def test_local_auth_checks_the_bind_override(
    monkeypatch: pytest.MonkeyPatch, host: str, expected: str | None
) -> None:
    for name in ("ACCESS_TOKEN_SALT", "REFRESH_TOKEN_SALT", "API_KEY_SALT"):
        monkeypatch.setenv(f"OCTOMATE__AUTH__{name}", f"test-{name.lower()}")
    monkeypatch.setenv("OCTOMATE__AUTH__LOCAL__ENABLED", "true")
    monkeypatch.setenv("OCTOMATE__HOST", "127.0.0.1")
    with patch("octomate.server.run") as run:
        result = CliRunner().invoke(
            app, ["service", "serve", "--host", host, "--reload"]
        )
    if expected is None:
        run.assert_not_called()
        assert result.exit_code != 0
        assert "loopback" in result.output
        return
    assert result.exit_code == 0, result.output
    run.assert_called_once()
    assert run.call_args.args[0].host == expected
    assert os.environ["OCTOMATE__HOST"] == expected


def test_server_without_local_auth_accepts_hostname_override() -> None:
    with patch("octomate.server.run") as run:
        result = CliRunner().invoke(
            app, ["service", "serve", "--host", "server.example"]
        )
    assert result.exit_code == 0, result.output
    assert run.call_args.args[0].host == "server.example"


@pytest.mark.parametrize(
    ("started", "error", "exit_code"),
    [
        (True, KeyboardInterrupt(), 0),
        (False, KeyboardInterrupt(), 3),
        (False, None, 3),
        (True, RuntimeError("serve failed"), 1),
    ],
    ids=["stop", "stop-before-startup", "startup-failure", "server-error"],
)
def test_foreground_exit_status(
    started: bool, error: BaseException | None, exit_code: int
) -> None:
    with patch("octomate.server.Server") as server_type:
        server = server_type.return_value
        server.started = started
        server.run_worker.side_effect = error
        result = CliRunner().invoke(app, ["service", "serve"])

    assert result.exit_code == exit_code, result.output
    if isinstance(error, RuntimeError):
        assert result.exception is error


def test_tmux_launches_service_serve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = tmp_path / ".venv/bin/python"
    monkeypatch.setattr(sys, "executable", str(executable))
    monkeypatch.delenv("TMUX", raising=False)
    with (
        patch("shutil.which", return_value="/usr/bin/tmux"),
        patch(
            "subprocess.run",
            side_effect=[
                subprocess.CompletedProcess(["tmux"], 1),
                subprocess.CompletedProcess(["tmux"], 0),
                subprocess.CompletedProcess(["tmux"], 0),
            ],
        ) as run,
    ):
        result = CliRunner().invoke(
            app,
            [
                "service",
                "serve",
                "--tmux",
                "--session",
                "test-server",
                "--host",
                "127.0.0.1",
                "--port",
                "9000",
                "--reload",
            ],
        )
    assert result.exit_code == 0, result.output
    assert run.call_count == 3
    assert run.call_args_list[1].args[0] == [
        "tmux",
        "new-session",
        "-d",
        "-s",
        "test-server",
        "-c",
        str(tmp_path),
        str(executable),
        "-m",
        "octomate_cli.main",
        "service",
        "serve",
        "--host",
        "127.0.0.1",
        "--port",
        "9000",
        "--reload",
    ]
    assert run.call_args_list[2].args[0] == [
        "tmux",
        "attach-session",
        "-t",
        "test-server",
    ]
