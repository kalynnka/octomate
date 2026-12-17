"""Preparation writes an isolated draft without activating a desktop service."""

from __future__ import annotations

import os
import plistlib
import pwd
import subprocess
from pathlib import Path
from typing import TextIO
from unittest.mock import Mock
from unittest.mock import call as mock_call

import pytest
import typer
import yaml
from click import unstyle
from octomate_cli import init as init_cli
from octomate_cli import service as service_cli
from octomate_cli import wizard
from octomate_cli.installation import DeploymentTarget, Installation
from octomate_cli.mcp import McpPreset
from octomate_cli.service import PlistService, Release, service_typer
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from pydantic import TypeAdapter
from rich.console import Console
from typer.testing import CliRunner

runner = CliRunner()


@pytest.mark.parametrize("yes", [False, True])
@pytest.mark.parametrize(
    ("agents", "services"),
    [
        (["codex"], ["openai"]),
        (["claude", "codex", "deepseek"], ["anthropic", "openai", "deepseek"]),
    ],
)
def test_sbx_selection_runs_shared_setup_and_passes_image_to_preparation(
    tmp_path: Path,
    commands: Mock,
    monkeypatch: pytest.MonkeyPatch,
    yes: bool,
    agents: list[str],
    services: list[str],
) -> None:
    monkeypatch.setattr(wizard, "select_tentacles", Mock(return_value=agents))
    sequence = Mock()
    setup = sequence.host
    credentials = sequence.credentials
    monkeypatch.setattr(init_cli, "setup_habitat", setup)
    monkeypatch.setattr(init_cli, "setup_credentials", credentials)
    image = "example.test/agents@sha256:" + "a" * 64
    result = runner.invoke(
        service_typer,
        [
            "init",
            "--prepare",
            "--root",
            str(tmp_path / "service"),
            "--port",
            "8123",
            *(argument for name in agents for argument in ("--agent", name)),
            "--channel",
            "none",
            *(["--habitat", "sbx", "--sandbox-image", image, "--yes"] if yes else []),
        ],
        input="" if yes else "sbx\n" * len(agents) + f"{image}\ny\n",
    )
    assert result.exit_code == 0, result.output
    assert sequence.mock_calls == [
        mock_call.host("sbx", check=yes),
        *(
            mock_call.credentials("sbx", service=service, check=yes)
            for service in services
        ),
    ]
    arguments = commands.call_args_list[2].args[0]
    assert arguments[arguments.index("--sandbox-image") + 1] == image


def test_declining_sbx_review_does_not_set_up_host(
    tmp_path: Path, commands: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wizard, "select_tentacles", Mock(return_value=["codex"]))
    setup = Mock()
    monkeypatch.setattr(init_cli, "setup_habitat", setup)
    credentials = Mock()
    monkeypatch.setattr(init_cli, "setup_credentials", credentials)
    result = runner.invoke(
        service_typer,
        ["init", "--prepare", "--root", str(tmp_path / "service"), "--port", "8123"],
        input="sbx\nexample.test/agents@sha256:" + "a" * 64 + "\nn\n",
    )
    assert result.exit_code == 1
    setup.assert_not_called()
    credentials.assert_not_called()
    commands.assert_not_called()


@pytest.mark.parametrize("yes", [False, True])
def test_acp_wizard_passes_provider_arguments_and_uses_shared_sbx_setup(
    tmp_path: Path, commands: Mock, monkeypatch: pytest.MonkeyPatch, yes: bool
) -> None:
    monkeypatch.setattr(wizard, "select_tentacles", Mock(return_value=["acp"]))
    setup = Mock()
    monkeypatch.setattr(init_cli, "setup_habitat", setup)
    credentials = Mock()
    monkeypatch.setattr(init_cli, "setup_credentials", credentials)
    image = "example.test/agents@sha256:" + "a" * 64
    command = "/opt/acp provider"
    result = runner.invoke(
        service_typer,
        [
            "init",
            "--prepare",
            "--root",
            str(tmp_path / "service"),
            "--port",
            "8123",
            "--agent",
            "acp",
            "--channel",
            "none",
            "--habitat",
            "sbx",
            "--sandbox-image",
            image,
            *(
                [
                    "--acp-command",
                    command,
                    "--acp-arg=--stdio",
                    "--acp-arg=two words",
                    "--yes",
                ]
                if yes
                else []
            ),
        ],
        input="" if yes else f"{command}\n--stdio 'two words'\ny\n",
    )
    assert result.exit_code == 0, result.output
    assert "ACP provider" in result.output
    assert "two words" in result.output
    setup.assert_called_once_with("sbx", check=yes)
    credentials.assert_not_called()
    arguments = commands.call_args_list[2].args[0]
    assert arguments[arguments.index("--acp-command") + 1] == command
    assert "--acp-arg=--stdio" in arguments
    assert "--acp-arg=two words" in arguments
    assert not (tmp_path / "service/octomate.db").exists()


@pytest.mark.parametrize("yes", [False, True])
def test_inkling_wizard_selects_model_and_uses_shared_sbx_setup(
    tmp_path: Path, commands: Mock, monkeypatch: pytest.MonkeyPatch, yes: bool
) -> None:
    monkeypatch.setattr(wizard, "select_tentacles", Mock(return_value=["inkling"]))
    setup = Mock()
    monkeypatch.setattr(init_cli, "setup_habitat", setup)
    credentials = Mock()
    monkeypatch.setattr(init_cli, "setup_credentials", credentials)
    image = "example.test/agents@sha256:" + "a" * 64
    model = "openai:gpt-5-mini"
    result = runner.invoke(
        service_typer,
        [
            "init",
            "--prepare",
            "--root",
            str(tmp_path / "service"),
            "--port",
            "8123",
            "--agent",
            "inkling",
            "--channel",
            "none",
            "--habitat",
            "sbx",
            "--sandbox-image",
            image,
            *(
                [
                    "--inkling-model",
                    model,
                    "--yes",
                ]
                if yes
                else []
            ),
        ],
        input="" if yes else f"{model}\ny\n",
    )
    assert result.exit_code == 0, result.output
    assert "Inkling model" in result.output
    assert model in result.output
    setup.assert_called_once_with("sbx", check=yes)
    credentials.assert_not_called()
    arguments = commands.call_args_list[2].args[0]
    assert arguments[arguments.index("--inkling-model") + 1] == model
    assert not (tmp_path / "service/octomate.db").exists()


@pytest.mark.parametrize(
    ("agent", "options", "message"),
    [
        ("inkling", [], "non-empty --inkling-model"),
        ("inkling", ["--inkling-model", " "], "non-empty --inkling-model"),
        ("codex", ["--inkling-model", "openai:gpt-5-mini"], "requires --agent inkling"),
        ("acp", [], "non-empty --acp-command"),
        ("acp", ["--acp-command", " "], "non-empty --acp-command"),
        ("codex", ["--acp-command", "provider"], "require --agent acp"),
        ("codex", ["--acp-arg=--stdio"], "require --agent acp"),
    ],
)
def test_invalid_agent_options_are_rejected_before_preparation(
    tmp_path: Path, commands: Mock, agent: str, options: list[str], message: str
) -> None:
    result = runner.invoke(
        service_typer,
        [
            "init",
            "--prepare",
            "--root",
            str(tmp_path / "service"),
            "--port",
            "8123",
            "--agent",
            agent,
            "--channel",
            "none",
            "--yes",
            *options,
        ],
    )
    assert result.exit_code == 2, result.output
    assert message in unstyle(result.output)
    commands.assert_not_called()
    assert not (tmp_path / "service").exists()


def test_acp_wizard_rejects_unclosed_argument_quotes(
    tmp_path: Path, commands: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wizard, "select_tentacles", Mock(return_value=["acp"]))
    result = runner.invoke(
        service_typer,
        ["init", "--prepare", "--root", str(tmp_path / "service"), "--port", "8123"],
        input="provider\n'unclosed\n",
    )
    assert result.exit_code == 2, result.output
    assert "Invalid ACP arguments" in unstyle(result.output)
    commands.assert_not_called()


@pytest.mark.parametrize("target", ["systemd", "manual"])
def test_linux_prepares_without_launchd_or_activation(
    tmp_path: Path, commands: Mock, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    monkeypatch.setattr(init_cli.sys, "platform", "linux")
    root = tmp_path / "service with spaces % $"
    args = [
        "init",
        "--prepare",
        "--root",
        str(root),
        "--yes",
        "--port",
        "8123",
        "--agent",
        "codex",
        "--channel",
        "none",
    ]
    if target == "manual":
        args.extend(["--target", target])
    result = runner.invoke(service_typer, args)
    assert result.exit_code == 0, result.output
    assert not (root / "control/io.octomate.server.plist").exists()
    assert not (root / "octomate.db").exists()
    calls = [call.args[0] for call in commands.call_args_list]
    assert calls[2][-2:] == ["--target", target]
    assert all("systemctl" not in call and "launchctl" not in call for call in calls)
    if target == "systemd":
        unit = root / "control/octomate.service"
        contents = unit.read_text()
        assert 'ExecStart="' in contents
        assert ' %% $$/app/.venv/bin/octomate" service serve' in contents
        assert "WantedBy=default.target" in contents
        assert "UMask=0077" in contents
        assert unit.stat().st_mode & 0o777 == 0o600
        commands.reset_mock()
        repeat = runner.invoke(
            service_typer, ["init", "--prepare", "--root", str(root)]
        )
        assert repeat.exit_code == 0, repeat.output
        assert commands.call_count == 1
        assert commands.call_args.args[0][-1] == "check"
        assert unit.read_text() == contents


def test_docker_prepares_in_image_without_host_agent_credentials(
    tmp_path: Path, commands: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "container"
    compose_template = Path(__file__).parents[2] / "docker-compose.yml"

    def clone_template(
        arguments: list[str],
        *,
        env: dict[str, str],
        check: bool,
        cwd: Path | None = None,
        stdout: TextIO | None = None,
        stderr: int | None = None,
        input: bytes | None = None,
    ) -> subprocess.CompletedProcess[str]:
        if "clone" in arguments:
            checkout = root / "app"
            checkout.mkdir()
            (checkout / "docker-compose.yml").write_text(compose_template.read_text())
        return subprocess.CompletedProcess(arguments, 0, "")

    commands.side_effect = clone_template
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/private/host-login")
    monkeypatch.setenv("CODEX_HOME", "/private/host-codex")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "must-not-copy")
    monkeypatch.setattr(
        init_cli.shutil,
        "which",
        lambda name: None if name == "uv" else f"/tools/{name}",
    )
    result = runner.invoke(
        service_typer,
        [
            "init",
            "--prepare",
            "--target",
            "docker",
            "--root",
            str(root),
            "--yes",
            "--port",
            "8123",
            "--agent",
            "codex",
            "--channel",
            "trunkline",
        ],
    )
    assert result.exit_code == 0, result.output
    compose = yaml.safe_load((root / "compose.yaml").read_text())
    service = compose["services"]["octomate"]
    assert service["build"] == {
        "context": "./app",
        "args": {"OCTOMATE_UID": str(os.getuid()), "OCTOMATE_GID": str(os.getgid())},
    }
    assert service["user"] == f"{os.getuid()}:{os.getgid()}"
    assert "ports" not in service
    assert service["volumes"] == ["./state:/data", "./agent-home:/home/octomate"]
    frontend = compose["services"]["trunkline"]
    assert frontend["build"] == {
        "context": "./app",
        "dockerfile": "trunkline/Dockerfile",
    }
    assert frontend["ports"] == ["127.0.0.1:8123:8080"]
    assert "volumes" not in frontend
    assert "env_file" not in frontend
    assert "napcat" not in compose["services"]
    calls = [call.args[0] for call in commands.call_args_list]
    assert calls[1] == ["/tools/docker", "compose", "build"]
    assert calls[2][:9] == [
        "docker",
        "compose",
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "octomate",
        "python",
        "-m",
    ]
    assert calls[2][-2:] == ["--target", "docker"]
    assert calls[3][-1] == "check"
    for call in commands.call_args_list:
        assert "ANTHROPIC_API_KEY" not in call.kwargs["env"]
        assert "CLAUDE_CONFIG_DIR" not in call.kwargs["env"]
        assert "CODEX_HOME" not in call.kwargs["env"]
    assert not list(root.rglob("*.db"))
    assert (root / "agent-home").stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize(
    ("platform", "target"),
    [("win32", "docker"), ("linux", "launchd"), ("darwin", "systemd")],
)
def test_unsupported_target_fails_before_preparation(
    tmp_path: Path,
    commands: Mock,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    target: str,
) -> None:
    monkeypatch.setattr(init_cli.sys, "platform", platform)
    root = tmp_path / "service"
    result = runner.invoke(
        service_typer, ["init", "--prepare", "--target", target, "--root", str(root)]
    )
    assert result.exit_code != 0
    assert not root.exists()
    commands.assert_not_called()


def test_systemd_escapes_environment_specifiers(tmp_path: Path) -> None:
    (tmp_path / "control").mkdir()
    installation = Installation(
        tmp_path,
        {"PATH": '/tools/100%/"bin"\\extra', "HOME": str(tmp_path)},
        DeploymentTarget.systemd,
    )
    installation.write_definition(8000)
    contents = installation.draft.read_text()
    assert "KillMode=mixed" in contents.splitlines()
    assert r'Environment="PATH=/tools/100%%/\"bin\"\\extra"' in contents


@pytest.fixture
def commands(monkeypatch: pytest.MonkeyPatch) -> Mock:
    run = Mock(return_value=subprocess.CompletedProcess([], 0, ""))
    monkeypatch.setattr(init_cli.subprocess, "run", run)
    monkeypatch.setattr(
        init_cli.subprocess,
        "check_output",
        Mock(side_effect=AssertionError("unexpected Git read")),
    )
    monkeypatch.setattr(init_cli.sys, "platform", "darwin")
    monkeypatch.setattr(init_cli.shutil, "which", lambda name: f"/tools/{name}")
    monkeypatch.setattr(
        service_cli,
        "latest_server_release",
        Mock(
            return_value=Release(
                tag_name="octomate-v1.2.3", draft=False, prerelease=False
            )
        ),
    )
    monkeypatch.setattr(
        init_cli,
        "console",
        Console(stderr=True, width=240, highlight=False, markup=False),
    )
    return run


def test_abort_leaves_installation_directory_absent(
    tmp_path: Path, commands: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wizard, "select_tentacles", Mock(return_value=["claude"]))
    root = tmp_path / "service"
    result = runner.invoke(
        service_typer,
        [
            "init",
            "--prepare",
            "--root",
            str(root),
            "--port",
            "8123",
            "--agent",
            "claude",
            "--channel",
            "none",
        ],
        input="\nn\n",
    )
    assert result.exit_code == 1
    assert "Aborted" in result.output
    assert not root.exists()
    commands.assert_not_called()


def test_tentacles_are_selected_together_before_detail_steps(
    tmp_path: Path, commands: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    selections = Mock(return_value=["claude", "codex"])
    monkeypatch.setattr(wizard, "select_tentacles", selections)
    result = runner.invoke(
        service_typer,
        ["init", "--prepare", "--root", str(tmp_path / "service")],
        input="8124\n\n\ny\n",
    )
    assert result.exit_code == 0, result.output
    headings = [
        "1/6 · Installation",
        "2/6 · Network",
        "3/6 · Tentacles",
        "4/6 · Tentacle details",
        "1/2 · Claude Code",
        "2/2 · Codex",
        "5/6 · Review",
        "6/6 · Prepare and validate",
    ]
    positions = [result.output.index(heading) for heading in headings]
    assert positions == sorted(positions)
    selections.assert_called_once_with(None, None)
    assert "Claude Code, Codex" in result.output
    assert "highest stable" in result.output
    preparation = commands.call_args_list[2].args[0]
    assert preparation[4:] == [
        "--port",
        "8124",
        "--agent",
        "claude",
        "--agent",
        "codex",
    ]


def test_unknown_agent_is_refused_before_preparation(
    tmp_path: Path, commands: Mock
) -> None:
    result = runner.invoke(
        service_typer,
        [
            "init",
            "--prepare",
            "--root",
            str(tmp_path / "service"),
            "--port",
            "8123",
            "--agent",
            "unknown",
            "--channel",
            "none",
            "--yes",
        ],
    )
    assert result.exit_code == 2
    assert "supported --agent" in unstyle(result.output)
    assert not (tmp_path / "service").exists()
    commands.assert_not_called()


@pytest.mark.parametrize("missing", ["root", "port", "agent", "console"])
def test_yes_requires_explicit_settings(
    tmp_path: Path, commands: Mock, missing: str
) -> None:
    root = tmp_path / "service"
    arguments = ["init", "--prepare", "--yes"]
    if missing != "root":
        arguments += ["--root", str(root)]
    if missing != "port":
        arguments += ["--port", "8123"]
    if missing != "agent":
        arguments += ["--agent", "claude"]
    if missing != "console":
        arguments += ["--channel", "none"]
    result = runner.invoke(service_typer, arguments)
    assert result.exit_code == 2
    assert "--yes requires" in unstyle(result.output)
    assert not root.exists()
    commands.assert_not_called()


@pytest.mark.parametrize("symlink", [True, False])
def test_prepare_refuses_occupied_or_symlink_roots(
    tmp_path: Path, commands: Mock, symlink: bool
) -> None:
    root = tmp_path / "service"
    occupied = tmp_path / "existing" if symlink else root
    occupied.mkdir()
    existing = occupied / ".env"
    existing.write_text("existing credentials")
    if symlink:
        root.symlink_to(occupied, target_is_directory=True)
    result = runner.invoke(
        service_typer,
        [
            "init",
            "--prepare",
            "--root",
            str(root),
            "--yes",
            "--port",
            "8123",
            "--agent",
            "claude",
            "--channel",
            "none",
        ],
    )
    assert result.exit_code == 2
    assert existing.read_text() == "existing credentials"
    assert list(occupied.iterdir()) == [existing]
    commands.assert_not_called()


def test_prepared_draft_keeps_desktop_identity_without_token_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commands: Mock
) -> None:
    root = tmp_path / "service"
    claude_home = tmp_path / "desktop-claude"
    claude_home.mkdir()
    settings = claude_home / "settings.json"
    settings.write_text('{"enabledPlugins":{"example":true}}')
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "do-not-copy-token")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "do-not-copy-key")
    monkeypatch.setenv("OCTOMATE__AUTH__API_KEY_SALT", "do-not-copy-salt")
    result = runner.invoke(
        service_typer,
        [
            "init",
            "--prepare",
            "--root",
            str(root),
            "--yes",
            "--port",
            "8123",
            "--agent",
            "claude",
            "--channel",
            "trunkline",
        ],
    )
    assert result.exit_code == 0, result.output
    draft = root / "control/io.octomate.server.plist"
    payload = plistlib.loads(draft.read_bytes())
    service = PlistService.model_validate(payload)
    account = pwd.getpwuid(os.getuid())
    assert "UserName" not in payload
    assert service.session_type == "Aqua"
    assert service.domain == f"gui/{os.getuid()}"
    assert service.environment == {
        "HOME": account.pw_dir,
        "USER": account.pw_name,
        "LOGNAME": account.pw_name,
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "OCTOMATE_HOME": str(root / "config"),
        "OCTOMATE_DB_URL": f"sqlite+aiosqlite:///{root / 'octomate.db'}",
        "CLAUDE_CONFIG_DIR": str(claude_home),
        **(
            {"CODEX_HOME": str(Path(os.environ["CODEX_HOME"]).expanduser().resolve())}
            if "CODEX_HOME" in os.environ
            else {}
        ),
        **{
            key: os.environ[key]
            for key in (
                "HTTPS_PROXY",
                "HTTP_PROXY",
                "ALL_PROXY",
                "NO_PROXY",
                "SSL_CERT_FILE",
                "SSL_CERT_DIR",
                "REQUESTS_CA_BUNDLE",
            )
            if key in os.environ
        },
    }
    assert service.arguments == [
        str(root / "app/.venv/bin/octomate"),
        "service",
        "serve",
    ]
    assert service.directory == root
    assert service.stdout == root / "logs/stdout.log"
    assert service.stderr == root / "logs/stderr.log"
    assert draft.stat().st_mode & 0o777 == 0o600
    assert root.stat().st_mode & 0o777 == 0o700
    assert settings.read_text() == '{"enabledPlugins":{"example":true}}'
    assert not (root / "octomate.db").exists()
    assert (
        "Database and account creation; service installation and startup."
        in result.output
    )
    calls = [call.args[0] for call in commands.call_args_list]
    assert calls == [
        [
            "/tools/git",
            "clone",
            "--depth",
            "1",
            "--branch",
            "octomate-v1.2.3",
            "https://github.com/kalynnka/octomate.git",
            str(root / "app"),
        ],
        [
            "/tools/uv",
            "sync",
            "--locked",
            "--no-default-groups",
            "--project",
            str(root / "app"),
        ],
        [
            str(root / "app/.venv/bin/python"),
            "-m",
            "octomate_cli.deployment",
            "prepare",
            "--port",
            "8123",
            "--agent",
            "claude",
            "--channel",
            "trunkline",
        ],
        [str(root / "app/.venv/bin/python"), "-m", "octomate_cli.deployment", "check"],
    ]
    for call in commands.call_args_list:
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in call.kwargs["env"]
        assert "ANTHROPIC_API_KEY" not in call.kwargs["env"]
        assert "OCTOMATE__AUTH__API_KEY_SALT" not in call.kwargs["env"]


def test_repeat_only_validates_and_preserves_credentials_and_draft(
    tmp_path: Path, commands: Mock
) -> None:
    root = tmp_path / "service"
    first = runner.invoke(
        service_typer,
        [
            "init",
            "--prepare",
            "--root",
            str(root),
            "--yes",
            "--port",
            "8123",
            "--agent",
            "claude",
            "--channel",
            "none",
        ],
    )
    assert first.exit_code == 0, first.output
    secret = root / ".env"
    secret.write_text("OCTOMATE__AUTH__API_KEY_SALT=preserve-this-secret")
    draft = root / "control/io.octomate.server.plist"
    before = draft.read_bytes()
    commands.reset_mock()
    result = runner.invoke(
        service_typer, ["init", "--prepare", "--root", str(root), "--yes"]
    )
    assert result.exit_code == 0, result.output
    assert secret.read_text() == "OCTOMATE__AUTH__API_KEY_SALT=preserve-this-secret"
    assert draft.read_bytes() == before
    assert "files and credentials are unchanged" in result.output
    assert [call.args[0] for call in commands.call_args_list] == [
        [str(root / "app/.venv/bin/python"), "-m", "octomate_cli.deployment", "check"]
    ]


def test_failed_preparation_reports_that_service_was_not_activated(
    tmp_path: Path, commands: Mock
) -> None:
    commands.side_effect = subprocess.CalledProcessError(1, ["git", "clone"])
    root = tmp_path / "service"
    result = runner.invoke(
        service_typer,
        [
            "init",
            "--prepare",
            "--root",
            str(root),
            "--yes",
            "--port",
            "8123",
            "--agent",
            "claude",
            "--channel",
            "none",
        ],
    )
    assert result.exit_code == 1
    assert "No service was activated" in result.output
    assert "incomplete preparation files" in " ".join(result.output.split())
    assert not (root / "control/io.octomate.server.plist").exists()
    assert not (root / "octomate.db").exists()
    assert commands.call_count == 1


def test_working_tree_snapshot_includes_edits_and_untracked_files_but_not_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commands: Mock
) -> None:
    source = tmp_path / "source"
    checkout = tmp_path / "checkout"
    source.mkdir()
    checkout.mkdir()
    (source / "tracked.py").write_text("uncommitted edit")
    (source / "new.py").write_text("new untracked source")
    (source / ".env").write_text("ignored secrets")
    (checkout / "tracked.py").write_text("committed version")
    (checkout / "deleted.py").write_text("removed in the working tree")
    git_read = Mock(side_effect=[b"tracked.py\0new.py\0", b"deleted.py\0"])
    monkeypatch.setattr(init_cli.subprocess, "check_output", git_read)
    init_cli.copy_working_tree(source, checkout, "/tools/git")
    assert (checkout / "tracked.py").read_text() == "uncommitted edit"
    assert (checkout / "new.py").read_text() == "new untracked source"
    assert not (checkout / ".env").exists()
    assert not (checkout / "deleted.py").exists()
    assert "--exclude-standard" in git_read.call_args_list[0].args[0]
    assert "--others" in git_read.call_args_list[0].args[0]
    commands.assert_not_called()


def test_working_tree_snapshot_refuses_symlinks_to_desktop_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commands: Mock
) -> None:
    source = tmp_path / "source"
    checkout = tmp_path / "checkout"
    source.mkdir()
    checkout.mkdir()
    secret = tmp_path / "desktop-secret"
    secret.write_text("keep out of the installation")
    (source / "linked").symlink_to(secret)
    monkeypatch.setattr(
        init_cli.subprocess, "check_output", Mock(side_effect=[b"linked\0", b""])
    )
    with pytest.raises(ValueError, match="inside the checkout"):
        init_cli.copy_working_tree(source, checkout, "/tools/git")
    assert list(checkout.iterdir()) == []
    assert secret.read_text() == "keep out of the installation"
    commands.assert_not_called()


@pytest.mark.parametrize("parent_symlink", [True, False])
def test_working_tree_snapshot_refuses_clone_symlinks_outside_checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commands: Mock,
    parent_symlink: bool,
) -> None:
    source = tmp_path / "source"
    checkout = tmp_path / "checkout"
    desktop = tmp_path / "desktop"
    source.mkdir()
    checkout.mkdir()
    desktop.mkdir()
    secret = desktop / "file.py"
    secret.write_text("desktop content")
    name = "nested/file.py" if parent_symlink else "file.py"
    origin = source / name
    origin.parent.mkdir(exist_ok=True)
    origin.write_text("working tree replacement")
    if parent_symlink:
        (checkout / "nested").symlink_to(desktop, target_is_directory=True)
    else:
        (checkout / "file.py").symlink_to(secret)
    monkeypatch.setattr(
        init_cli.subprocess,
        "check_output",
        Mock(side_effect=[name.encode() + b"\0", b""]),
    )
    with pytest.raises(ValueError, match="inside the checkout"):
        init_cli.copy_working_tree(source, checkout, "/tools/git")
    assert secret.read_text() == "desktop content"
    commands.assert_not_called()


def test_checkbox_keyboard_selects_multiple_agents() -> None:

    with (
        create_pipe_input() as keys,
        create_app_session(input=keys, output=DummyOutput()),
    ):
        keys.send_text(" \x1b[B \x1b[B \r")
        assert wizard.select_tentacles(None, None) == [
            "claude",
            "codex",
            "deepseek",
            "trunkline",
        ]


def test_checkbox_requires_an_agent_but_channels_are_optional() -> None:
    with (
        create_pipe_input() as keys,
        create_app_session(input=keys, output=DummyOutput()),
    ):
        keys.send_text("\r " + "\x1b[B" * 5 + " \r")
        assert wizard.select_tentacles(None, None) == ["claude"]


def test_checkbox_cancellation_aborts() -> None:

    with (
        create_pipe_input() as keys,
        create_app_session(input=keys, output=DummyOutput()),
    ):
        keys.send_text("\x03")
        with pytest.raises(typer.Abort):
            wizard.select_tentacles(None, None)


def test_channel_templates_do_not_read_credentials(
    tmp_path: Path, commands: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:

    credentials = {
        "SLACK__APP_ID": "A123",
        "SLACK__BOT_TOKEN": "test-slack-bot-secret",
        "SLACK__APP_TOKEN": "test-slack-app-secret",
        "LARK__APP_ID": "cli_123",
        "LARK__APP_SECRET": "test-lark-secret",
        "DISCORD__BOT_TOKEN": "test-discord-secret",
    }
    for key, value in credentials.items():
        monkeypatch.setenv(f"OCTOMATE__TENTACLES__{key}", value)
    root = tmp_path / "service"
    result = runner.invoke(
        service_typer,
        [
            "init",
            "--prepare",
            "--root",
            str(root),
            "--port",
            "8123",
            "--agent",
            "claude",
            "--yes",
            "--channel",
            "slack",
            "--channel",
            "lark",
            "--channel",
            "discord",
            "--channel",
            "trunkline",
        ],
    )
    assert result.exit_code == 0, result.output
    preparation = commands.call_args_list[2]
    assert preparation.args[0][8:] == [
        "--channel",
        "slack",
        "--channel",
        "lark",
        "--channel",
        "discord",
        "--channel",
        "trunkline",
    ]
    assert preparation.kwargs["input"] is None
    assert "CONFIGURATION.md" in result.output
    for value in credentials.values():
        assert value not in result.output
        assert value not in (root / "control/io.octomate.server.plist").read_text()
        assert value not in (root / "logs/prepare.log").read_text()
        for call in commands.call_args_list:
            assert value not in str(call.args)
            assert value not in str(call.kwargs.get("env"))


@pytest.mark.parametrize("channel", ["napcat", "unknown", "none,slack"])
def test_unsupported_channel_refused_before_preparation(
    tmp_path: Path, commands: Mock, channel: str
) -> None:
    root = tmp_path / "service"
    result = runner.invoke(
        service_typer,
        [
            "init",
            "--prepare",
            "--root",
            str(root),
            "--port",
            "8123",
            "--agent",
            "claude",
            "--yes",
            *(
                argument
                for name in channel.split(",")
                for argument in ("--channel", name)
            ),
        ],
    )
    assert result.exit_code == 2
    assert "Supported --channel" in unstyle(result.output)
    assert not root.exists()
    commands.assert_not_called()


def test_yes_prepares_channel_template_without_credentials(
    tmp_path: Path, commands: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OCTOMATE__TENTACLES__DISCORD__BOT_TOKEN", raising=False)
    root = tmp_path / "service"
    result = runner.invoke(
        service_typer,
        [
            "init",
            "--prepare",
            "--root",
            str(root),
            "--port",
            "8123",
            "--agent",
            "claude",
            "--channel",
            "discord",
            "--yes",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "Bot token" not in result.output
    assert "CONFIGURATION.md" in result.output
    assert commands.call_args_list[2].args[0][-2:] == ["--channel", "discord"]


@pytest.mark.parametrize("confirm", [True, False])
def test_wizard_collects_mcp_before_review_and_only_prepares_after_confirmation(
    tmp_path: Path, commands: Mock, monkeypatch: pytest.MonkeyPatch, confirm: bool
) -> None:
    root = tmp_path / "service"
    monkeypatch.setattr(
        wizard, "select_tentacles", Mock(return_value=["codex", "github"])
    )
    result = runner.invoke(
        service_typer,
        [
            "init",
            "--prepare",
            "--root",
            str(root),
            "--port",
            "8123",
            "--agent",
            "codex",
            "--channel",
            "none",
        ],
        input="github_work\ntest-client\ny\n\n" + ("y\n" if confirm else "n\n"),
    )
    assert result.exit_code == (0 if confirm else 1), result.output
    assert "GitHub (github_work, read-only)" in result.output
    assert "device and browser authorization" in result.output
    assert "OCTOMATE__TENTACLES__GITHUB_WORK__CLIENT_SECRET" in result.output
    assert "workflow" in result.output
    assert "authorize their own accounts later" in result.output
    if not confirm:
        assert not root.exists()
        commands.assert_not_called()
        return
    preparation = commands.call_args_list[2]
    assert preparation.args[0][-1] == "--mcp-presets"
    mcps = TypeAdapter(list[McpPreset]).validate_json(preparation.kwargs["input"])
    assert mcps == [
        McpPreset(
            provider="github",
            name="github_work",
            client_id="test-client",
            read_only=True,
        )
    ]
    assert "test-client" not in str(preparation.args)
    assert "test-client" not in str(preparation.kwargs["env"])
    assert not (root / "octomate.db").exists()


def test_wizard_rejects_empty_mcp_client_id_before_preparation(
    tmp_path: Path, commands: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "service"
    monkeypatch.setattr(
        wizard, "select_tentacles", Mock(return_value=["codex", "github"])
    )
    result = runner.invoke(
        service_typer,
        [
            "init",
            "--prepare",
            "--root",
            str(root),
            "--port",
            "8123",
            "--agent",
            "codex",
            "--channel",
            "none",
        ],
        input="github_work\n \n",
    )
    assert result.exit_code == 2, result.output
    assert "must not be empty" in unstyle(result.output)
    assert not root.exists()
    commands.assert_not_called()


def test_checkbox_selects_github_alongside_an_agent() -> None:
    with (
        create_pipe_input() as keys,
        create_app_session(input=keys, output=DummyOutput()),
    ):
        keys.send_text("\x1b[B" * 9 + " \r")
        assert wizard.select_tentacles(["codex"], []) == ["codex", "github"]


def test_selection_shows_each_tentacle_with_its_capabilities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkbox = Mock(
        return_value=Mock(ask=Mock(return_value=["codex", "slack", "github"]))
    )
    monkeypatch.setattr(wizard.questionary, "checkbox", checkbox)
    assert wizard.select_tentacles(None, None) == ["codex", "slack", "github"]
    assert [
        choice.value
        for choice in checkbox.call_args.kwargs["choices"]
        if choice.checked
    ] == ["trunkline"]
    assert [choice.title for choice in checkbox.call_args.kwargs["choices"]] == [
        "Claude Code [Agent]",
        "Codex [Agent]",
        "DSH (experimental) [Agent]",
        "ACP provider [Agent]",
        "Inkling [Agent]",
        "Trunkline [Web] [Channel]",
        "Slack [Channel · MCP]",
        "Lark [Channel]",
        "Discord [Channel]",
        "GitHub [MCP]",
    ]


def test_selection_without_agent_does_not_start_details(
    tmp_path: Path, commands: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wizard, "select_tentacles", Mock(return_value=["github"]))
    root = tmp_path / "service"
    result = runner.invoke(
        service_typer, ["init", "--prepare", "--root", str(root), "--port", "8123"]
    )
    assert result.exit_code == 2, result.output
    assert "Select at least one agent tentacle" in unstyle(result.output)
    assert "GitHub OAuth application client ID" not in result.output
    assert not root.exists()
    commands.assert_not_called()


@pytest.mark.parametrize("interactive", [False, True])
def test_mixed_habitats_compose_setup_and_only_selected_credentials(
    tmp_path: Path,
    commands: Mock,
    monkeypatch: pytest.MonkeyPatch,
    interactive: bool,
) -> None:
    agents = ["claude", "codex", "deepseek"]
    monkeypatch.setattr(wizard, "select_tentacles", Mock(return_value=agents))
    setup = Mock()
    credentials = Mock()
    monkeypatch.setattr(init_cli, "setup_habitat", setup)
    monkeypatch.setattr(init_cli, "setup_credentials", credentials)
    image = "image@sha256:" + "a" * 64
    result = runner.invoke(
        service_typer,
        [
            "init",
            "--prepare",
            "--root",
            str(tmp_path / "service"),
            "--port",
            "8123",
            "--channel",
            "none",
            *(argument for name in agents for argument in ("--agent", name)),
            *(
                []
                if interactive
                else [
                    "--yes",
                    "--habitat",
                    "sbx",
                    "--agent-habitat",
                    "claude=srt",
                    "--sandbox-image",
                    image,
                ]
            ),
        ],
        input=f"srt\nsbx\nsbx\n{image}\ny\n" if interactive else "",
    )
    assert result.exit_code == 0, result.output
    assert setup.call_args_list == [
        mock_call("srt", check=not interactive),
        mock_call("sbx", check=not interactive),
    ]
    assert credentials.call_args_list == [
        mock_call("sbx", service="openai", check=not interactive),
        mock_call("sbx", service="deepseek", check=not interactive),
    ]
    arguments = commands.call_args_list[2].args[0]
    assert [
        arguments[i + 1]
        for i, value in enumerate(arguments)
        if value == "--agent-habitat"
    ] == [
        "claude=srt",
        "codex=sbx",
        "deepseek=sbx",
    ]
