"""One `dsh web` child: spawn it, confirm its URL from the banner, kill it with us.

Native servers bind loopback; hosted servers bind their routed interface so the
habitat can publish them to core. Authenticated harnesses
log their launch URL once at INFO. The returned base URL and subsequent
diagnostics omit the token.
Extension configuration lives in a fresh private home. Settings, credentials,
sessions and attachments use explicit paths under the native DSH home. DSH's
session write leases prevent concurrent writers to a shared session.

The CLI version check is advisory. Required Remote operations determine
compatibility because development checkouts can change their protocol without
changing the package version.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import socket
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

import anyio
from anyio.abc import ByteStream
from anyio.streams.buffered import BufferedByteReceiveStream
from pydantic import HttpUrl, SecretStr

from octomate.habitat import (
    HabitatError,
    HostedHabitat,
    ManagedHabitat,
    PublishedHabitat,
)
from octomate.habitat.base import ProxidCredential
from octomate.mcp.gateway import CONVERSATION_HEADER
from tentacles.deepseek.schema import (
    DeepseekMcpConnection,
    DrivenConfigPatch,
    DrivenInsertPatch,
    WorkspaceConfig,
    WorkspacePlugin,
)

if TYPE_CHECKING:
    from openai import AsyncOpenAI
    from pydantic_ai.providers import Provider

logger = logging.getLogger(__name__)

# The banner `dsh web` prints once its `/api` route owner is mounted. Upstream
# treats the line as a readiness contract, not a courtesy: it is held until the
# plugin tree settles, so a supervisor may RPC the moment it sees it. Waiting
# for it is how we know the server is ready, and the URL it carries is the one
# the server actually bound.
BANNER = re.compile(r"dsh web:\s*(https?://\S+)")

# commander's refusal, printed to stderr by a dsh whose `web` command does not
# know an option, just before it exits without serving.
UNKNOWN_OPTION = re.compile(r"unknown option '([^']+)'")

# `dsh web` opens a browser tab on every start. For a harness octomate spawned,
# that is a window nobody asked for on a machine nobody may be sitting at.
NO_OPEN = "--no-open"

STOP_ESCALATE_SECONDS = 5.0
TESTED_DSH_VERSION = "0.3.0-rc.4"
DIAGNOSTIC_LINES = 24
DIAGNOSTIC_WIDTH = 500
TOKEN_QUERY = re.compile(r"([?&]token=)[^\s&#]+")


class HarnessOptionUnsupportedError(RuntimeError):
    """`dsh web` refused an option and exited without serving.

    `option` is the flag it named, which is the whole point of the type: it
    separates our own `--no-open` — droppable, since dropping it costs only a
    browser tab — from a flag the operator put in `extra_args`, which is theirs
    to fix and not ours to silently discard.
    """

    option: str

    def __init__(self, option: str) -> None:
        super().__init__(f"dsh web does not know the option {option}")
        self.option = option


@dataclass
class DeepseekProcess:
    """The owned `dsh web` child, from spawn through readiness to shutdown."""

    executable: str
    port: int
    extra_args: list[str]
    dsh_home: Path
    ready_timeout: float
    settings_home: Path | None = None  # Native configuration outside owned sessions.
    browser_url: HttpUrl | None = None
    habitat: ManagedHabitat | None = None
    cwd: str | None = None
    additional_dirs: tuple[str, ...] = ()
    tmp_dir: PurePosixPath | None = None
    env: dict[str, str] = field(default_factory=dict)
    provider: Provider[AsyncOpenAI] | None = field(default=None, repr=False)
    mcp: DeepseekMcpConnection | None = field(default=None, repr=False)
    guest_task: asyncio.Task[None] | None = field(default=None, init=False)
    guest_stop: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    process: asyncio.subprocess.Process | None = field(default=None, init=False)
    relays: list[asyncio.Task[None]] = field(default_factory=list, init=False)
    unknown_option: str | None = field(default=None, init=False)
    launch_token: SecretStr | None = field(default=None, init=False, repr=False)
    # Fresh extension configuration; durable settings and sessions use dsh_home.
    runtime_home: TemporaryDirectory[str] | None = field(default=None, init=False)

    diagnostics: deque[str] = field(
        default_factory=lambda: deque(maxlen=DIAGNOSTIC_LINES), init=False, repr=False
    )
    diagnostic_head: list[str] = field(default_factory=list, init=False, repr=False)
    diagnostic_count: int = field(default=0, init=False)

    def child_environment(self) -> dict[str, str]:
        """Keep provider/tool configuration, without exporting Octomate server settings."""
        return {
            key: value
            for key, value in os.environ.items()
            if not key.upper().startswith("OCTOMATE_")
        }

    async def check_version(self) -> None:
        probe = await asyncio.create_subprocess_exec(
            self.executable,
            "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=self.child_environment(),
        )
        try:
            output, _ = await asyncio.wait_for(probe.communicate(), 10)
        except BaseException:
            if probe.returncode is None:
                probe.kill()
            await probe.wait()
            raise
        version = output.decode(errors="replace").strip()
        if (
            probe.returncode != 0
            or re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][\w.-]+)?", version) is None
        ):
            logger.warning(
                "Could not determine dsh version; tested with %s. Continuing startup.",
                TESTED_DSH_VERSION,
            )
        elif version != TESTED_DSH_VERSION:
            logger.warning(
                "dsh version %s differs from Octomate's tested version %s; continuing startup",
                version,
                TESTED_DSH_VERSION,
            )
        else:
            logger.info(
                "dsh version %s matches Octomate's tested release; checking Remote API compatibility",
                version,
            )

    async def start(self) -> HttpUrl:
        """Spawn `dsh web` and return its base URL once the banner lands.

        `--no-open` is offered first and dropped only when this dsh refuses it,
        which costs one failed spawn against an old dsh and nothing against a
        current one. A refusal naming any other flag propagates: it came from
        `extra_args`, starting again without *our* flag would not fix it, and
        the retry would only hide the real error behind a second identical
        failure.
        """
        if self.provider is not None:
            self.env = {
                **self.env,
                "DEEPSEEK_BASE_URL": self.provider.base_url.rstrip("/") + "/anthropic",
            }
        if self.habitat is not None and self.habitat.mode == "hosted":
            endpoint: asyncio.Future[HttpUrl] = (
                asyncio.get_running_loop().create_future()
            )
            self.guest_stop.clear()
            self.guest_task = asyncio.create_task(
                self.run_guest(self.habitat, endpoint)
            )
            try:
                return await asyncio.wait_for(
                    asyncio.shield(endpoint), self.ready_timeout
                )
            except BaseException:
                endpoint.cancel()
                self.guest_task.cancel()
                await asyncio.gather(self.guest_task, return_exceptions=True)
                raise
        try:
            await self.check_version()
            try:
                return await self.launch(suppress_browser=True)
            except HarnessOptionUnsupportedError as error:
                if error.option != NO_OPEN:
                    raise
            logger.warning(
                "this dsh does not know %s; starting it again without it, so a browser tab will be opened",
                NO_OPEN,
            )
            return await self.launch(suppress_browser=False)
        except BaseException:
            await self.stop()
            raise

    async def run_guest(
        self, habitat: HostedHabitat, endpoint: asyncio.Future[HttpUrl]
    ) -> None:
        """Keep the guest process and its port mapping in one owning task."""
        try:
            if not isinstance(habitat, PublishedHabitat):
                raise HabitatError("Hosted DSH requires TCP port publishing")
            launcher = await asyncio.to_thread(
                Path(__file__).with_name("guest.py").read_text
            )
            credential = None
            env = self.env
            if self.provider is not None:
                credential = ProxidCredential(
                    endpoints=(HttpUrl(env["DEEPSEEK_BASE_URL"] + "/v1/messages"),),
                    key=SecretStr(self.provider.client.api_key),
                )
                env = {**env, "DEEPSEEK_API_KEY": credential.placeholder}
            async with habitat.resident(
                "python",
                "-c",
                launcher,
                self.executable,
                "web",
                *self.extra_args,
                "--",
                "--port",
                "0",
                NO_OPEN,
                *(
                    ["--trusted-host", urlsplit(str(self.browser_url)).netloc]
                    if self.browser_url is not None
                    else []
                ),
                workdir=str(self.dsh_home.parent),
                env=env,
                credential=credential,
                stderr=self.capture_diagnostic,
            ) as stream:
                stdout = BufferedByteReceiveStream(stream)
                try:
                    await self.connect_guest(habitat, stream, stdout, endpoint)
                finally:
                    await self.finish_guest(
                        stream, asyncio.create_task(self.drain_guest(stdout))
                    )
        except BaseException as error:
            self.log_startup_output()
            if isinstance(error, anyio.EndOfStream | anyio.IncompleteRead):
                error = RuntimeError(
                    "dsh web exited before reporting its guest URL; check startup output"
                )
            if not endpoint.done():
                endpoint.set_exception(error)
            else:
                raise

    async def connect_guest(
        self,
        habitat: PublishedHabitat,
        stream: ByteStream,
        stdout: BufferedByteReceiveStream,
        endpoint: asyncio.Future[HttpUrl],
    ) -> None:
        """Read readiness before publishing the authenticated HTTP/WebSocket endpoint."""
        await stream.send(
            self.driven_patch(self.dsh_home).model_dump_json().encode() + b"\n"
        )
        while True:
            line = (await stdout.receive_until(b"\n", 65536)).decode(errors="replace")
            match = BANNER.search(line)
            if match is not None:
                break
            self.capture_diagnostic(line)
        launch_url = HttpUrl(match.group(1))
        token = dict(launch_url.query_params()).get("token")
        self.launch_token = SecretStr(token) if token else None
        if launch_url.port is None:
            raise RuntimeError("DSH did not report its guest listener port")
        async with habitat.publish(launch_url.port) as address:
            endpoint.set_result(HttpUrl(address))
            relay = asyncio.create_task(self.drain_guest(stdout))
            try:
                await self.guest_stop.wait()
            finally:
                relay.cancel()
                await asyncio.gather(relay, return_exceptions=True)

    async def finish_guest(self, stream: ByteStream, relay: asyncio.Task[None]) -> None:
        """Signal EOF and let the guest supervisor reap DSH before detaching."""
        with anyio.CancelScope(shield=True):
            try:
                # An exited supervisor has already closed its end of the socket.
                with contextlib.suppress(OSError, anyio.BrokenResourceError):
                    await stream.send_eof()
                await asyncio.wait_for(relay, 5)
            finally:
                relay.cancel()
                await asyncio.gather(relay, return_exceptions=True)

    async def drain_guest(self, stdout: BufferedByteReceiveStream) -> None:
        try:
            while True:
                self.capture_diagnostic(
                    (await stdout.receive_until(b"\n", 65536)).decode(errors="replace")
                )
        except anyio.EndOfStream, anyio.IncompleteRead:
            return

    async def relay_workspace(
        self, habitat: ManagedHabitat, cwd: str, endpoint: socket.socket
    ) -> None:
        """Carry DSH's execution-host stream over a single confined REH process."""
        command = habitat.workspace_command(
            (
                "/usr/local/bin/node",
                "/usr/local/lib/octomate/dsh-exec-host.mjs",
                "serve",
                "--stdio",
                "--ripgrep",
                "/usr/bin/rg",
            ),
            cwd=cwd,
            additional_dirs=self.additional_dirs,
            tmp_dir=self.tmp_dir,
        )
        loop = asyncio.get_running_loop()
        endpoint.setblocking(False)

        async def send() -> None:
            while data := await loop.sock_recv(endpoint, 65536):
                await remote.send(data)
            await remote.send_eof()

        try:
            first = await loop.sock_recv(endpoint, 65536)
            if not first:
                return
            async with (
                habitat.resident(*command, workdir=cwd) as remote,
                asyncio.TaskGroup() as tasks,
            ):
                await remote.send(first)
                sender = tasks.create_task(send())
                async for chunk in remote:
                    await loop.sock_sendall(endpoint, chunk)
                sender.cancel()
        except HabitatError as error:
            raise HabitatError(
                "DSH workspace connection failed. Check that the sandbox image "
                "includes a compatible DSH execution daemon."
            ) from error
        finally:
            endpoint.close()

    async def launch(self, *, suppress_browser: bool) -> HttpUrl:
        """One spawn attempt, up to the banner.

        A private home excludes native profile and home-level plugin patches.
        Explicit paths share only settings, credentials, sessions and attachments.
        A dsh that exits or stays silent past `ready_timeout`
        fails the attempt rather than being retried: a broken install is a
        broken install, and the one retry `start` does make is for a refused
        option, not for a dsh that cannot run.
        """
        self.diagnostics.clear()
        self.diagnostic_head.clear()
        self.diagnostic_count = 0
        self.unknown_option = None
        self.launch_token = None
        if self.habitat is not None and not self.habitat.host_executables:
            if self.cwd is None:
                raise ValueError(
                    "Remote DSH workspace requires a guest working directory"
                )
            parent, child = socket.socketpair()
            try:
                with child:
                    process = await self.spawn(
                        suppress_browser=suppress_browser, fd=child.fileno()
                    )
            except BaseException:
                parent.close()
                raise
            relay = self.relay_workspace(self.habitat, self.cwd, parent)
            self.relays.append(asyncio.create_task(relay))
        else:
            process = await self.spawn(suppress_browser=suppress_browser)
        self.process = process
        stdout, stderr = process.stdout, process.stderr
        if stdout is None or stderr is None:
            raise RuntimeError("dsh web subprocess was spawned without pipes")
        # Drain stderr from the first byte: a chatty dsh must not fill the pipe
        # and stall behind a banner nobody can read.
        self.relays.append(asyncio.create_task(self.watch_stderr(stderr)))
        try:
            base_url = await asyncio.wait_for(
                self.read_banner(process, stdout), self.ready_timeout
            )
        except TimeoutError:
            await self.stop()
            self.log_startup_output()
            raise RuntimeError(
                f"dsh web did not report its URL within {self.ready_timeout:g}s"
            ) from None
        except BaseException:
            await self.stop()
            raise
        self.relays.append(asyncio.create_task(self.relay_stdout(stdout)))
        return base_url

    async def spawn(
        self, *, suppress_browser: bool, fd: int | None = None
    ) -> asyncio.subprocess.Process:
        self.runtime_home = await asyncio.to_thread(
            lambda: TemporaryDirectory(prefix="octomate-dsh-")
        )
        shared_home = await asyncio.to_thread(self.dsh_home.resolve)
        runtime = Path(self.runtime_home.name)
        patch = runtime / "driven.json"
        await asyncio.to_thread(
            patch.write_text,
            self.driven_patch(shared_home, fd).model_dump_json(),
        )
        return await asyncio.create_subprocess_exec(
            self.executable,
            "web",
            *self.extra_args,
            "--patch",
            str(patch),
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
            *(
                ["--trusted-host", urlsplit(str(self.browser_url)).netloc]
                if self.browser_url is not None
                else []
            ),
            *([NO_OPEN] if suppress_browser else []),
            pass_fds=() if fd is None else (fd,),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={
                **self.child_environment(),
                # Workspace mode runs DSH and Node on the host. Only tools use the sandbox PATH.
                **{key: value for key, value in self.env.items() if key != "PATH"},
                **(
                    {"DEEPSEEK_API_KEY": self.provider.client.api_key}
                    if self.provider
                    else {}
                ),
                "DSH_HOME": str(runtime),
            },
        )

    def driven_patch(
        self, shared_home: Path, fd: int | None = None
    ) -> DrivenConfigPatch:
        """Isolate extensions while keeping durable data in the runtime home."""
        remote = (
            self.habitat is not None
            and self.habitat.mode == "workspace"
            and not self.habitat.host_executables
        )
        patch = DrivenConfigPatch(
            [
                {
                    "id": "session-persistence-jsonl",
                    "config": {"root": shared_home / "sessions"},
                },
                {"id": "attachment-local", "config": {"dshHome": shared_home}},
                {
                    "id": "sandbox",
                    "name": "@deepseek-ai/dsh-sandbox-local",
                    "disabled": False,
                    "config": {
                        "runnerCommand": [],
                        "runnerFailureSignatures": [],
                    },
                },
                {
                    "id": "sandbox-policy",
                    "name": "@deepseek-ai/dsh-sandbox-policy",
                    "disabled": False,
                    "config": {
                        "mode": "workspace-write",
                        "additionalWritableRoots": []
                        if remote
                        else list(self.additional_dirs),
                    },
                },
                {
                    "id": "bash-sandbox",
                    "name": "@deepseek-ai/dsh-bash-sandbox",
                    "disabled": os.name == "nt",
                },
                {
                    "id": "pwsh-sandbox",
                    "name": "@deepseek-ai/dsh-pwsh-sandbox",
                    "disabled": os.name != "nt",
                },
                {
                    "id": "fs-sandbox",
                    "name": "@deepseek-ai/dsh-fs-sandbox",
                    "disabled": False,
                },
                {
                    "id": "approval",
                    "name": "@deepseek-ai/dsh-user-approval",
                    "disabled": False,
                    "config": {"policy": "ask"},
                },
                {
                    "id": "permission",
                    "name": "@deepseek-ai/dsh-permission-presets",
                    "disabled": False,
                    "config": {
                        "presets": {
                            "read-only": {
                                "sandbox": "read-only",
                                "approval": "ask",
                            },
                            "workspace-write": {
                                "sandbox": "workspace-write",
                                "approval": "ask",
                            },
                            "danger-full-access": {
                                "sandbox": "danger-full-access",
                                "approval": "never",
                            },
                        },
                    },
                },
                {"id": "hmr", "disabled": True},
                {"id": "plugin-manager", "disabled": True},
                {"id": "tool-plugin-manager", "disabled": True},
                # Presets must not expose profile-management tools whose
                # host service is disabled in this managed process.
                {
                    "id": "agent-preset-registry",
                    "isolate": {"profileContext": True},
                },
            ]
        )
        if self.provider is None:
            settings_home = self.settings_home or shared_home
            patch.root[:0] = [
                {"id": "settings", "config": {"path": settings_home / "settings.yaml"}},
                {
                    "id": "credentials",
                    "config": {"path": settings_home / ".credentials.yaml"},
                },
            ]
        if self.mcp is not None:
            if (
                self.habitat is not None
                and self.habitat.mode == "hosted"
                and self.mcp.bearer is not None
            ):
                raise ValueError("A hosted DSH process cannot receive a Core bearer")
            patch.root.append(
                {
                    "insert": [
                        {
                            "id": "octomate-mcp",
                            "name": "@deepseek-ai/dsh-mcp-client",
                            "config": {
                                "serverName": "octomate",
                                "transport": "streamable-http",
                                "url": self.mcp.url,
                                "headers": {
                                    "Authorization": f"Bearer {self.mcp.bearer.get_secret_value()}",
                                    CONVERSATION_HEADER: str(self.mcp.conversation_id),
                                }
                                if self.mcp.bearer is not None
                                else {},
                                "failOnStartupError": True,
                            },
                        }
                    ]
                }
            )
        if self.habitat is not None and self.habitat.mode == "workspace":
            habitat = self.habitat
            executable = shutil.which(self.executable)
            if executable is None:
                raise RuntimeError("Configured DSH executable was not found")
            executable = str(Path(executable).resolve())
            if remote:
                if fd is None or self.cwd is None:
                    raise HabitatError("Remote workspace requires a DSH execution host")
                patch.root.append(
                    {
                        "insert": [
                            {
                                "id": "remote-workspace",
                                "name": Path(__file__).with_name(
                                    "workspace-client.mjs"
                                ),
                                "config": {
                                    "fd": fd,
                                    "executable": executable,
                                    "additional_dirs": self.additional_dirs,
                                },
                            },
                        ]
                    }
                )
                return patch
            root = self.cwd or str(habitat.host_path)
            plugin = Path(__file__).with_name("workspace.mjs")
            plugins: DrivenInsertPatch = {"insert": []}
            for entry in patch.root:
                if "insert" in entry:
                    continue
                if entry["id"] == "sandbox-policy":
                    entry["config"]["workspaceRoot"] = root
                if (
                    entry["id"] == "sandbox"
                    or entry["id"] == "bash-sandbox"
                    or entry["id"] == "fs-sandbox"
                ):
                    entry["disabled"] = True
            for capability in ("sandbox", "shell", "fs"):
                plugins["insert"].append(
                    WorkspacePlugin(
                        id="workspace-sandbox"
                        if capability == "sandbox"
                        else "workspace-shell"
                        if capability == "shell"
                        else "workspace-fs",
                        name=plugin,
                        config=WorkspaceConfig(
                            capability=capability,
                            executable=executable,
                            node=str(habitat.reh_directory / "node"),
                            command=habitat.command_prefix(tmp_dir=self.tmp_dir),
                            root=root,
                            additional_dirs=self.additional_dirs,
                        ),
                    )
                )
            patch.root.append(plugins)
        return patch

    async def read_banner(
        self, process: asyncio.subprocess.Process, stdout: asyncio.StreamReader
    ) -> HttpUrl:
        workspace_ready = self.habitat is None or self.habitat.host_executables
        while line_bytes := await stdout.readline():
            line = line_bytes.decode(errors="replace").rstrip()
            if line == "octomate: workspace ready":
                workspace_ready = True
                continue
            match = BANNER.search(line)
            if match is not None:
                if not workspace_ready:
                    raise HabitatError("DSH started without its remote workspace")
                launch_url = HttpUrl(match.group(1))
                token = dict(launch_url.query_params()).get("token")
                self.launch_token = SecretStr(token) if token else None
                parts = urlsplit(str(launch_url))
                if self.browser_url is not None:
                    browser_parts = urlsplit(str(self.browser_url))
                    launch_url = HttpUrl(
                        urlunsplit(browser_parts._replace(query=parts.query))
                    )
                logger.info("dsh web: %s", launch_url)
                return HttpUrl(urlunsplit(parts._replace(query="", fragment="")))
            if line:
                self.capture_diagnostic(line)
        code = await process.wait()
        # A refusal lands on stderr, whose relay can still be mid-line when
        # stdout closes: let it finish before deciding why the child died.
        await asyncio.gather(*self.relays)
        if self.unknown_option is not None:
            raise HarnessOptionUnsupportedError(self.unknown_option)
        self.log_startup_output()
        raise RuntimeError(f"dsh web exited before reporting a URL (code {code})")

    async def watch_stderr(self, stderr: asyncio.StreamReader) -> None:
        """Relay stderr, keeping the flag named by commander's refusal line —
        the one signal separating a dsh too old for an option from a dsh that
        is simply broken."""
        while line_bytes := await stderr.readline():
            line = line_bytes.decode(errors="replace").rstrip()
            if not line:
                continue
            self.capture_diagnostic(line)
            match = UNKNOWN_OPTION.search(line)
            if match is not None:
                self.unknown_option = match.group(1)

    async def relay_stdout(self, stdout: asyncio.StreamReader) -> None:
        while line_bytes := await stdout.readline():
            line = line_bytes.decode(errors="replace").rstrip()
            if line:
                self.capture_diagnostic(line)

    def capture_diagnostic(self, line: str) -> None:
        line = TOKEN_QUERY.sub(r"\1<redacted>", line)
        logger.debug("dsh: %s", line)
        if len(self.diagnostic_head) < 4:
            self.diagnostic_head.append(line[:DIAGNOSTIC_WIDTH])
        else:
            self.diagnostics.append(line[:DIAGNOSTIC_WIDTH])
        self.diagnostic_count += 1

    def log_startup_output(self) -> None:
        """What a dsh printed before failing to serve is the diagnosis, so it
        goes out as a log record of its own under the tentacle's tag — not
        folded into the exception, where it would render as part of a Python
        traceback it has nothing to do with."""
        if not self.diagnostic_count:
            return
        omitted = (
            self.diagnostic_count - len(self.diagnostic_head) - len(self.diagnostics)
        )
        lines = [
            *self.diagnostic_head,
            *(
                [f"({omitted} earlier lines omitted; full output at DEBUG)"]
                if omitted
                else []
            ),
            *self.diagnostics,
        ]
        logger.error("dsh web output before its start failed:\n%s", "\n".join(lines))

    async def stop(self) -> None:
        """SIGTERM, escalating to SIGKILL — a dsh that ignores the term still
        must not outlive octomate. A SIGKILLed octomate does orphan the child
        (dsh has no parent-liveness flag); that residual risk is documented,
        not solved here."""
        if self.guest_task is not None:
            self.guest_stop.set()
            await self.guest_task
            self.guest_task = None
            self.launch_token = None
        for task in self.relays:
            task.cancel()
        relays, self.relays = self.relays, []
        self.launch_token = None
        process = self.process
        self.process = None
        if process is not None and process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), STOP_ESCALATE_SECONDS)
            except TimeoutError:
                process.kill()
                await process.wait()
        if self.runtime_home is not None:
            await asyncio.to_thread(self.runtime_home.cleanup)
            self.runtime_home = None
        for task in relays:
            with contextlib.suppress(asyncio.CancelledError):
                await task
