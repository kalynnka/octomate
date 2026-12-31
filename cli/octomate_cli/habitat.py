"""Prepare a habitat backend independently of agent credentials."""

import os
import platform
import shutil
import subprocess
import tarfile
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal

import typer
from rich.console import Console
from rich.prompt import Confirm

from octomate_cli import sbx, srt
from octomate_cli.ssh import ssh_config, ssh_proxy

console = Console(stderr=True)
habitat_typer = typer.Typer(help="Prepare the service account's agent habitats.")
habitat_typer.command("ssh-config")(ssh_config)
habitat_typer.command("ssh-proxy")(ssh_proxy)


class HabitatProvider(StrEnum):
    native = "native"
    srt = "srt"
    sbx = "sbx"


def parse_agent_habitats(
    agents: list[str], assignments: list[str]
) -> dict[str, HabitatProvider]:
    """Parse unique backend assignments to selected agents."""
    selections: dict[str, HabitatProvider] = {}
    for assignment in assignments:
        agent, separator, backend = assignment.partition("=")
        if not separator or agent not in agents:
            raise typer.BadParameter(
                "--agent-habitat requires a selected AGENT=PROVIDER."
            )
        if agent in selections:
            raise typer.BadParameter(f"Choose the habitat for {agent} only once.")
        try:
            selections[agent] = HabitatProvider(backend)
        except ValueError as error:
            raise typer.BadParameter("Habitat must be native, srt or sbx.") from error
    return selections


@habitat_typer.command()
def setup(
    backend: Annotated[
        Literal["sbx", "srt"], typer.Argument(help="Habitat backend to set up.")
    ],
    check: Annotated[
        bool,
        typer.Option("--check", help="Verify host setup without prompts or changes."),
    ] = False,
    reh_dir: Annotated[
        Path | None, typer.Option(help="VSCodium REH installation directory for SRT.")
    ] = None,
    install: Annotated[
        bool,
        typer.Option(
            "--install",
            help="Install missing SRT and VSCodium REH dependencies on macOS.",
        ),
    ] = False,
) -> None:
    """Prepare SRT or check sbx host access independently of credentials."""
    if install and (check or backend != "srt"):
        raise typer.BadParameter("Use --install only with SRT, without --check.")
    if backend == "srt":
        if platform.system() != "Darwin":
            raise typer.BadParameter(
                "Octomate's SRT habitat is currently qualified for macOS only."
            )
        executable = shutil.which("srt") or shutil.which(
            "srt", path=str(Path.home() / ".local/bin")
        )
        reh_dir = reh_dir or srt.discover_reh_dir()
        if install:
            reh_dir = (
                reh_dir or Path.home() / ".local/share/octomate/reh" / srt.REH_VERSION
            )
            try:
                srt.install(reh_dir.expanduser().resolve(), executable)
            except (OSError, tarfile.TarError, subprocess.CalledProcessError) as error:
                raise typer.BadParameter(f"SRT installation failed: {error}") from error
            executable = executable or shutil.which(
                "srt", path=str(Path.home() / ".local/bin")
            )
        if executable is None:
            raise typer.BadParameter(
                "Missing SRT. Run octomate habitat setup srt --install."
            )
        if reh_dir is None:
            raise typer.BadParameter(
                "Missing VSCodium REH. Specify --reh-dir or use --install."
            )
        node = reh_dir.expanduser().resolve() / "node"
        if not node.is_file() or not os.access(node, os.X_OK):
            raise typer.BadParameter(
                f"Expected an executable Node.js runtime at {node}"
            )
        sdk = Path(executable).resolve().with_name("index.js")
        if not sdk.is_file():
            raise typer.BadParameter(
                "srt must resolve to the @anthropic-ai/sandbox-runtime npm entry point."
            )
        result = subprocess.run(
            [
                node,
                str(Path(__file__).with_name("srt.mjs")),
                sdk.as_uri(),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            raise typer.BadParameter(
                f"SRT dependency check failed: {result.stderr.strip()}"
            )
        if result.stderr.strip():
            console.print(result.stderr.strip(), markup=False)
        console.print(
            "SRT dependencies checked. Runtime isolation is checked when a habitat starts."
        )
        return
    if reh_dir is not None:
        raise typer.BadParameter("--reh-dir applies only to SRT.")
    executable = sbx.executable()
    console.print(f"sbx host setup for {Path.home()}")
    if not check and Confirm.ask(
        "Sign in to Docker with sbx now?", default=False, console=console
    ):
        sbx.run_sbx(executable, "login")
    sbx.run_sbx(executable, "ls", "--quiet", capture=True)
    forwarding = sbx.run_sbx(
        executable, "settings", "get", "ssh.agentForwardingEnabled", capture=True
    )
    if forwarding.strip() != "false":
        raise typer.BadParameter(
            "Octomate requires SSH agent forwarding off because it would let "
            "processes in users' habitats authenticate with SSH identities loaded "
            "in the host service account's agent. Those identities must not be "
            "shared across habitat users. Run "
            "`sbx settings set ssh.agentForwardingEnabled false`, then "
            "`sbx daemon restart` before setup."
        )
    console.print(
        "sbx host setup is ready. Provider credentials are configured separately."
    )
