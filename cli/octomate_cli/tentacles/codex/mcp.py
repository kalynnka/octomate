"""Install and manage the codex tentacle's MCP configuration."""

from __future__ import annotations

import subprocess
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated

import tomlkit
import typer
from octomate_protocol.gateway import (
    GatewayTool,
    gateway_tool,
)
from tomlkit.container import Container, OutOfOrderTableProxy
from tomlkit.items import AoT, Comment, InlineTable, Table

from octomate_cli.config import CLISettings
from octomate_cli.tentacles.mcp import (
    CLIENT_HEADER,
    OCTOMATE_SERVER_KEY,
    OAuthOption,
    octomate_secret,
    octomate_url,
)

TomlTable = Table | InlineTable | OutOfOrderTableProxy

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


def comments_and_headers(container: Container) -> Iterator[Comment | Table]:
    """Walk the physical table fragments in file order."""
    for _, item in container.body:
        if isinstance(item, Comment):
            yield item
        elif isinstance(item, Table):
            if not item.is_super_table():
                yield item
            yield from comments_and_headers(item.value)
        elif isinstance(item, AoT):
            yield from item


def update_mcp_entry(
    document: tomlkit.TOMLDocument, entry: Table | InlineTable | None
) -> None:
    before = list(comments_and_headers(document))
    servers = document["mcp_servers"]
    # Replacing a split entry in place can drop siblings in its later fragments.
    if entry is None or isinstance(
        servers.get(OCTOMATE_SERVER_KEY), OutOfOrderTableProxy
    ):
        del servers[OCTOMATE_SERVER_KEY]
    if entry is not None:
        document["mcp_servers"][OCTOMATE_SERVER_KEY] = entry
    elif not servers:
        del document["mcp_servers"]

    # tomlkit attaches standalone comments to the preceding table. Move only
    # those lost in the edit to the next surviving header, or the end of file.
    surviving = {id(item) for item in comments_and_headers(document)}
    pending: list[Comment] = []
    for item in before:
        if isinstance(item, Comment) and id(item) not in surviving:
            pending.append(item)
        elif pending and isinstance(item, Table) and id(item) in surviving:
            item.trivia.indent = (
                "".join(c.as_string() for c in pending) + item.trivia.indent
            )
            pending.clear()
    for comment in pending:
        document.add(comment)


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
    previous = servers.get(OCTOMATE_SERVER_KEY)
    inline = isinstance(servers, InlineTable) or isinstance(previous, InlineTable)
    entry = tomlkit.inline_table() if inline else tomlkit.table()
    entry["url"] = target
    headers = tomlkit.inline_table()
    if secret is None:
        entry["scopes"] = ["mcp"]
    else:
        headers["Authorization"] = f"Bearer {secret}"
    headers[CLIENT_HEADER] = "codex"
    entry["http_headers"] = headers
    entry["tools"] = {gateway_tool(GatewayTool.TELEPORT): {"approval_mode": "prompt"}}
    update_mcp_entry(document, entry)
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
    update_mcp_entry(document, None)
    path.write_text(tomlkit.dumps(document))
    typer.echo(f"Removed the Octomate MCP entry from {path}")


@mcp_typer.command("show")
def mcp_show(config_file: McpConfigOption = None) -> None:
    """Show the Octomate MCP entry, credential masked."""
    path = mcp_config_file(config_file)
    document = tomllib.loads(path.read_text()) if path.exists() else {}
    servers = document.get("mcp_servers")
    entry = servers.get(OCTOMATE_SERVER_KEY) if isinstance(servers, dict) else None
    if not isinstance(entry, dict):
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
