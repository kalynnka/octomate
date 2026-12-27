"""OpenSSH client configuration and the authenticated workspace ProxyCommand."""

import fcntl
import os
import shlex
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Thread
from typing import Annotated
from uuid import UUID

import httpx2
import typer
from websockets.exceptions import ConnectionClosed, WebSocketException
from websockets.sync.client import connect

from octomate_cli.auth import LoginRequired, LoginStore
from octomate_cli.config import cli_settings


def ssh_config(
    thread: UUID,
    url: Annotated[str | None, typer.Option(help="Octomate server origin.")] = None,
) -> None:
    """Print an OpenSSH host entry for a thread, creating the local identity once."""
    server = url or cli_settings().url
    if not server:
        raise typer.BadParameter("Provide --url or configure a server URL first.")
    try:
        typer.echo(host_config(LoginStore(server, ssh=True), thread))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise typer.BadParameter(str(error)) from None


def host_suffix(store: LoginStore) -> str:
    """Match Trunkline's first 128 bits of SHA-256 of the canonical API origin."""
    return f".{store.path.stem[:32]}.octomate.invalid"


def host_config(store: LoginStore, thread: UUID | None = None) -> str:
    identity = store.path.with_suffix(".ed25519")
    if any(char in str(identity) for char in '"\\\r\n$%*?[') or "\n" in sys.executable:
        raise ValueError(
            "The local installation path cannot be used in OpenSSH config."
        )
    with store.lock():
        if not identity.exists():
            subprocess.run(
                [
                    "ssh-keygen",
                    "-q",
                    "-t",
                    "ed25519",
                    "-C",
                    "octomate",
                    "-N",
                    "",
                    "-f",
                    identity,
                ],
                check=True,
                stdin=subprocess.DEVNULL,
            )
    proxy = shlex.join(
        [
            sys.executable,
            "-I",
            "-m",
            "octomate_cli.main",
            "habitat",
            "ssh-proxy",
            "--url",
            store.server,
        ]
    )
    # OpenSSH expands %n inside a shell command. Exclude single quotes from
    # the match so the original host stays inside one single-quoted argument.
    if thread is None:
        host = f'Host *{host_suffix(store)} "!*\'*"'
        target = "'%n'"
    else:
        host = f"Host octomate-{thread}\n    HostKeyAlias {store.path.stem}-{thread}"
        target = str(thread)
    return f"""{host}
    User octomate
    IdentityFile "{identity}"
    IdentitiesOnly yes
    IdentityAgent none
    ForwardAgent no
    BatchMode yes
    UserKnownHostsFile "{store.path.parent / "known_hosts"}"
    GlobalKnownHostsFile /dev/null
    StrictHostKeyChecking accept-new
    UpdateHostKeys no
    ProxyCommand {proxy.replace("%", "%%")} {target}"""


def install_ssh(store: LoginStore) -> None:
    """Register this origin once, ahead of any user Host defaults."""
    entry = host_config(store)
    config = Path.home() / ".ssh" / "config"
    config.parent.mkdir(mode=0o700, exist_ok=True)
    directory = store.path.parent
    include = f'Include "{directory}/*.conf"\n'.encode()
    with (directory / "config.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        original = config.read_bytes() if config.exists() else b""
        files = {store.path.with_suffix(".conf"): (entry + "\n").encode()}
        if include not in original.splitlines(keepends=True):
            if config.is_symlink():
                raise ValueError(
                    f"Cannot replace a symlink. Add {include.decode().strip()} at the top of {config}."
                )
            files[config] = include + original
        for path, content in files.items():
            with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
                temporary = Path(temp.name)
                temp.write(content)
            try:
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)


def ssh_proxy(target: str, url: Annotated[str, typer.Option()]) -> None:
    """Carry OpenSSH stdin and stdout over an OAuth-authenticated WebSocket."""
    try:
        store = LoginStore(url, ssh=True)
        name = target.removesuffix(host_suffix(store))
        if name.startswith(("macos.", "linux.")):
            name = name.partition(".")[2]
        thread = UUID(name)
        bearer = store.bearer()
        if bearer is None:
            raise LoginRequired("Authorize habitat access with `octomate login --ssh`.")
        fields = store.path.with_suffix(".ed25519.pub").read_text().split()
        if len(fields) < 2 or fields[0] != "ssh-ed25519":
            raise ValueError("Invalid Octomate SSH public key")
        public_key = " ".join(fields[:2])
        endpoint = store.server.replace("http", "ws", 1)
        with connect(
            f"{endpoint}/api/workspace/ssh?thread_id={thread}",
            additional_headers={
                "Authorization": f"Bearer {bearer.get_secret_value()}",
                "X-Octomate-SSH-Key": public_key,
            },
            compression=None,
            max_size=65536,
        ) as ws:

            def send() -> None:
                try:
                    while data := os.read(0, 65536):
                        ws.send(data)
                except ConnectionClosed:
                    return
                finally:
                    ws.close()

            Thread(target=send, daemon=True).start()
            for frame in ws:
                if not isinstance(frame, bytes):
                    raise ValueError("SSH requires binary frames")
                while frame:
                    frame = frame[os.write(1, frame) :]
    except (
        LoginRequired,
        ValueError,
        OSError,
        httpx2.HTTPError,
        WebSocketException,
    ) as error:
        typer.echo(f"SSH proxy failed: {error}", err=True)
        raise typer.Exit(1) from None
