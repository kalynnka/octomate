"""Check and download updates for the Mac app and its bundled core."""

from __future__ import annotations

import hashlib
import json
import re
from enum import StrEnum
from http.client import HTTPException
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated
from urllib.request import urlopen

import typer
from packaging.version import Version
from rich.console import Console

from octomate_cli.config import user_config_path
from octomate_cli.service import published_releases

APP_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-(?:beta|rc)\.[1-9][0-9]*)?")
app_typer = typer.Typer(help="Manage the Octomate app and its bundled core.")
console = Console(stderr=True, markup=False, highlight=False)


class UpdateChannel(StrEnum):
    stable = "stable"
    rc = "rc"
    beta = "beta"


def installed_version(bundle: Path) -> str:
    metadata = bundle.expanduser() / "Contents/Resources/app/package.json"
    match json.loads(metadata.read_bytes()):
        case {"name": "octomate-desktop", "version": str(version)} if (
            APP_VERSION.fullmatch(version)
        ):
            return version
    raise ValueError("Expected an Octomate app bundle.")


def update_channel(
    installed: str, selected: UpdateChannel | None, *, save: bool
) -> UpdateChannel:
    """Use the user's preference across app replacements, defaulting to the installed channel."""
    preference = user_config_path().with_name("update-channel")
    if selected is not None:
        if save:
            preference.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with NamedTemporaryFile(
                dir=preference.parent, mode="w", delete_on_close=False
            ) as temp:
                temp.write(selected.value + "\n")
                temp.close()
                Path(temp.name).replace(preference)
        return selected
    if preference.exists():
        return UpdateChannel(preference.read_text().strip())
    if "-beta." in installed:
        return UpdateChannel.beta
    if "-rc." in installed:
        return UpdateChannel.rc
    return UpdateChannel.stable


@app_typer.command()
def channel(
    value: Annotated[
        UpdateChannel | None,
        typer.Argument(help="Channel to remember for future checks."),
    ] = None,
    path: Annotated[
        Path,
        typer.Option("--path", help="Location of the installed Octomate.app bundle."),
    ] = Path("/Applications/Octomate.app"),
) -> None:
    """Show or change the app's update channel without contacting GitHub."""
    try:
        typer.echo(update_channel(installed_version(path), value, save=True).value)
    except (OSError, KeyError, TypeError, ValueError) as error:
        console.print(f"App channel error: {error}", style="red")
        raise typer.Exit(1) from error


@app_typer.command()
def upgrade(
    check: Annotated[
        bool,
        typer.Option(
            "--check", help="Check for a compatible release without downloading it."
        ),
    ] = False,
    channel: Annotated[
        UpdateChannel | None,
        typer.Option(
            "--channel", help="Remember this channel. With --check, preview it once."
        ),
    ] = None,
    path: Annotated[
        Path,
        typer.Option("--path", help="Location of the installed Octomate.app bundle."),
    ] = Path("/Applications/Octomate.app"),
) -> None:
    """Download and verify the latest compatible Mac app for manual installation."""
    try:
        upgrade_app(path, check=check, channel=channel)
    except (OSError, HTTPException, KeyError, TypeError, ValueError) as error:
        console.print(f"App update failed: {error}", style="red")
        raise typer.Exit(1) from error


def upgrade_app(
    bundle: Path, *, check: bool, channel: UpdateChannel | None = None
) -> None:
    """Check the app channel or save its verified Apple silicon DMG in Downloads.

    A check prints the newer version on stdout when available. A download prints
    the verified path. Neither operation modifies the installed app or service.
    """
    installed = installed_version(bundle)
    channel = update_channel(installed, channel, save=not check)
    latest = Version(installed)
    selected = None
    for release in published_releases():
        tag = release.tag_name
        number = tag.removeprefix("octomate-app-v")
        if number == tag or not APP_VERSION.fullmatch(number):
            continue
        version = Version(number)
        if version <= latest or release.prerelease != version.is_prerelease:
            continue
        if version.is_prerelease and (
            channel == UpdateChannel.stable
            or (channel == UpdateChannel.rc and "-beta." in number)
        ):
            continue
        name = f"Octomate-{number}-macos-arm64.dmg"
        if {name, name + ".sha256"} <= {asset["name"] for asset in release.assets}:
            latest, selected = version, number

    if selected is None:
        console.print(
            f"No newer app release available for {installed} on the {channel} channel."
        )
        return
    if check:
        console.print(
            f"Installed app: {installed}. Channel: {channel}. Available update:"
        )
        typer.echo(selected)
        return

    name = f"Octomate-{selected}-macos-arm64.dmg"
    url = f"https://github.com/kalynnka/octomate/releases/download/octomate-app-v{selected}/{name}"
    destination = Path.home() / "Downloads" / name
    with urlopen(url + ".sha256", timeout=30) as response:
        checksum = response.read(1024).decode("ascii").split()
    if (
        len(checksum) != 2
        or checksum[1] != name
        or not re.fullmatch("[0-9a-f]{64}", checksum[0])
    ):
        raise ValueError("Invalid app release checksum file.")
    destination.parent.mkdir(exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent) as temp:
        digest = hashlib.sha256()
        with urlopen(url, timeout=60) as response:
            while chunk := response.read(1024 * 1024):
                digest.update(chunk)
                temp.write(chunk)
        if digest.hexdigest() != checksum[0]:
            raise ValueError("App download failed SHA-256 verification.")
        temp.flush()
        destination.hardlink_to(temp.name)
    console.print(
        "Verified the download. Quit Octomate and replace the app in Applications using the disk image."
    )
    typer.echo(str(destination))
