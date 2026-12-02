"""Launch the two stdio endpoints and own the ZCode child lifetime."""

import asyncio
import os
import shutil
import socket
import ssl
import stat
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Literal

import certifi
import httpx2 as httpx
from acp.connection import Connection, StreamDirection, StreamEvent
from acp.core import DEFAULT_STDIO_BUFFER_LIMIT_BYTES
from acp.stdio import stdio_streams
from acp.transports import spawn_stdio_transport
from pydantic import JsonValue, ValidationError

from octomate_cli.tentacles.zcode.adapter import ZcodeAdapter
from octomate_cli.tentacles.zcode.auth import Builtin, CodingPlan, Credentials
from octomate_cli.tentacles.zcode.transport import ZcodeSender
from octomate_cli.tentacles.zcode.wire import Doctor


async def check_runtime(
    command: str, arguments: list[str], env: dict[str, str]
) -> None:
    """Reject missing or unqualified runtimes before starting the protocol bridge."""
    try:
        process = await asyncio.create_subprocess_exec(
            command,
            *arguments,
            "doctor",
            "--json",
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        raise ValueError(
            "Cannot execute ZCode; check the configured runtime command"
        ) from None
    try:
        async with asyncio.timeout(15):
            output, _ = await process.communicate()
    except TimeoutError:
        raise ValueError("ZCode runtime check timed out") from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode:
        raise ValueError(
            "ZCode doctor failed; check runtime arguments and dependencies"
        )
    try:
        Doctor.model_validate_json(output)
    except ValidationError:
        raise ValueError(
            "Unsupported ZCode runtime; this bridge requires Agent CLI 0.18.0 or 0.18.3"
        ) from None


async def serve(
    command: str | None,
    arguments: list[str],
    builtin_config: Path | None,
    account: Literal["bigmodel", "zai"] | None,
) -> None:
    desktop = Path("/Applications/ZCode.app/Contents/Resources")
    if command is None:
        command = shutil.which("zcode")
        if command is None:
            if not (desktop / "glm/zcode.cjs").is_file():
                raise ValueError("Install ZCode or provide --command and --arg")
            node = shutil.which("node")
            if node is None:
                raise ValueError("Install Node.js to run the ZCode desktop bundle")
            command = node
            arguments = [str(desktop / "glm/zcode.cjs"), *arguments]
            builtin_config = (
                builtin_config or desktop / "config/provider/zcode-builtin.json"
            )
    env = dict(os.environ)
    data_root = Path(env.get("ZCODE_DATA_BASE_DIR", str(Path.home())))
    env.setdefault("ZCODE_STORAGE_DIR", str(data_root / ".zcode"))
    proxy = (
        env.get("https_proxy")
        or env.get("HTTPS_PROXY")
        or env.get("http_proxy")
        or env.get("HTTP_PROXY")
    )
    if proxy:
        env.setdefault("ZCODE_HTTP_PROXY", proxy)
    env.setdefault("ZCODE_NO_PROXY", env.get("no_proxy", env.get("NO_PROXY", "")))
    if env.get("SSL_CERT_FILE"):
        env.setdefault("ZCODE_AGENT_CA_CERT", env["SSL_CERT_FILE"])
    if builtin_config is None and env.get("ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"):
        builtin_config = Path(env["ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"])
    if builtin_config is not None:
        try:
            Builtin.model_validate_json(builtin_config.read_bytes())
        except (OSError, ValidationError):
            raise ValueError(
                "Cannot read a valid ZCode builtin provider configuration"
            ) from None
        env["ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"] = str(builtin_config)
        env.setdefault(
            "ZCODE_PERSONAL_PROVIDER_CONFIG_FILE",
            str(data_root / ".zcode/v2/provider_config.json"),
        )
    await check_runtime(command, arguments, env)
    # SRT cannot access the macOS Keychain used by httpx2's default trust store.
    tls = ssl.create_default_context(
        cafile=env.get("SSL_CERT_FILE", certifi.where()), capath=env.get("SSL_CERT_DIR")
    )
    async with AsyncExitStack() as stack:
        http = await stack.enter_async_context(
            httpx.AsyncClient(timeout=30, verify=tls)
        )
        adapter = ZcodeAdapter()
        if account is not None:
            if builtin_config is None:
                raise ValueError(
                    "Coding Plan login requires --builtin-config or ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"
                )
            credentials = Path(
                env.get(
                    "ZCODE_CREDENTIALS_FILE",
                    str(data_root / ".zcode/v2/credentials.json"),
                )
            )
            adapter.account = CodingPlan(
                account, Credentials(credentials), http, builtin_config
            )
        reader, writer, _process = await stack.enter_async_context(
            spawn_stdio_transport(
                command,
                *arguments,
                "app-server",
                "--stdio",
                "--surface",
                "terminal",
                env=env,
                stderr=asyncio.subprocess.DEVNULL,
                limit=DEFAULT_STDIO_BUFFER_LIMIT_BYTES,
            )
        )
        pending_events = 0
        events_drained = asyncio.Event()

        def observe(event: StreamEvent) -> None:
            nonlocal pending_events
            if (
                event.direction == StreamDirection.INCOMING
                and event.message.get("method") == "session/event"
            ):
                pending_events += 1
                events_drained.clear()

        async def handle_backend(
            method: str, params: JsonValue | None, notification: bool
        ) -> JsonValue | None:
            nonlocal pending_events
            try:
                return await adapter.backend_message(method, params, notification)
            finally:
                if notification and method == "session/event":
                    pending_events -= 1
                    if pending_events == 0:
                        events_drained.set()

        backend = await stack.enter_async_context(
            Connection(
                handle_backend,
                writer,
                reader,
                sender_factory=ZcodeSender,
                listening=False,
            )
        )
        adapter.backend = backend
        backend.add_observer(observe)
        stdin = os.fstat(sys.stdin.fileno())
        stdout = os.fstat(sys.stdout.fileno())
        duplex = stat.S_ISSOCK(stdin.st_mode) and stdin == stdout
        if duplex:
            # Habitat residents may attach both descriptors to one socket.
            # Pipe transports monitor stdout for EOF and can consume stdin.
            endpoint = socket.socket(fileno=os.dup(sys.stdin.fileno()))
            client_reader, client_writer = await asyncio.open_connection(
                sock=endpoint, limit=DEFAULT_STDIO_BUFFER_LIMIT_BYTES
            )
            stack.push_async_callback(client_writer.wait_closed)
            stack.callback(client_writer.close)
        else:
            client_reader, client_writer = await stdio_streams(
                limit=DEFAULT_STDIO_BUFFER_LIMIT_BYTES
            )
        client = await stack.enter_async_context(
            Connection(adapter.handle, client_writer, client_reader, listening=False)
        )
        adapter.client = client

        async def monitor() -> None:
            try:
                await backend.main_loop()
                if pending_events:
                    await events_drained.wait()
            finally:
                adapter.disconnected(
                    "ZCode app-server stream disconnected during the turn"
                )

        watcher = asyncio.create_task(monitor())
        try:
            await client.main_loop()
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            adapter.disconnected()
