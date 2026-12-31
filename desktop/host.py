"""Start the app-owned service and return its session over Electron's private pipe."""

import asyncio
import hashlib
import json
import os
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import sysconfig
from contextlib import ExitStack, closing, suppress
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from http.cookies import SimpleCookie
from importlib.resources import files
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Literal

import uvicorn
import yaml
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import Response
from fastmcp import Skill
from octomate_cli.config import CLISettings
from octomate_protocol.config import config_home, data_root
from packaging.version import Version
from pydantic import UUID7, BaseModel, Field
from sqlalchemy.engine import make_url
from starlette.datastructures import URL

from octomate import Octomate
from octomate.auth import session_cookies
from octomate.config import (
    ClaudeCodeConfig,
    CodexConfig,
    DeepseekConfig,
    DesktopConfig,
    OctomateConfig,
)
from octomate.config.database import database_settings
from octomate.config.habitat import NativeHabitatConfig
from octomate.config.trunkline import TrunklineConfig
from octomate.managers.auth import AuthManager
from octomate.providers import probe_host_agents
from octomate.schemas.base import sqlalchemy_materia
from octomate.schemas.skills import PreparedSkillSource
from octomate.server import ReplicaAlreadyRunning, Server, single_replica
from octomate.types.json import JsonObject
from octomate.types.providers import AgentProbeResult

DESKTOP_UI = Path("@desktop")
ALEMBIC_INI = files("octomate").joinpath("migrations", "alembic.ini")
PACKAGED_HEAD = Path(__file__).with_name("schema-head")
REQUIREMENTS = Path(__file__).with_name("requirements")
APP_VERSION: str = json.loads(Path(__file__).with_name("package.json").read_text())[
    "version"
]
BUNDLED_SKILLS = Path(__file__).with_name("skills") / "octomate"
MINIMUM_REH_VERSION = (1, 143, 17232)


class Setup(BaseModel):
    """Local agent and import choices. Only first-run setup supplies a username."""

    username: str | None = None
    agents: set[str] = Field(default_factory=set)
    history: Literal["7", "30", "all"] | None = None


@dataclass
class AgentImportState:
    """Latest progress counters emitted by one `octomate <agent> import` child."""

    done_count: int = 0
    total: int = 0
    imported: int = 0
    messages: int = 0
    failed: int = 0
    finished: bool = False


def parse_reh_version(directory: Path) -> tuple[int, ...] | None:
    """Return the parsed VSCodium REH version tuple if `directory` is runnable."""
    node = directory / "node"
    product = directory / "product.json"
    if not node.is_file() or not os.access(node, os.X_OK) or not product.is_file():
        return None
    try:
        data = json.loads(product.read_text(encoding="utf-8"))
        raw = data.get("version") if isinstance(data, dict) else None
        if not isinstance(raw, str):
            return None
        parts = tuple(int(piece) for piece in raw.split("-")[0].split("."))
    except OSError, ValueError:
        return None
    return parts if parts >= MINIMUM_REH_VERSION else None


def discover_reh_dir() -> Path | None:
    """Locate the newest installed VSCodium REH runtime on this machine."""
    roots = (
        data_root() / "reh",
        Path.home() / ".local/share/octomate/reh",
        Path("/opt/vscodium-reh"),
    )
    candidates: list[tuple[tuple[int, ...], Path]] = []
    for root in roots:
        if not root.is_dir():
            continue
        if (ver := parse_reh_version(root)) is not None:
            candidates.append((ver, root))
        try:
            children = sorted(root.iterdir())
        except OSError:
            continue
        for child in children:
            if child.is_dir() and (ver := parse_reh_version(child)) is not None:
                candidates.append((ver, child))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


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


def load_desktop_env() -> None:
    """Populate process environment from the local Desktop `.env` file."""
    root = data_root()
    dotenv = root / ".env"
    if config_home() != root / "config" or not dotenv.is_file():
        return
    try:
        lines = dotenv.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key in {
            "LOGFIRE_TOKEN",
            "OTEL_EXPORTER_OTLP_HEADERS",
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        }:
            os.environ.setdefault(key, value.strip())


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
                    "desktop": {"type": "desktop"},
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

    failure = "Could not check the app database version."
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

        failure = "App database upgrade failed."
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
        or not isinstance(native := config.habitats.get("native"), NativeHabitatConfig)
    ):
        return {}
    if native.reh_dir is None and (reh := discover_reh_dir()) is not None:
        config.habitats["native"] = native.model_copy(update={"reh_dir": reh})
    if "desktop" not in config.tentacles and not any(
        isinstance(tentacle, DesktopConfig) for tentacle in config.tentacles.values()
    ):
        config.tentacles["desktop"] = DesktopConfig()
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
    if isinstance(deepseek, DeepseekConfig):
        if "port" not in deepseek.native.model_fields_set:
            deepseek.native.port = 0
        if (
            "/" not in deepseek.native.executable
            and (binary := shutil.which(deepseek.native.executable)) is not None
        ):
            deepseek.native.executable = binary
    return results


def save_agent_selection(disabled: set[str], enabled: set[str]) -> None:
    """Persist only opt-outs so later sign-ins still participate in discovery."""
    path = config_home() / "tentacles.yaml"
    settings = yaml.safe_load(path.read_text())
    for name in enabled:
        del settings["tentacles"][name]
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
    config: OctomateConfig,
    static_dir: Path,
    pipe: socket.socket,
    username: str | None,
    *,
    rediscover: bool = False,
) -> tuple[Setup | None, dict[str, AgentProbeResult]]:
    """Choose automatic host integrations before installing or starting their SDKs."""
    if config.auth is None or not config.auth.local.enabled:
        raise ValueError("Desktop requires auth.local.enabled")
    prompt = False
    opted_out: set[str] = set()
    if rediscover:
        # Only offer to reverse the exact opt-out written by onboarding.
        path = config_home() / "tentacles.yaml"
        if path.is_file() and config_home() == data_root() / "config":
            entries = yaml.safe_load(path.read_text())["tentacles"]
            opted_out = {
                name
                for name in ("codex", "claude", "deepseek")
                if entries.get(name)
                == {"type": name, "host_provider": True, "enabled": False}
            }
            for name in opted_out:
                del config.tentacles[name]
    elif username is None:
        with sqlalchemy_materia():
            prompt = await AuthManager(config.auth).local_owner() is None
    if prompt:
        pipe.sendall(b'{"chooseUsername":true}\n')
    probes = await apply_desktop_defaults(config, static_dir)
    if not prompt and not rediscover:
        return Setup(username=username) if username else None, probes

    statuses = {name: result.status for name, result in probes.items()}
    review = (
        {"agents": statuses, "disabled": sorted(opted_out)}
        if rediscover
        else {"agents": statuses}
    )
    pipe.sendall(json.dumps(review).encode() + b"\n")
    with pipe.makefile("rb") as stream:
        reply = await asyncio.to_thread(stream.readline)
    if not reply:
        raise SystemExit(0)
    setup = Setup.model_validate_json(reply)
    if prompt:
        AuthManager.validate_username(setup.username or "")
    elif setup.username is not None:
        raise ValueError("Rediscovery cannot change the local owner")
    detected = {name for name, result in probes.items() if result.provider is not None}
    if not setup.agents <= detected:
        raise ValueError("Expected a selection of detected agents")
    disabled = detected - setup.agents
    for name in disabled:
        del config.tentacles[name]
        del probes[name]
    if rediscover:
        await asyncio.to_thread(install_dependencies, config, pipe)
        pipe.sendall(b'{"readyToRestart":true}\n')
        with pipe.makefile("rb") as stream:
            if await asyncio.to_thread(stream.readline) != b"restart\n":
                raise SystemExit(0)
    if disabled - opted_out or setup.agents & opted_out:
        await asyncio.to_thread(
            save_agent_selection, disabled - opted_out, setup.agents & opted_out
        )
    return setup, probes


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
    def __init__(self, app: Octomate, pipe: socket.socket, setup: Setup | None) -> None:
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
        self.setup: Setup | None = setup
        self.import_task: asyncio.Task[None] | None = None

    def send_pipe(self, payload: JsonObject) -> None:
        with suppress(OSError):
            self.pipe.sendall(json.dumps(payload).encode() + b"\n")

    async def dsh_import_target(self) -> tuple[str | None, str | None]:
        """Return the managed local DSH gateway URL and launch token if running."""
        agent = self.octomate.agents.get("deepseek")
        if agent is None:
            return None, None
        from tentacles.deepseek import DeepseekTentacle  # optional harness import

        if not isinstance(agent, DeepseekTentacle):
            return None, None
        connection = await agent.ink.acquire()
        process = agent.ink.processes.get("core")
        token = (
            process.launch_token.get_secret_value()
            if process is not None and process.launch_token is not None
            else None
        )
        return str(connection.client.base_url), token

    async def run_history_import(
        self,
        url: str,
        user_id: UUID7,
        agents: list[str],
        window: Literal["7", "30", "all"],
        profiles: dict[str, Path],
    ) -> None:
        """Stream local history in the background via `octomate <agent> import --json`."""
        since = "all" if window == "all" else f"{window}d"
        per_agent_concurrency = max(2, 8 // max(len(agents), 1))
        base_env = dict(os.environ)
        dsh_args: list[str] = []
        if "deepseek" in agents:
            try:
                dsh_url, dsh_token = await self.dsh_import_target()
                if dsh_url:
                    dsh_args = ["--dsh-url", dsh_url]
                if dsh_token:
                    base_env["DSH_LAUNCH_TOKEN"] = dsh_token
            except Exception as error:
                print(
                    f"Desktop history [deepseek] unavailable: {type(error).__name__}",
                    file=sys.stderr,
                )

        per_agent: dict[str, AgentImportState] = {
            agent_id: AgentImportState() for agent_id in agents
        }
        processes: list[asyncio.subprocess.Process] = []
        last_sent_done = False

        def merged_progress(
            active_agent: str | None, *, complete: bool = False
        ) -> JsonObject:
            return {
                "type": "complete" if complete else "progress",
                "agent": None if complete else active_agent,
                "conversationsDone": sum(
                    item.done_count for item in per_agent.values()
                ),
                "conversationsTotal": sum(item.total for item in per_agent.values()),
                "imported": sum(item.imported for item in per_agent.values()),
                "messages": sum(item.messages for item in per_agent.values()),
                "failed": sum(item.failed for item in per_agent.values()),
                "done": complete,
            }

        async def run_agent_import(agent_id: str, env: dict[str, str]) -> None:
            cmd: list[str] = [
                sys.executable,
                *(["-I", "-B"] if sys.flags.isolated else []),
                "-m",
                "octomate_cli.main",
                agent_id,
                "import",
                "--url",
                url,
                "--since",
                since,
                "--concurrency",
                str(per_agent_concurrency),
                "--json",
            ]
            if path := profiles.get(agent_id):
                cmd.extend(["--dir", str(path)])
            if agent_id == "deepseek":
                cmd.extend(dsh_args)

            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=sys.stderr,
                env=env,
            )
            processes.append(process)
            stdout = process.stdout
            if stdout is None:
                raise RuntimeError("History import subprocess has no stdout pipe")
            slot = per_agent[agent_id]
            while line := await stdout.readline():
                try:
                    parsed = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(parsed, dict):
                    continue
                slot.done_count = int(parsed.get("conversationsDone", 0))
                slot.total = int(parsed.get("conversationsTotal", 0))
                slot.imported = int(parsed.get("imported", 0))
                slot.messages = int(parsed.get("messages", 0))
                slot.failed = int(parsed.get("failed", 0))
                slot.finished = bool(parsed.get("done"))
                self.send_pipe({"importProgress": merged_progress(agent_id)})
            returncode = await process.wait()
            if returncode != 0 and slot.failed == 0:
                slot.failed = 1
            slot.finished = True

        try:
            runtime_key = await self.auth.runtime_api_key(
                user_id, agent_id="desktop", scopes=["hooks"]
            )
            if runtime_key.bearer is None:
                raise RuntimeError("Desktop runtime API key is missing its bearer")
            env = {
                **base_env,
                CLISettings.env("token"): runtime_key.bearer.get_secret_value(),
            }
            async with asyncio.TaskGroup() as group:
                for agent_id in agents:
                    group.create_task(run_agent_import(agent_id, env))
            last_sent_done = True
            self.send_pipe({"importProgress": merged_progress(None, complete=True)})
        except asyncio.CancelledError:
            for process in processes:
                if process.returncode is None:
                    process.terminate()
            for process in processes:
                if process.returncode is None:
                    with suppress(TimeoutError):
                        await asyncio.wait_for(process.wait(), timeout=5)
                if process.returncode is None:
                    process.kill()
                    await process.wait()
            raise
        except Exception as error:
            print(
                f"Desktop history import failed: {type(error).__name__}: {error}",
                file=sys.stderr,
            )
            if agents and all(item.failed == 0 for item in per_agent.values()):
                per_agent[agents[0]].failed = 1
            last_sent_done = True
            self.send_pipe({"importProgress": merged_progress(None, complete=True)})
        finally:
            if not last_sent_done:
                self.send_pipe({"importProgress": merged_progress(None, complete=True)})
            with suppress(OSError):
                self.pipe.close()

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        if self.import_task is not None and not self.import_task.done():
            self.import_task.cancel()
            with suppress(asyncio.CancelledError):
                await self.import_task
        await super().shutdown(sockets)

    async def upgrade_bundle(self, owner_id: UUID7, *, first_setup: bool) -> None:
        """Apply bundled skill updates independently of database schema upgrades."""
        marker = data_root() / "app-version"
        if (
            not first_setup
            and marker.is_file()
            and Version(marker.read_text()) >= Version(APP_VERSION)
        ):
            return

        bundled = [
            Skill.from_directory(path.parent)
            for path in sorted(BUNDLED_SKILLS.glob("*/SKILL.md"))
        ]
        expected = {skill.name: skill.manifest for skill in bundled}
        manager = self.octomate.skills
        current = False
        stale: list[UUID7] = []
        for pack in await manager.list_packs(owner_id):
            if pack.name != "Octomate" or not isinstance(
                pack.source, PreparedSkillSource
            ):
                continue
            installed = {s.manifest.frontmatter.name: s.manifest for s in pack.skills}
            if not current and installed == expected:
                current = True
            else:
                stale.append(pack.id)

        if not current and (first_setup or stale):
            await manager.install_pack(
                owner_id,
                "Octomate",
                bundled,
                source=PreparedSkillSource(),
                description="Set up habitats, connect agents and providers, and diagnose host issues.",
            )
        for pack_id in stale:
            await manager.delete_pack(owner_id, pack_id)
        marker.write_text(APP_VERSION)

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        url = str(URL(scheme="http", hostname=self.config.host, port=self.config.port))
        await super().startup(sockets)
        if self.should_exit:
            return

        first_setup = False
        if self.setup is not None and self.setup.username is not None:
            first_setup = await self.auth.local_owner() is None
            await self.auth.local_owner(create_as=self.setup.username)
        profiles = {
            agent.id: path
            for agent in self.octomate.agents.values()
            if agent.config.host_provider
            and self.octomate.providers.host_provider(agent.id) is not None
            and (path := agent.config.profile_path) is not None
        }
        tokens = await self.auth.login(local=True)
        await self.upgrade_bundle(tokens.user_id, first_setup=first_setup)
        self.octomate.habitats.grant_host_profiles(tokens.user_id, profiles)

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
        import_agents = (
            [
                name
                for name in ("claude", "codex", "deepseek")
                if name in self.setup.agents and name in self.octomate.agents
            ]
            if self.setup and self.setup.history and self.setup.agents
            else []
        )
        will_import = bool(import_agents and self.setup and self.setup.history)
        handoff = {
            "url": url,
            "cookies": cookies,
            "configHome": str(config_home().resolve()),
            "importing": will_import,
        }
        if not will_import or self.setup is None or self.setup.history is None:
            with self.pipe:
                self.pipe.sendall(json.dumps(handoff).encode())
            return

        self.pipe.sendall(json.dumps(handoff).encode() + b"\n")
        self.import_task = asyncio.create_task(
            self.run_history_import(
                url, tokens.user_id, import_agents, self.setup.history, profiles
            )
        )


if __name__ == "__main__":
    pipe = socket.socket(fileno=3)
    pipe.set_inheritable(False)
    static_dir = Path(__file__).resolve().parents[1] / "app" / "dist"
    try:
        rediscover = sys.argv[1:] == ["--rediscover-agents"]
        with ExitStack() as stack:
            if not rediscover:
                stack.enter_context(single_replica())
                pipe.sendall(b'{"stage":"database"}\n')
                prepare_installation(static_dir)
            load_desktop_env()
            # Importing the factory reads the configuration created during setup.
            from octomate.app import config, create_app

            if not rediscover:
                upgrade_installation(config)
            username = sys.argv[1] if len(sys.argv) > 1 and not rediscover else None
            with asyncio.Runner() as runner:
                setup, probes = runner.run(
                    prepare_launch(
                        config, static_dir, pipe, username, rediscover=rediscover
                    )
                )
                if rediscover:
                    stack.enter_context(single_replica())
                else:
                    install_dependencies(config, pipe)
                pipe.sendall(b'{"stage":"service"}\n')
                app = create_app()
                app.providers.startup_probes = probes
                if app.agents:
                    stage = {"stage": "models", "ids": list(app.agents)}
                    pipe.sendall(json.dumps(stage).encode() + b"\n")
                runner.run(DesktopServer(app, pipe, setup).serve())
    except (
        ReplicaAlreadyRunning,
        DesktopUpgradeError,
        DesktopDependencyError,
    ) as error:
        with pipe:
            pipe.sendall(json.dumps({"error": str(error)}).encode())
        raise
