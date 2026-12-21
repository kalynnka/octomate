"""Start the app-owned service and return its session over Electron's private pipe."""

import asyncio
import json
import os
import secrets
import socket
import subprocess
import sys
from email.utils import parsedate_to_datetime
from http.cookies import SimpleCookie
from importlib.resources import files
from importlib.util import find_spec
from pathlib import Path
from typing import Literal

import uvicorn
import yaml
from alembic import command
from alembic.config import Config
from fastapi import Response
from octomate_protocol.config import config_home, data_root
from sqlalchemy.engine import make_url
from starlette.datastructures import URL

from octomate import Octomate
from octomate.auth import session_cookies
from octomate.config import OctomateConfig
from octomate.config.database import database_settings
from octomate.config.habitat import NativeHabitatConfig
from octomate.managers.auth import AuthManager
from octomate.server import Server


def prepare_installation(static_dir: Path) -> None:
    """Initialize only a fresh, app-managed deployment."""
    root = data_root()
    home = config_home()
    database = root / "octomate.db"
    dotenv = root / ".env"
    if home != root / "config" or home.exists() or database.exists() or dotenv.exists():
        return
    url = make_url(database_settings.db_url)
    if (
        url.drivername != "sqlite+aiosqlite"
        or url.database != str(database)
        or url.query
    ):
        raise ValueError(
            "Desktop setup requires the installation's own SQLite database"
        )
    if not (static_dir / "index.html").is_file():
        raise ValueError("Build the Octomate app before starting local setup")

    home.mkdir(mode=0o700)
    (home / "auth.yaml").write_bytes(
        Path(__file__).with_name("config").joinpath("auth.yaml").read_bytes()
    )
    dotenv.touch(mode=0o600, exist_ok=False)
    dotenv.write_text(
        "".join(
            f"OCTOMATE__AUTH__{key}={secrets.token_urlsafe(32)}\n"
            for key in ("ACCESS_TOKEN_SALT", "REFRESH_TOKEN_SALT", "API_KEY_SALT")
        )
    )
    agents = asyncio.run(discover_agents(OctomateConfig()))
    (home / "tentacles.yaml").write_text(
        yaml.safe_dump(
            {
                "tentacles": {
                    **{name: {"type": name} for name in agents},
                    "trunkline": {"type": "fastapi", "agents": []},
                    "ui": {"type": "web", "static_dir": str(static_dir)},
                }
            },
            sort_keys=False,
        )
    )
    database.touch(mode=0o600, exist_ok=False)
    ini = files("octomate").joinpath("migrations", "alembic.ini")
    command.upgrade(Config(str(ini)), "head")


def agent_status(
    agent: Literal["codex", "claude"],
) -> Literal[
    "unavailable", "unconfigured", "signed out", "check failed", "credentials detected"
]:
    """Check the same bundled CLI the native tentacle uses, without reading its secrets."""
    if agent == "codex":
        if find_spec("openai_codex") is None:
            return "unavailable"
        package = find_spec("codex_cli_bin")
        executable = "bin/codex"
        args = ("login", "status")
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    else:
        package = find_spec("claude_agent_sdk")
        executable = "_bundled/claude"
        args = ("auth", "status")
        home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    if package is None or not package.origin:
        return "unavailable"
    binary = Path(package.origin).parent / executable
    if not binary.is_file() or not os.access(binary, os.X_OK):
        return "unavailable"
    # Both CLIs can create state even for a status check.
    if not home.expanduser().is_dir():
        return "unconfigured"
    try:
        status = subprocess.run(
            [binary, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "check failed"
    match status.returncode:
        case 0:
            return "credentials detected"
        case 1:
            return "signed out"
        case _:
            return "check failed"


async def discover_agents(config: OctomateConfig) -> list[str]:
    """Select signed-in native agents for the initial desktop configuration."""
    if (
        config.auth is None
        or not config.auth.local.enabled
        or not isinstance(config.habitats.get("native"), NativeHabitatConfig)
    ):
        return []
    async with asyncio.TaskGroup() as group:
        probes = {
            name: group.create_task(asyncio.to_thread(agent_status, name))
            for name in ("codex", "claude")
            if name not in config.tentacles
        }
    agents: list[str] = []
    for name, probe in probes.items():
        status = probe.result()
        print(f"Desktop discovery [{name}] {status}", file=sys.stderr)
        if status == "credentials detected":
            agents.append(name)
    return agents


class DesktopServer(Server):
    def __init__(
        self, app: Octomate, pipe: socket.socket, username: str | None
    ) -> None:
        if app.auth is None or not app.auth.config.local.enabled:
            raise ValueError("Desktop requires auth.local.enabled")
        super().__init__(
            uvicorn.Config(
                app,
                host=str(app.config.host),
                port=app.config.port,
                lifespan="on",
                ws="websockets-sansio",
                log_level=app.config.logging.level.lower(),
            )
        )
        self.auth: AuthManager = app.auth
        self.pipe: socket.socket = pipe
        self.username: str | None = username

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)
        if self.should_exit:
            return

        if self.username is not None:
            await self.auth.local_owner(create_as=self.username)
        tokens = await self.auth.login(local=True)

        response = Response()
        session_cookies(response, tokens, self.auth)
        url = str(URL(scheme="http", hostname=self.config.host, port=self.config.port))
        cookies = []
        for header in response.headers.getlist("set-cookie"):
            [cookie] = SimpleCookie(header).values()
            cookies.append(
                {
                    "url": url,
                    "name": cookie.key,
                    "value": cookie.value,
                    "path": cookie["path"],
                    "httpOnly": bool(cookie["httponly"]),
                    "secure": bool(cookie["secure"]),
                    "sameSite": cookie["samesite"],
                    "expirationDate": parsedate_to_datetime(
                        cookie["expires"]
                    ).timestamp(),
                }
            )
        with self.pipe:
            self.pipe.sendall(json.dumps({"url": url, "cookies": cookies}).encode())


if __name__ == "__main__":
    pipe = socket.socket(fileno=3)
    pipe.set_inheritable(False)
    prepare_installation(Path(__file__).resolve().parents[1] / "app" / "dist")
    # Importing the factory reads the configuration created during setup.
    from octomate.app import create_app

    username = sys.argv[1] if len(sys.argv) > 1 else None
    DesktopServer(create_app(), pipe, username).run()
