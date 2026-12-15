"""OpenSSH client configuration and the authenticated workspace ProxyCommand."""

import os
import shlex
import subprocess
import sys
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
        store = LoginStore(server, ssh=True)
        identity = store.path.with_suffix(".ed25519")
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
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise typer.BadParameter(str(error)) from None
    proxy = shlex.join(
        [
            sys.executable,
            "-I",
            "-m",
            "octomate_cli.main",
            "habitat",
            "ssh-proxy",
            str(thread),
            "--url",
            store.server,
        ]
    )
    typer.echo(f"""Host octomate-{thread}
    User octomate
    IdentityFile "{identity}"
    IdentitiesOnly yes
    IdentityAgent none
    ForwardAgent no
    BatchMode yes
    HostKeyAlias {store.path.stem}-{thread}
    UserKnownHostsFile "{store.path.parent / "known_hosts"}"
    GlobalKnownHostsFile /dev/null
    StrictHostKeyChecking accept-new
    UpdateHostKeys no
    ProxyCommand {proxy.replace("%", "%%")}""")


def ssh_proxy(thread: UUID, url: Annotated[str, typer.Option()]) -> None:
    """Carry OpenSSH stdin and stdout over an OAuth-authenticated WebSocket."""
    try:
        store = LoginStore(url, ssh=True)
        bearer = store.bearer()
        if bearer is None:
            raise LoginRequired("Authorize habitat access with `octomate login --ssh`.")
        fields = store.path.with_suffix(".ed25519.pub").read_text().split()
        if len(fields) < 2 or fields[0] != "ssh-ed25519":
            raise ValueError("Invalid Octomate SSH public key")
        public_key = " ".join(fields[:2])
        endpoint = store.server.replace("http", "ws", 1)
        with connect(
            f"{endpoint}/api/threads/{thread}/workspace/ssh",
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
