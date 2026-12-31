"""Host setup is independent of agent credentials."""

import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
import typer
import yaml
from octomate_cli import habitat, srt
from octomate_cli import sbx as sbx_cli
from octomate_cli.habitat import HabitatProvider
from octomate_cli.installation import DeploymentTarget
from octomate_cli.main import app
from octomate_cli.wizard.agents import AGENTS
from octomate_cli.wizard.habitat import habitat_step
from rich.text import Text
from typer.testing import CliRunner

runner = CliRunner()


@pytest.fixture
def sbx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sbx_cli.sys, "platform", "darwin")
    monkeypatch.setattr(sbx_cli.os, "getuid", lambda: 501)
    monkeypatch.setattr(sbx_cli.shutil, "which", lambda name: f"/bin/{name}")

    def command(executable: str, *arguments: str, capture: bool = False) -> str:
        if arguments == ("version",):
            return "sbx version v0.51.0 test"
        if arguments[:2] == ("settings", "get"):
            return "false\n"
        return ""

    command_mock = Mock(side_effect=command)
    monkeypatch.setattr(sbx_cli, "run_sbx", command_mock)
    return command_mock


@pytest.mark.parametrize("check", [False, True])
def test_host_setup_needs_no_agent_or_credentials(
    sbx: Mock, tmp_path: Path, check: bool
) -> None:
    result = runner.invoke(
        app,
        ["habitat", "setup", "sbx", *(["--check"] if check else [])],
        input="" if check else "n\n",
    )
    assert result.exit_code == 0, result.output
    assert "Provider credentials are configured separately" in result.output
    calls = [call.args for call in sbx.call_args_list]
    assert ("/bin/sbx", "ls", "--quiet") in calls
    assert ("/bin/sbx", "settings", "get", "ssh.agentForwardingEnabled") in calls
    assert not any("secret" in call for call in calls)
    assert not (tmp_path / ".config/sbx/credentials.yaml").exists()


def test_host_login_ignores_provider_configuration(sbx: Mock, tmp_path: Path) -> None:
    path = tmp_path / ".config/sbx/credentials.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("bindings: []\n")
    result = runner.invoke(app, ["habitat", "setup", "sbx"], input="y\n")
    assert result.exit_code == 0, result.output
    assert ("/bin/sbx", "login") in [call.args for call in sbx.call_args_list]
    assert not any("secret" in call.args for call in sbx.call_args_list)
    assert path.read_text() == "bindings: []\n"


@pytest.mark.parametrize(
    "arguments",
    [
        ["setup", "sbx", "--agent", "codex"],
        ["credentials", "sbx", "--service", "deepseek"],
        ["credentials", "sbx", "--service", "acp"],
        ["credentials", "sbx", "--service", "openai"],
    ],
)
def test_commands_require_their_own_inputs(sbx: Mock, arguments: list[str]) -> None:
    result = runner.invoke(app, ["habitat", *arguments])
    assert result.exit_code == 2
    sbx.assert_not_called()


@pytest.mark.parametrize("agent", list(AGENTS))
def test_sbx_selection_accepts_supported_agents(agent: str) -> None:
    image = "image@sha256:" + "a" * 64
    assert habitat_step(
        [agent],
        HabitatProvider.sbx,
        image,
        interactive=False,
        target=DeploymentTarget.launchd,
    ) == ({agent: HabitatProvider.sbx}, image)


@pytest.mark.parametrize("agent", list(AGENTS))
def test_srt_selection_accepts_supported_agents(agent: str) -> None:
    assert habitat_step(
        [agent],
        HabitatProvider.srt,
        None,
        interactive=False,
        target=DeploymentTarget.launchd,
    ) == ({agent: HabitatProvider.srt}, None)


def test_shipped_kit_has_no_global_credential_bindings() -> None:
    kit = yaml.safe_load(
        (Path(__file__).parents[2] / "octomate/habitat/sbx/spec.yaml").read_text()
    )
    assert all(
        capability["type"] != "com.docker.sandbox/credential@1"
        for capability in kit["capabilities"]
    )


@pytest.mark.parametrize(
    ("agents", "target"),
    [(["unsupported"], DeploymentTarget.launchd), (["codex"], DeploymentTarget.docker)],
)
def test_sbx_selection_rejects_unsupported_runtime(
    agents: list[str], target: DeploymentTarget
) -> None:
    with pytest.raises(typer.BadParameter, match=r"support|host service"):
        habitat_step(
            agents,
            HabitatProvider.sbx,
            "image@sha256:" + "a" * 64,
            interactive=False,
            target=target,
        )


@pytest.mark.parametrize(
    ("assignments", "message"),
    [
        (["claude=unknown"], "native, srt or sbx"),
        (["other=native"], "selected AGENT=PROVIDER"),
        (["claude"], "selected AGENT=PROVIDER"),
        (["claude=srt", "claude=native"], "only once"),
    ],
)
def test_per_agent_habitat_rejects_invalid_assignments(
    assignments: list[str], message: str
) -> None:
    with pytest.raises(typer.BadParameter, match=message):
        habitat_step(
            ["claude", "codex", "deepseek"],
            None,
            None,
            assignments=assignments,
            interactive=False,
            target=DeploymentTarget.launchd,
        )


def test_native_override_does_not_inherit_sbx() -> None:
    image = "image@sha256:" + "a" * 64
    assert habitat_step(
        ["claude", "codex"],
        HabitatProvider.sbx,
        image,
        assignments=["claude=native"],
        interactive=False,
        target=DeploymentTarget.launchd,
    ) == ({"claude": HabitatProvider.native, "codex": HabitatProvider.sbx}, image)


@pytest.mark.parametrize("args", [["srt", "--check"], ["sbx"]])
def test_install_only_applies_to_srt_setup(args: list[str]) -> None:
    result = runner.invoke(app, ["habitat", "setup", *args, "--install"])
    assert result.exit_code == 2
    assert "Use --install only with SRT" in Text.from_ansi(result.output).plain


def test_srt_install_and_recheck_without_global_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/nonexistent")
    monkeypatch.setattr(habitat.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(habitat.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(srt, "discover_reh_dir", lambda: None)
    reh = tmp_path / "Mac's runtime"
    local = tmp_path / ".local"
    entry = local / "bin/srt"
    sdk = local / "bin/index.js"

    def extract(url: str, directory: Path, algorithm: str, digest: str) -> None:
        if algorithm == "sha256":
            assert "vscodium-reh-darwin-arm64" in url
            assert digest == srt.REH_DIGESTS["arm64"]
            (directory / "out").mkdir(parents=True)
            (directory / "out/server-main.js").touch()
            (directory / "node").touch(mode=0o755)
            (directory / "product.json").write_text(
                f'{{"version":"{srt.REH_VERSION}"}}'
            )
        else:
            assert "registry.npmjs.org/npm" in url
            assert digest == srt.NPM_DIGEST

    def run(
        command: list[str | Path], **kwargs: str | bool | dict[str, str]
    ) -> subprocess.CompletedProcess[str]:
        if "install" in command:
            assert command[0] == str(reh / "node")
            assert str(command[1]).endswith("/npm-cli.js")
            assert "--ignore-scripts" in command
            entry.parent.mkdir(parents=True)
            entry.touch(mode=0o755)
            sdk.touch()
        else:
            assert command[-1] == sdk.as_uri()
        return subprocess.CompletedProcess(command, 0, "", "")

    unpack = Mock(side_effect=extract)
    monkeypatch.setattr(srt, "extract_verified", unpack)
    execute = Mock(side_effect=run)
    monkeypatch.setattr(habitat.subprocess, "run", execute)
    args = ["habitat", "setup", "srt", "--install", "--reh-dir", str(reh)]
    for _ in range(2):
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
    assert unpack.call_count == 2
    assert execute.call_count == 3


@pytest.mark.parametrize("missing", ["srt", "reh_dir", "node", "sdk", None])
def test_srt_setup_checks_runtime_installation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing: str | None,
) -> None:
    monkeypatch.setattr(habitat.platform, "system", lambda: "Darwin")
    probe = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(habitat.subprocess, "run", probe)
    entry = tmp_path / "cli.js"
    entry.touch()
    if missing != "node":
        (tmp_path / "node").touch(mode=0o755)
    if missing != "sdk":
        entry.with_name("index.js").touch()
    lookup = Mock(return_value=None if missing == "srt" else str(entry))
    monkeypatch.setattr(habitat.shutil, "which", lookup)
    monkeypatch.setattr(srt, "discover_reh_dir", lambda: None)
    args = ["habitat", "setup", "srt", "--check"]
    if missing != "reh_dir":
        args.extend(["--reh-dir", str(tmp_path)])
    result = runner.invoke(app, args)
    assert lookup.call_args_list[0].args == ("srt",)
    assert result.exit_code == (0 if missing is None else 2), result.output
    if missing is None:
        assert "Runtime isolation is checked when a habitat starts" in result.output
        assert probe.call_args.args[0] == [
            tmp_path.resolve() / "node",
            str(Path(habitat.__file__).with_name("srt.mjs")),
            entry.with_name("index.js").as_uri(),
        ]
    else:
        probe.assert_not_called()


@pytest.mark.parametrize("system", ["Linux", "Windows"])
def test_srt_setup_rejects_unqualified_platform_before_runtime_checks(
    monkeypatch: pytest.MonkeyPatch,
    system: str,
) -> None:
    monkeypatch.setattr(habitat.platform, "system", lambda: system)
    lookup = Mock()
    monkeypatch.setattr(habitat.shutil, "which", lookup)
    result = runner.invoke(app, ["habitat", "setup", "srt", "--check"])
    assert result.exit_code == 2
    assert "macOS only" in result.output
    lookup.assert_not_called()


@pytest.mark.parametrize("returncode", [0, 1])
def test_srt_setup_surfaces_sdk_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
) -> None:
    entry = tmp_path / "cli.js"
    entry.touch()
    (tmp_path / "node").touch(mode=0o755)
    entry.with_name("index.js").touch()
    monkeypatch.setattr(habitat.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(habitat.shutil, "which", lambda name: str(entry))
    monkeypatch.setattr(
        habitat.subprocess,
        "run",
        Mock(
            return_value=subprocess.CompletedProcess(
                [], returncode, "", "runtime diagnostic"
            )
        ),
    )
    result = runner.invoke(
        app, ["habitat", "setup", "srt", "--check", "--reh-dir", str(tmp_path)]
    )
    assert result.exit_code == (2 if returncode else 0)
    assert "runtime diagnostic" in result.output
    assert ("SRT dependency check failed" in result.output) == bool(returncode)
