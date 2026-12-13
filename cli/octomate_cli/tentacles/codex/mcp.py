"""Install and manage the codex tentacle's MCP configuration."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Annotated

import tomlkit
import typer
from octomate_protocol.gateway import (
    GatewayTool,
    gateway_tool,
)
from tomlkit.container import OutOfOrderTableProxy
from tomlkit.items import Table

from octomate_cli.config import CLISettings
from octomate_cli.tentacles.mcp import (
    CLIENT_HEADER,
    OCTOMATE_SERVER_KEY,
    OAuthOption,
    octomate_secret,
    octomate_url,
)

TomlTable = Table | OutOfOrderTableProxy

mcp_typer = typer.Typer(
    help="Manage the Octomate MCP entry for native Codex sessions.",
    no_args_is_help=True,
)


McpConfigOption = Annotated[
    Path | None,
    typer.Option(
        "--config-file",
        help="Explicit config.toml path; defaults to ~/.codex/config.toml.",
    ),
]


def mcp_config_file(path: Path | None) -> Path:
    return path if path is not None else Path.home() / ".codex" / "config.toml"


def load_toml(path: Path) -> tomlkit.TOMLDocument:
    """The whole document, comments and all — tomlkit's round-trip is what keeps
    the operator's file theirs."""
    return tomlkit.parse(path.read_text()) if path.exists() else tomlkit.document()


@mcp_typer.command("install")
def mcp_install(
    url: Annotated[
        str | None,
        typer.Option(
            help="Octomate's base URL (http://host:port) to write; defaults to "
            f"${CLISettings.env('url')}, then cli.toml."
        ),
    ] = None,
    config_file: McpConfigOption = None,
    oauth: OAuthOption = None,
) -> None:
    """Install native codex MCP access, preserving other entries.

    mcp_auth in cli.toml selects native OAuth login or an embedded API key.
    --oauth/--api-key overrides it for this installation.
    """
    target = octomate_url(url)
    secret = octomate_secret(oauth)
    path = mcp_config_file(config_file)
    if secret is None and path.resolve() != mcp_config_file(None).resolve():
        raise typer.BadParameter(
            "Codex OAuth login reads its native configuration. "
            "Install without a custom --config-file."
        )
    document = load_toml(path)
    servers = document.get("mcp_servers")
    if servers is None:
        servers = tomlkit.table(is_super_table=True)
        document["mcp_servers"] = servers
    if not isinstance(servers, TomlTable):
        raise typer.BadParameter(f"{path} has a non-table 'mcp_servers' section")
    entry = tomlkit.table()
    entry["url"] = target
    headers = tomlkit.inline_table()
    if secret is None:
        entry["scopes"] = ["mcp"]
    else:
        headers["Authorization"] = f"Bearer {secret}"
    headers[CLIENT_HEADER] = "codex"
    entry["http_headers"] = headers
    entry["tools"] = {gateway_tool(GatewayTool.TELEPORT): {"approval_mode": "prompt"}}
    # Replacing a split entry in place can drop siblings in its later fragments.
    if isinstance(servers.get(OCTOMATE_SERVER_KEY), OutOfOrderTableProxy):
        del servers[OCTOMATE_SERVER_KEY]
    document["mcp_servers"][OCTOMATE_SERVER_KEY] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(tomlkit.dumps(document))
    typer.echo(f"Installed the Octomate MCP entry → {target}")
    typer.echo(f"  file:   {path}")
    typer.echo("  client: codex")
    if secret is None:
        typer.echo("  auth:   OAuth — credentials managed by codex")
        try:
            result = subprocess.run(
                ["codex", "mcp", "login", OCTOMATE_SERVER_KEY], check=False
            )
        except OSError as error:
            raise typer.BadParameter(
                f"Entry installed, but Codex login could not start: {error}"
            ) from None
        if result.returncode:
            raise typer.Exit(result.returncode)
    else:
        typer.echo(
            "  auth:   embedded — the file holds the literal credential; rotation "
            "means re-running install"
        )


@mcp_typer.command("uninstall")
def mcp_uninstall(config_file: McpConfigOption = None) -> None:
    """Remove the Octomate MCP entry, leaving the operator's comments and every
    other server."""
    path = mcp_config_file(config_file)
    document = load_toml(path)
    servers = document.get("mcp_servers")
    if not isinstance(servers, TomlTable) or OCTOMATE_SERVER_KEY not in servers:
        typer.echo(f"No Octomate MCP entry in {path}")
        raise typer.Exit()
    del servers[OCTOMATE_SERVER_KEY]
    if len(servers) == 0:
        del document["mcp_servers"]
    path.write_text(tomlkit.dumps(document))
    typer.echo(f"Removed the Octomate MCP entry from {path}")


@mcp_typer.command("show")
def mcp_show(config_file: McpConfigOption = None) -> None:
    """Show the Octomate MCP entry, credential masked."""
    path = mcp_config_file(config_file)
    servers = load_toml(path).get("mcp_servers")
    entry = servers.get(OCTOMATE_SERVER_KEY) if isinstance(servers, TomlTable) else None
    if not isinstance(entry, TomlTable):
        typer.echo(f"No Octomate MCP entry in {path}")
        raise typer.Exit()
    headers = entry.get("http_headers")
    client = headers.get(CLIENT_HEADER) if isinstance(headers, dict) else None
    typer.echo(f"Octomate MCP entry in {path}:")
    typer.echo(f"  url:    {entry.get('url')}")
    typer.echo(f"  client: {client}")
    embedded = isinstance(headers, dict) and "Authorization" in headers
    typer.echo(
        "  auth:   Bearer ***" if embedded else "  auth:   OAuth (harness-managed)"
    )
