"""Start the app-owned service and return its session over Electron's private pipe."""

import asyncio
import hashlib
import json
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import sysconfig
from contextlib import closing
from email.utils import parsedate_to_datetime
from http.cookies import SimpleCookie
from importlib.resources import files
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

import uvicorn
import yaml
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import Response
from octomate_protocol.config import config_home, data_root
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
from octomate.config.trunkline import TrunklineConfig
from octomate.habitat import NativeHabitat
from octomate.managers.auth import AuthManager
from octomate.providers import probe_host_agents
from octomate.schemas.base import sqlalchemy_materia
from octomate.schemas.habitat import HabitatScope
from octomate.server import ReplicaAlreadyRunning, Server, single_replica
from octomate.types.providers import AgentProbeResult

DESKTOP_UI = Path("@desktop")
ALEMBIC_INI = files("octomate").joinpath("migrations", "alembic.ini")
PACKAGED_HEAD = Path(__file__).with_name("schema-head")
REQUIREMENTS = Path(__file__).with_name("requirements")


class DesktopUpgradeError(RuntimeError):
    """A database error safe to display in the startup dialog."""


class DesktopDependencyError(RuntimeError):
    """An optional integration could not be installed before startup."""


def uses_desktop_database(database: Path) -> bool:
    url = make_url(database_settings.db_url)
    return (
        url.drivername == "sqlite+aiosqlite"
        and url.database == str(database)
        and not url.query
        and not database.is_symlink()
    )


def prepare_installation(static_dir: Path) -> None:
    """Initialize only a fresh, app-managed deployment."""
    root = data_root()
    home = config_home()
    database = root / "octomate.db"
    dotenv = root / ".env"
    if home != root / "config" or home.exists() or database.exists() or dotenv.exists():
        return
    if not uses_desktop_database(database):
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
    (home / "tentacles.yaml").write_text(
        yaml.safe_dump(
            {
                "tentacles": {
                    "trunkline": {"type": "fastapi", "agents": []},
                    "ui": {"type": "web", "static_dir": str(DESKTOP_UI)},
                }
            },
            sort_keys=False,
        )
    )
    database.touch(mode=0o600, exist_ok=False)
    command.upgrade(Config(str(ALEMBIC_INI)), "head")


def upgrade_installation(config: OctomateConfig) -> None:
    """Upgrade only the local Desktop database while holding the replica lock."""
    root = data_root()
    database = root / "octomate.db"
    if (
        config_home() != root / "config"
        or not (root / "config").is_dir()
        or not (root / ".env").is_file()
        or config.auth is None
        or not config.auth.local.enabled
        or not uses_desktop_database(database)
        or not database.is_file()
    ):
        return

    failure = "Could not check the Desktop database version."
    try:
        with closing(
            sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
        ) as source:
            current = {
                row[0]
                for row in source.execute("SELECT version_num FROM alembic_version")
            }
        if PACKAGED_HEAD.is_file() and current == {PACKAGED_HEAD.read_text().strip()}:
            return
        alembic = Config(str(ALEMBIC_INI))
        scripts = ScriptDirectory.from_config(alembic)
        head = scripts.get_current_head()
        if not head:
            raise DesktopUpgradeError("This build has no database migration target.")
        if current == {head}:
            return
        if not current or not current.issubset(
            r.revision for r in scripts.walk_revisions()
        ):
            raise DesktopUpgradeError(
                "This database version is not supported by this build of Octomate. "
                "Open it with a compatible version. The database was not changed."
            )

        failure = "Desktop database upgrade failed."
        command.upgrade(alembic, head)
    except DesktopUpgradeError:
        raise
    except Exception as error:
        raise DesktopUpgradeError(
            f"{failure}\nSee {root / 'logs/server.log'} for details."
        ) from error


async def apply_desktop_defaults(
    config: OctomateConfig, static_dir: Path
) -> dict[str, AgentProbeResult]:
    """Fill missing Desktop defaults for this launch without rewriting user settings."""
    if config_home() != data_root() / "config":
        return {}
    # The user can move the app between launches. Keep custom web roots intact.
    ui = config.tentacles.get("ui")
    if isinstance(ui, TrunklineConfig) and ui.static_dir == DESKTOP_UI:
        ui.static_dir = static_dir
    if (
        ui != TrunklineConfig(static_dir=static_dir)
        or config.auth is None
        or not config.auth.local.enabled
        or not isinstance(config.habitats.get("native"), NativeHabitatConfig)
    ):
        return {}
    candidates = [
        agent
        for agent in (
            CodexConfig(host_provider=True),
            ClaudeCodeConfig(host_provider=True),
            DeepseekConfig(host_provider=True),
        )
        if agent.type not in config.tentacles
    ]
    for agent in [*candidates, *config.tentacles.values()]:
        if not agent.enabled or not isinstance(agent, (CodexConfig, ClaudeCodeConfig)):
            continue
        if isinstance(agent, CodexConfig) and agent.runtime.codex_bin:
            continue
        if agent.executable is None and (binary := shutil.which(agent.type)):
            agent.executable = Path(binary)
    results = await probe_host_agents({agent.type: agent for agent in candidates})
    for agent in candidates:
        result = results[agent.type]
        if result.provider is not None:
            config.tentacles[agent.type] = agent
        print(f"Desktop discovery [{agent.type}] {result.status}", file=sys.stderr)
    deepseek = config.tentacles.get("deepseek")
    if (
        isinstance(deepseek, DeepseekConfig)
        and "port" not in deepseek.native.model_fields_set
    ):
        deepseek.native.port = 0
    return results


def disable_agents(disabled: set[str]) -> None:
    """Persist only opt-outs so later sign-ins still participate in discovery."""
    path = config_home() / "tentacles.yaml"
    settings = yaml.safe_load(path.read_text())
    for name in sorted(disabled):
        settings["tentacles"][name] = {
            "type": name,
            "host_provider": True,
            "enabled": False,
        }
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as pending:
        yaml.safe_dump(settings, pending, sort_keys=False)
    Path(pending.name).replace(path)


async def prepare_launch(
    config: OctomateConfig, static_dir: Path, pipe: socket.socket, username: str | None
) -> tuple[str | None, dict[str, AgentProbeResult]]:
    """Choose automatic host integrations before installing or starting their SDKs."""
    if config.auth is None or not config.auth.local.enabled:
        raise ValueError("Desktop requires auth.local.enabled")
    with sqlalchemy_materia():
        prompt = (
            username is None and await AuthManager(config.auth).local_owner() is None
        )
    if prompt:
        pipe.sendall(b'{"chooseUsername":true}\n')
    probes = await apply_desktop_defaults(config, static_dir)
    if not prompt:
        return username, probes

    with pipe.makefile("rb") as stream:
        reply = await asyncio.to_thread(stream.readline)
        if not reply:
            raise SystemExit(0)
        username = json.loads(reply)
        if not isinstance(username, str):
            raise ValueError("Expected a local username")
        AuthManager.validate_username(username)
        if not probes:
            return username, probes

        statuses = {name: result.status for name, result in probes.items()}
        pipe.sendall(json.dumps({"agents": statuses}).encode() + b"\n")
        reply = await asyncio.to_thread(stream.readline)
        if not reply:
            raise SystemExit(0)
        selected = json.loads(reply)

    detected = {name for name, result in probes.items() if result.provider is not None}
    if not isinstance(selected, list) or not all(
        isinstance(name, str) and name in detected for name in selected
    ):
        raise ValueError("Expected a selection of detected agents")
    disabled = detected.difference(selected)
    if disabled:
        await asyncio.to_thread(disable_agents, disabled)
        for name in disabled:
            del config.tentacles[name]
            del probes[name]
    return username, probes


def install_dependencies(
    config: OctomateConfig, pipe: socket.socket | None = None
) -> None:
    """Activate only locked dependencies of enabled types, outside the signed app."""
    enabled: set[str] = {
        item.type for item in config.tentacles.values() if item.enabled
    }
    codex = config.tentacles.get("codex")
    if (
        isinstance(codex, CodexConfig)
        and codex.enabled
        and not codex.executable
        and not codex.runtime.codex_bin
        and codex.runtime.launch_args_override is None
    ):
        enabled.add("codex-runtime")
    claude = config.tentacles.get("claude")
    runtime = f"{sys.implementation.cache_tag}-{sysconfig.get_platform()}"
    root = data_root() / "dependencies" / runtime
    paths: list[str] = []
    for requirements in sorted(REQUIREMENTS.glob("*.txt")):
        selected = enabled.intersection(requirements.stem.split("+"))
        if not selected:
            continue
        host_claude = (
            requirements.stem == "claude"
            and isinstance(claude, ClaudeCodeConfig)
            and claude.executable is not None
        )
        digest = hashlib.sha256(requirements.read_bytes()).hexdigest()
        target = root / (digest + ("-host" if host_claude else ""))
        if not target.is_dir():
            install_group(requirements, target, host_claude, sorted(selected), pipe)
        if str(target) not in sys.path:
            paths.append(str(target))
    sys.path.extend(paths)


def install_group(
    requirements: Path,
    target: Path,
    host_claude: bool,
    integrations: list[str],
    pipe: socket.socket | None,
) -> None:
    while True:
        if pipe is not None:
            pipe.sendall(json.dumps({"installing": integrations}).encode() + b"\n")
        try:
            install_wheels(requirements, target, host_claude)
            return
        except (OSError, subprocess.CalledProcessError) as error:
            if pipe is None:
                raise DesktopDependencyError(
                    f"Could not install dependencies for {', '.join(integrations)}."
                ) from error
            print(error, file=sys.stderr, flush=True)
            pipe.sendall(b'{"installFailed":true}\n')
        with pipe.makefile("rb") as stream:
            if stream.readline() != b"retry\n":
                raise SystemExit(1)


def install_wheels(requirements: Path, target: Path, host_claude: bool) -> None:
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as staging:
        packages = Path(staging) / "packages"
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(Path(sys.base_prefix) / "pip.whl" / "pip"),
                "--isolated",
                "--disable-pip-version-check",
                "--no-input",
                "--no-cache-dir",
                "--timeout",
                "60",
                "install",
                "--no-compile",
                "--require-hashes",
                "--no-deps",
                "--only-binary=:all:",
                "-r",
                str(requirements),
                "--target",
                str(packages),
            ],
            check=True,
        )
        if host_claude:
            # The upstream SDK ships its CLI inside the same wheel.
            (packages / "claude_agent_sdk/_bundled/claude").unlink()
        packages.rename(target)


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
        self.octomate: Octomate = app
        self.auth: AuthManager = app.auth
        self.pipe: socket.socket = pipe
        self.username: str | None = username

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        url = str(URL(scheme="http", hostname=self.config.host, port=self.config.port))
        await super().startup(sockets)
        if self.should_exit:
            return

        if self.username is not None:
            await self.auth.local_owner(create_as=self.username)
        tokens = await self.auth.login(local=True)
        native = self.octomate.habitats.get("native")
        if native is not None and isinstance(native.config, NativeHabitatConfig):
            habitat = native.residence(HabitatScope(user_id=tokens.user_id)).habitat
            if isinstance(habitat, NativeHabitat):
                habitat.host_profiles = {
                    agent.id: path
                    for agent in self.octomate.agents.values()
                    if agent.config.host_provider
                    and self.octomate.providers.host_provider(agent.id) is not None
                    and (path := agent.config.profile_path) is not None
                }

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
        handoff = {"url": url, "cookies": cookies}
        with self.pipe:
            self.pipe.sendall(json.dumps(handoff).encode())


if __name__ == "__main__":
    pipe = socket.socket(fileno=3)
    pipe.set_inheritable(False)
    try:
        with single_replica():
            static_dir = Path(__file__).resolve().parents[1] / "app" / "dist"
            pipe.sendall(b'{"stage":"database"}\n')
            prepare_installation(static_dir)
            # Importing the factory reads the configuration created during setup.
            from octomate.app import config, create_app

            upgrade_installation(config)
            username = sys.argv[1] if len(sys.argv) > 1 else None
            with asyncio.Runner() as runner:
                username, probes = runner.run(
                    prepare_launch(config, static_dir, pipe, username)
                )
                install_dependencies(config, pipe)
                pipe.sendall(b'{"stage":"service"}\n')
                app = create_app()
                app.providers.startup_probes = probes
                if app.agents:
                    stage = {"stage": "models", "ids": list(app.agents)}
                    pipe.sendall(json.dumps(stage).encode() + b"\n")
                runner.run(DesktopServer(app, pipe, username).serve())
    except (
        ReplicaAlreadyRunning,
        DesktopUpgradeError,
        DesktopDependencyError,
    ) as error:
        with pipe:
            pipe.sendall(json.dumps({"error": str(error)}).encode())
        raise
