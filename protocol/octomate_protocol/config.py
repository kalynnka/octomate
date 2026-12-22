"""Deployment config locations shared by the server and operator CLI."""

from __future__ import annotations

import os
from enum import StrEnum
from pathlib import Path


class HabitatType(StrEnum):
    """Execution contracts, independent of the configured backend provider."""

    native = "native"
    workspace = "workspace"
    hosted = "hosted"


OCTOMATE_HOME_ENV = "OCTOMATE_HOME"
OCTOMATE_DATA_ROOT_ENV = "OCTOMATE_DATA_ROOT"

# One file per subsystem, in the order they are read. `octomate.yaml` carries the
# host's own settings (host, port, db_url) and comes first so a later
# file cannot be shadowed by it.
CONFIG_FILES: tuple[str, ...] = (
    "octomate.yaml",
    "tentacles.yaml",
    "auth.yaml",
    "providers.yaml",
    "observability.yaml",
    "oauth.yaml",
)


def data_root() -> Path:
    """Root of managed files, volumes and the default SQLite database."""
    return Path(os.environ.get(OCTOMATE_DATA_ROOT_ENV) or ".octomate").expanduser()


def config_home() -> Path:
    """The directory this process reads its deployment from.

    Returned whether or not it exists — a machine with no config at all still names
    a home, which is what `octomate init` writes into and what a boot error can say.
    """
    from_env = os.environ.get(OCTOMATE_HOME_ENV)
    if from_env:
        return Path(from_env).expanduser()
    if os.environ.get(OCTOMATE_DATA_ROOT_ENV):
        return data_root() / "config"
    candidates = (
        Path.cwd() / ".octomate" / "config",
        Path.home() / ".octomate" / "config",
    )
    for candidate in candidates:
        if any((candidate / name).is_file() for name in CONFIG_FILES):
            return candidate
    return candidates[-1]
