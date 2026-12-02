"""Install only Octomate's read-only extension; authorization remains ZCode's UI.

The generated relay launcher uses this Python installation and the ordinary
Octomate CLI login. It contains no bearer token. Uninstall preserves journals and
other plugins, and never writes ZCode's grant store.
"""

import json
import shutil
import sys
from pathlib import Path
from typing import Annotated

import typer
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from octomate_cli.config import user_config_path
from octomate_cli.tentacles.zcode.mcp import ConfigOption, Settings, config_path

extension_typer = typer.Typer(
    help="Manage the ZCode read-only desktop observer.", no_args_is_help=True
)
PLUGIN_ID = "octomate-observer"


class Plugins(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)
    dirs: list[str] = Field(default_factory=list)
    enabled_plugins: dict[str, bool] = Field(
        default_factory=dict, alias="enabledPlugins"
    )


class ExtensionSettings(Settings):
    plugins: Plugins = Field(default_factory=Plugins)


@extension_typer.command("install")
def install(
    config_file: ConfigOption = None,
    url: Annotated[
        str | None, typer.Option(help="Octomate base URL; otherwise use CLI settings.")
    ] = None,
    agent: Annotated[str, typer.Option(help="Configured ZCode tentacle id.")] = "zcode",
) -> None:
    """Install locally; then enable and grant sessions.read in ZCode Settings → Plugins."""
    path = config_path(config_file)
    settings = ExtensionSettings.read(path)
    root = user_config_path().parent / "zcode-extension"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    manifest = root / ".zcode-plugin"
    manifest.mkdir(exist_ok=True)
    (manifest / "plugin.json").write_text(
        json.dumps(
            {
                "name": PLUGIN_ID,
                "version": "0.1.0",
                "description": "Read-only local session sync to Octomate",
                "extension": {
                    "engines": {"zcode": "^1.2.0"},
                    "main": "extension.mjs",
                    "activationEvents": ["onAvailable"],
                    "grants": ["sessions.read"],
                    "protocols": {"sessions": 1, "rows": 4},
                },
            },
            indent=2,
        )
        + "\n"
    )
    shutil.copyfile(Path(__file__).with_name("extension.mjs"), root / "extension.mjs")
    args = [
        "-c",
        "from octomate_cli.main import app; app()",
        "zcode",
        "observe",
        "--agent",
        agent,
    ]
    if url:
        args.extend(["--url", url])
    (root / "relay.json").write_text(
        json.dumps({"command": sys.executable, "args": args}) + "\n"
    )
    (root / "relay.json").chmod(0o600)
    if str(root) not in settings.plugins.dirs:
        settings.plugins.dirs.append(str(root))
    settings.plugins.enabled_plugins[f"{PLUGIN_ID}@inline"] = True
    settings.plugins.model_fields_set.update({"dirs", "enabled_plugins"})
    settings.model_fields_set.add("plugins")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        settings.model_dump_json(by_alias=True, exclude_unset=True, indent=2) + "\n"
    )
    path.chmod(0o600)
    typer.echo(
        "Installed Octomate observer. Enable it and grant Read sessions in ZCode Settings → Plugins."
    )


@extension_typer.command("uninstall")
def uninstall(config_file: ConfigOption = None) -> None:
    """Revoke Read sessions in ZCode first; remove only this package and registration."""
    path = config_path(config_file)
    settings = ExtensionSettings.read(path)
    root = user_config_path().parent / "zcode-extension"
    settings.plugins.dirs = [
        entry for entry in settings.plugins.dirs if entry != str(root)
    ]
    settings.plugins.enabled_plugins.pop(f"{PLUGIN_ID}@inline", None)
    if path.exists():
        path.write_text(
            settings.model_dump_json(by_alias=True, exclude_unset=True, indent=2) + "\n"
        )
    if root.exists():
        shutil.rmtree(root)
    typer.echo(
        "Removed Octomate observer. Revoke its Read sessions grant in ZCode if still listed."
    )


@extension_typer.command("status")
def status(config_file: ConfigOption = None) -> None:
    """Show registration and last observed relay health; grants are checked by ZCode."""
    settings = ExtensionSettings.read(config_path(config_file))
    root = user_config_path().parent / "zcode-extension"
    typer.echo(f"Registered: {str(root) in settings.plugins.dirs}")
    typer.echo(
        f"Enabled: {settings.plugins.enabled_plugins.get(f'{PLUGIN_ID}@inline', False)}"
    )
    health = root / "status.json"
    if health.exists():
        report: dict[str, JsonValue] = json.loads(health.read_text())
        typer.echo(json.dumps(report))
    typer.echo("Authorization: check Read sessions in ZCode Settings → Plugins.")
