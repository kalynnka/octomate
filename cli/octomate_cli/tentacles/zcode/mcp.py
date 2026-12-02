"""Manage ZCode's native Octomate MCP entry without replacing other settings."""

from pathlib import Path
from typing import Annotated, Self

import typer
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from octomate_cli.tentacles.mcp import (
    CLIENT_HEADER,
    OCTOMATE_SERVER_KEY,
    OAuthOption,
    octomate_secret,
    octomate_url,
)

mcp_typer = typer.Typer(help="Manage native ZCode MCP access.", no_args_is_help=True)

ConfigOption = Annotated[
    Path | None,
    typer.Option("--config-file", help="Defaults to ~/.zcode/cli/config.json."),
]


class McpConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    servers: dict[str, dict[str, JsonValue]] = Field(default_factory=dict)


class Settings(BaseModel):
    model_config = ConfigDict(extra="allow")

    mcp: McpConfig = Field(default_factory=McpConfig)

    @classmethod
    def read(cls, path: Path) -> Self:
        if not path.exists():
            return cls()
        try:
            return cls.model_validate_json(path.read_bytes())
        except ValidationError:
            raise typer.BadParameter(f"Invalid ZCode settings in {path}") from None

    def write(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.model_dump_json(indent=2, exclude_unset=True) + "\n")
        path.chmod(0o600)


def config_path(path: Path | None) -> Path:
    return path if path is not None else Path.home() / ".zcode/cli/config.json"


@mcp_typer.command("install")
def install(
    url: Annotated[str | None, typer.Option(help="Octomate core base URL.")] = None,
    config_file: ConfigOption = None,
    oauth: OAuthOption = None,
) -> None:
    """Install HTTP access using the shared CLI authentication preference."""
    target = octomate_url(url)
    secret = octomate_secret(oauth)
    path = config_path(config_file)
    settings = Settings.read(path)
    headers: dict[str, JsonValue] = {CLIENT_HEADER: "zcode"}
    entry: dict[str, JsonValue] = {"type": "http", "url": target, "headers": headers}
    if secret is None:
        entry["oauth"] = {"type": "authorization_code", "scope": "mcp"}
    else:
        headers["Authorization"] = f"Bearer {secret}"
    settings.mcp.servers[OCTOMATE_SERVER_KEY] = entry
    settings.mcp.model_fields_set.add("servers")
    settings.model_fields_set.add("mcp")
    settings.write(path)
    typer.echo(f"Installed the Octomate MCP entry in {path}")
    typer.echo(
        "Auth: OAuth — authorize this server in ZCode; ZCode owns its tokens."
        if secret is None
        else "Auth: embedded API key — re-run install after rotating the key."
    )


@mcp_typer.command("uninstall")
def uninstall(config_file: ConfigOption = None) -> None:
    """Remove only the Octomate server entry; retain native credentials and settings."""
    path = config_path(config_file)
    settings = Settings.read(path)
    if OCTOMATE_SERVER_KEY not in settings.mcp.servers:
        typer.echo(f"No Octomate MCP entry in {path}")
        return
    del settings.mcp.servers[OCTOMATE_SERVER_KEY]
    settings.write(path)
    typer.echo(f"Removed the Octomate MCP entry from {path}")


@mcp_typer.command("show")
def show(config_file: ConfigOption = None) -> None:
    """Show attribution and authentication kind without printing credentials."""
    path = config_path(config_file)
    entry = Settings.read(path).mcp.servers.get(OCTOMATE_SERVER_KEY)
    if entry is None:
        typer.echo(f"No Octomate MCP entry in {path}")
        return
    typer.echo(f"Octomate MCP entry in {path}")
    typer.echo(
        "Auth: OAuth (ZCode-managed)" if "oauth" in entry else "Auth: Bearer ***"
    )
