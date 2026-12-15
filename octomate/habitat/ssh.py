"""Serve one Remote-SSH connection on the habitat's inherited pipes."""

import asyncio
import os
import socket
import sys
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile

import anyio
import asyncssh


def host_key() -> asyncssh.SSHKey:
    path = Path.home() / ".octomate" / "ssh_host_ed25519_key"
    if not path.exists():
        path.parent.mkdir(mode=0o700, exist_ok=True)
        # Concurrent first connections must see the same complete key.
        with NamedTemporaryFile(dir=path.parent) as temp:
            temp.write(
                asyncssh.generate_private_key("ssh-ed25519").export_private_key()
            )
            temp.flush()
            with suppress(FileExistsError):
                os.link(temp.name, path)
    return asyncssh.read_private_key(path)


class HabitatServer(asyncssh.SSHServer):
    def __init__(self, key: asyncssh.SSHKey, runtime: Path) -> None:
        self.key: asyncssh.SSHKey = key
        self.runtime: Path = runtime

    def public_key_auth_supported(self) -> bool:
        return True

    def validate_public_key(self, username: str, key: asyncssh.SSHKey) -> bool:
        return username == "octomate" and key == self.key

    def unix_connection_requested(self, dest_path: str) -> bool:
        path = Path(dest_path)
        return path.parent == self.runtime and path.resolve().parent == self.runtime


class HabitatSFTPServer(asyncssh.SFTPServer):
    def exit(self) -> None:
        # OpenSSH scp treats a missing subsystem exit status as a failed upload.
        self.channel.exit(0)


async def run_command(session: asyncssh.SSHServerProcess[bytes]) -> None:
    args = ("-c", session.command) if session.command is not None else ()
    child = await asyncio.create_subprocess_exec(
        "/bin/sh",
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        await session.redirect(stdin=child.stdin)
        async with asyncio.TaskGroup() as tasks:
            for reader, writer in (
                (child.stdout, session.stdout),
                (child.stderr, session.stderr),
            ):
                if reader is None:
                    raise RuntimeError("SSH command output pipe is unavailable")
                tasks.create_task(copy_output(reader, writer))
            status = await child.wait()
        session.exit(status if status >= 0 else 128 - status)
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


async def copy_output(
    reader: asyncio.StreamReader, writer: asyncssh.SSHWriter[bytes]
) -> None:
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()


async def serve(key: asyncssh.SSHKey, runtime: Path) -> None:
    # AsyncSSH expects one connected socket, while the provider supplies separate pipes.
    server, relay = socket.socketpair()
    loop = asyncio.get_running_loop()
    relay.setblocking(False)

    async def receive() -> None:
        while True:
            await anyio.wait_readable(0)
            data = os.read(0, 65536)
            if not data:
                relay.shutdown(socket.SHUT_WR)
                return
            await loop.sock_sendall(relay, data)

    async def send() -> None:
        while data := await loop.sock_recv(relay, 65536):
            while data:
                data = data[await asyncio.to_thread(os.write, 1, data) :]

    with server, relay:
        async with asyncio.TaskGroup() as tasks:
            incoming = tasks.create_task(receive())
            tasks.create_task(send())
            connection = await asyncssh.run_server(
                server,
                server_factory=lambda: HabitatServer(key, runtime),
                server_host_keys=[host_key()],
                process_factory=run_command,
                sftp_factory=HabitatSFTPServer,
                encoding=None,
                agent_forwarding=False,
                allow_pty=False,
            )
            await connection.wait_closed()
            incoming.cancel()


if __name__ == "__main__":
    directory = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "octomate-ssh"
    directory.mkdir(mode=0o700, exist_ok=True)
    os.environ["XDG_RUNTIME_DIR"] = os.environ["TMPDIR"] = str(directory)
    asyncio.run(serve(asyncssh.import_public_key(sys.argv[1]), directory))
