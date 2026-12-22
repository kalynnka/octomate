"""Start the app-owned service and return its session over Electron's private pipe."""

import asyncio
import json
import os
import secrets
import socket
import sys
from email.utils import parsedate_to_datetime
from http.cookies import SimpleCookie
from importlib.resources import files
from pathlib import Path

import uvicorn
import yaml
from alembic import command
from alembic.config import Config
from fastapi import Response
from octomate_protocol.config import config_home, data_root
from pydantic import JsonValue
from sqlalchemy.engine import make_url
from starlette.datastructures import URL

from octomate import Octomate
from octomate.auth import session_cookies
from octomate.config import (
    ClaudeCodeConfig,
    CodexConfig,
    DeepseekConfig,
    OctomateConfig,
)
from octomate.config.database import database_settings
from octomate.config.habitat import NativeHabitatConfig
from octomate.managers.auth import AuthManager
from octomate.providers import probe_host_agents
from octomate.server import ReplicaAlreadyRunning, Server, single_replica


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
    if "deepseek" in agents and (dsh_home := os.environ.get("DSH_HOME")):
        agents["deepseek"]["native"] = {
            "dsh_home": str(Path(dsh_home).expanduser().resolve())
        }
    (home / "tentacles.yaml").write_text(
        yaml.safe_dump(
            {
                "tentacles": {
                    **agents,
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


async def discover_agents(config: OctomateConfig) -> dict[str, dict[str, JsonValue]]:
    """Build native agent entries for the initial desktop configuration."""
    if (
        config.auth is None
        or not config.auth.local.enabled
        or not isinstance(config.habitats.get("native"), NativeHabitatConfig)
    ):
        return {}
    statuses = await probe_host_agents(
        {
            agent.type: agent
            for agent in (CodexConfig(), ClaudeCodeConfig(), DeepseekConfig())
            if agent.type not in config.tentacles
        }
    )
    agents: dict[str, dict[str, JsonValue]] = {}
    for name, status in statuses.items():
        print(f"Desktop discovery [{name}] {status}", file=sys.stderr)
        if status == "credentials detected":
            agents[name] = {"type": name, "host_provider": True}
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

        url = str(URL(scheme="http", hostname=self.config.host, port=self.config.port))
        if self.username is None and await self.auth.local_owner() is None:
            prompt = {"url": url, "chooseUsername": True}
            self.pipe.sendall(json.dumps(prompt).encode() + b"\n")
            with self.pipe.makefile("rb") as stream:
                reply = await asyncio.to_thread(stream.readline)
            if not reply:
                self.pipe.close()
                self.should_exit = True
                return
            username = json.loads(reply)
            if not isinstance(username, str):
                raise ValueError("Expected a local username")
            self.username = username

        if self.username is not None:
            await self.auth.local_owner(create_as=self.username)
        tokens = await self.auth.login(local=True)

        response = Response()
        session_cookies(response, tokens, self.auth)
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
    try:
        with single_replica():
            prepare_installation(Path(__file__).resolve().parents[1] / "app" / "dist")
            # Importing the factory reads the configuration created during setup.
            from octomate.app import create_app

            username = sys.argv[1] if len(sys.argv) > 1 else None
            DesktopServer(create_app(), pipe, username).run()
    except ReplicaAlreadyRunning as error:
        with pipe:
            pipe.sendall(json.dumps({"error": str(error)}).encode())
        raise
