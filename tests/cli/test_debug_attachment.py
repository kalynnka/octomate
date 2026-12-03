"""Debug attachment installs stable shims once and toggles dual upload without rewriting hooks."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

import pytest
from octomate_cli.config import cli_settings
from octomate_cli.main import app
from octomate_cli.streaming.files import tail_path
from typer.testing import CliRunner

from scripts import debug_attachment


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "workspace with spaces"
    config = root / ".octomate"
    config.mkdir(parents=True)
    (config / "cli.toml").write_text(
        'url = "https://primary.example"\ntoken = "primary-token"\nmcp_auth = "apikey"\n'
    )
    (config / "cli.debug.toml").write_text(
        'url = "https://debug.example"\ntoken = "debug-token"\nmcp_auth = "apikey"\n'
    )
    venv_bin = root / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").symlink_to(sys.executable)
    local_cli = venv_bin / "octomate"
    local_cli.write_text("#!/bin/sh\nexit 0\n")
    local_cli.chmod(0o755)

    cli_dir = root / "cli" / "octomate_cli"
    cli_dir.mkdir(parents=True)
    (cli_dir / "emit.py").write_text("print('{}')\n")
    (cli_dir / "launch.py").write_text("pass\n")

    home = tmp_path / "user"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv(debug_attachment.DEBUG_DIR_ENV, raising=False)
    monkeypatch.chdir(root)
    return root


def fake_primary_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> debug_attachment.RuntimePaths:
    global_dir = tmp_path / "global tools"
    global_dir.mkdir(exist_ok=True)
    global_cli = global_dir / "octomate"
    global_cli.write_text(f"#!{sys.executable}\n")
    global_cli.chmod(0o755)
    emit_script = global_dir / "emit.py"
    emit_script.write_text("print('{}')\n")
    launch_script = global_dir / "launch.py"
    launch_script.write_text("pass\n")
    runtime = debug_attachment.RuntimePaths(
        python=sys.executable,
        cli=str(global_cli),
        emit=str(emit_script),
        launch=str(launch_script),
    )
    monkeypatch.setattr(debug_attachment, "resolve_primary_runtime", lambda: runtime)
    return runtime


def test_install_writes_stable_shims_and_preserves_custom_and_existing_project_hooks(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_primary_runtime(tmp_path, monkeypatch)
    project = workspace / ".claude" / "settings.json"
    project.parent.mkdir()
    project.write_text(
        json.dumps(
            {
                "model": "keep-model",
                "hooks": {
                    "UserPromptSubmit": [
                        {
                            "hooks": [
                                {"type": "command", "command": "echo keep"},
                                {
                                    "type": "command",
                                    "command": "/old/python /old/launch.py --path /hooks/claude",
                                },
                            ]
                        }
                    ]
                },
            }
        )
    )
    unrelated = project.with_name("settings.local.json")
    unrelated.write_text('{"permissions": {"allow": ["Read"]}}\n')

    debug_attachment.cmd_install(workspace)

    debug_root = debug_attachment.debug_dir()
    python_link, shim_script = debug_attachment.shim_paths(debug_root)
    assert python_link.is_symlink()
    assert shim_script.is_file()
    assert (debug_root / "primary.json").is_file()

    for path in (Path.home() / ".claude" / "settings.json", project):
        raw = path.read_text()
        assert str(shim_script) in raw
        assert "/old/" not in raw
    assert str(shim_script) in (Path.home() / ".codex" / "hooks.json").read_text()
    assert not (workspace / ".codex" / "hooks.json").exists()
    assert unrelated.read_text() == '{"permissions": {"allow": ["Read"]}}\n'

    saved = json.loads(project.read_text())
    assert saved["model"] == "keep-model"
    assert saved["hooks"]["UserPromptSubmit"][0]["hooks"] == [
        {"type": "command", "command": "echo keep"}
    ]


def test_on_and_off_update_state_without_modifying_hook_files_or_primary_cli_toml(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_primary_runtime(tmp_path, monkeypatch)
    debug_attachment.cmd_install(workspace)

    codex_hooks = Path.home() / ".codex" / "hooks.json"
    claude_hooks = Path.home() / ".claude" / "settings.json"
    cli_toml = workspace / ".octomate" / "cli.toml"
    codex_before = hashlib.sha256(codex_hooks.read_bytes()).hexdigest()
    claude_before = hashlib.sha256(claude_hooks.read_bytes()).hexdigest()
    cli_before = cli_toml.read_bytes()

    debug_attachment.cmd_on(
        workspace, debug_config=None, with_mcp=False, if_installed=False
    )
    state = json.loads((debug_attachment.debug_dir() / "state.json").read_text())
    assert state["enabled"] is True
    assert Path(state["workspace"]) == workspace
    assert (
        Path(state["debug_config"])
        == (workspace / ".octomate" / "cli.debug.toml").resolve()
    )
    assert hashlib.sha256(codex_hooks.read_bytes()).hexdigest() == codex_before
    assert hashlib.sha256(claude_hooks.read_bytes()).hexdigest() == claude_before
    assert cli_toml.read_bytes() == cli_before

    debug_attachment.cmd_off(with_mcp=False, if_installed=False)
    state = json.loads((debug_attachment.debug_dir() / "state.json").read_text())
    assert state["enabled"] is False
    assert hashlib.sha256(codex_hooks.read_bytes()).hexdigest() == codex_before
    assert hashlib.sha256(claude_hooks.read_bytes()).hexdigest() == claude_before
    assert cli_toml.read_bytes() == cli_before


def test_on_and_off_with_mcp_switch_entries_without_overwriting_cli_toml(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary = fake_primary_runtime(tmp_path, monkeypatch)
    debug_attachment.cmd_install(workspace)
    cli_toml = workspace / ".octomate" / "cli.toml"
    cli_before = cli_toml.read_bytes()

    def run(
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        with monkeypatch.context() as context:
            context.setattr(sys, "argv", [args[0]])
            if env is not None:
                for key in (
                    "OCTOMATE_CLI_URL",
                    "OCTOMATE_CLI_TOKEN",
                    "OCTOMATE_CLI_MCP_AUTH",
                ):
                    if key in env:
                        context.setenv(key, env[key])
                    else:
                        context.delenv(key, raising=False)
            cli_settings.cache_clear()
            result = CliRunner().invoke(app, args[1:])
        assert result.exit_code == 0, result.output
        return subprocess.CompletedProcess(args, 0, result.output)

    monkeypatch.setattr(debug_attachment.subprocess, "run", run)

    debug_attachment.cmd_on(
        workspace, debug_config=None, with_mcp=True, if_installed=False
    )
    codex = tomllib.loads((Path.home() / ".codex" / "config.toml").read_text())
    claude = json.loads((Path.home() / ".claude.json").read_text())
    assert (
        codex["mcp_servers"]["octomate"]["url"] == "https://debug.example/octomate/mcp"
    )
    assert (
        claude["mcpServers"]["octomate"]["url"] == "https://debug.example/octomate/mcp"
    )
    assert cli_toml.read_bytes() == cli_before

    debug_attachment.cmd_off(with_mcp=True, if_installed=False)
    codex = tomllib.loads((Path.home() / ".codex" / "config.toml").read_text())
    claude = json.loads((Path.home() / ".claude.json").read_text())
    assert (
        codex["mcp_servers"]["octomate"]["url"]
        == "https://primary.example/octomate/mcp"
    )
    assert (
        claude["mcpServers"]["octomate"]["url"]
        == "https://primary.example/octomate/mcp"
    )
    assert primary["cli"]
    assert cli_toml.read_bytes() == cli_before


def test_if_installed_is_silent_noop_before_install(workspace: Path) -> None:
    debug_attachment.cmd_on(
        workspace, debug_config=None, with_mcp=False, if_installed=True
    )
    debug_attachment.cmd_off(with_mcp=False, if_installed=True)
    assert not (debug_attachment.debug_dir() / "state.json").exists()


def test_missing_debug_config_fails_before_touching_state_or_hooks(
    workspace: Path,
) -> None:
    (workspace / ".octomate" / "cli.debug.toml").unlink()
    with pytest.raises(RuntimeError, match="No debug client config found"):
        debug_attachment.cmd_on(
            workspace, debug_config=None, with_mcp=False, if_installed=False
        )
    assert not (debug_attachment.debug_dir() / "state.json").exists()


def test_hook_shim_fans_out_emit_and_isolates_launch_tmpdir(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary = fake_primary_runtime(tmp_path, monkeypatch)
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    Path(primary["emit"]).write_text(
        "import json, os, sys\n"
        f"open({str(out_dir / 'primary_emit.json')!r}, 'w').write(json.dumps({{"
        "'url': os.environ.get('OCTOMATE_CLI_URL'), 'stdin': sys.stdin.read()"
        "}))\n"
        "print('{}')\n"
    )
    Path(primary["launch"]).write_text(
        "import json, os, sys, tempfile\n"
        f"open({str(out_dir / 'primary_launch.json')!r}, 'w').write(json.dumps({{"
        "'url': os.environ.get('OCTOMATE_CLI_URL'), 'tmpdir': tempfile.gettempdir()"
        "}))\n"
    )
    (workspace / "cli" / "octomate_cli" / "emit.py").write_text(
        "import json, os, sys\n"
        f"open({str(out_dir / 'debug_emit.json')!r}, 'w').write(json.dumps({{"
        "'url': os.environ.get('OCTOMATE_CLI_URL'), "
        "'token': os.environ.get('OCTOMATE_CLI_TOKEN'), "
        "'stdin': sys.stdin.read()"
        "}))\n"
        "print('DEBUG_NOISE')\n"
    )
    (workspace / "cli" / "octomate_cli" / "launch.py").write_text(
        "import json, os, sys, tempfile\n"
        f"open({str(out_dir / 'debug_launch.json')!r}, 'w').write(json.dumps({{"
        "'url': os.environ.get('OCTOMATE_CLI_URL'), "
        "'token': os.environ.get('OCTOMATE_CLI_TOKEN'), "
        "'tmpdir': tempfile.gettempdir()"
        "}))\n"
    )

    debug_attachment.cmd_install(workspace)
    debug_attachment.cmd_on(
        workspace, debug_config=None, with_mcp=False, if_installed=False
    )

    codex_data = json.loads((Path.home() / ".codex" / "hooks.json").read_text())
    emit_cmd = next(
        hook["command"]
        for group in codex_data["hooks"]["Stop"]
        for hook in group["hooks"]
        if "emit" in hook["command"]
    )
    launch_cmd = next(
        hook["command"]
        for group in codex_data["hooks"]["UserPromptSubmit"]
        for hook in group["hooks"]
        if "launch" in hook["command"]
    )

    env = {
        **os.environ,
        "HOME": str(Path.home()),
        "OCTOMATE_DEBUG_DIR": str(debug_attachment.debug_dir()),
        "OCTOMATE_DEBUG_HOOK_LOG": str(tmp_path / "debug.log"),
        "OCTOMATE_DEBUG_TAIL_TMPDIR": str(tmp_path / "tail-debug"),
    }
    emit_result = subprocess.run(
        shlex.split(emit_cmd),
        input='{"hook_event_name":"Stop","session_id":"s1"}',
        cwd=workspace,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert emit_result.stdout.strip() == "{}"

    deadline = time.monotonic() + 5.0
    while not (out_dir / "debug_emit.json").is_file() and time.monotonic() < deadline:
        time.sleep(0.05)

    primary_emit = json.loads((out_dir / "primary_emit.json").read_text())
    debug_emit = json.loads((out_dir / "debug_emit.json").read_text())
    assert primary_emit["url"] is None
    assert debug_emit["url"] == "https://debug.example"
    assert debug_emit["token"] == "debug-token"
    assert primary_emit["stdin"] == debug_emit["stdin"]

    subprocess.run(
        shlex.split(launch_cmd),
        input='{"hook_event_name":"UserPromptSubmit","session_id":"s1"}',
        cwd=workspace,
        env=env,
        check=True,
        text=True,
    )
    primary_launch = json.loads((out_dir / "primary_launch.json").read_text())
    debug_launch = json.loads((out_dir / "debug_launch.json").read_text())
    assert primary_launch["url"] is None
    assert debug_launch["url"] == "https://debug.example"
    assert primary_launch["tmpdir"] != debug_launch["tmpdir"]

    monkeypatch.setenv("TMPDIR", primary_launch["tmpdir"])
    monkeypatch.setattr(tempfile, "tempdir", None)
    primary_lock = tail_path("codex", "s1")
    monkeypatch.setenv("TMPDIR", debug_launch["tmpdir"])
    monkeypatch.setattr(tempfile, "tempdir", None)
    debug_lock = tail_path("codex", "s1")
    assert primary_lock != debug_lock
