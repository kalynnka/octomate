"""Fetch public skill repositories inside a disposable native OS sandbox."""

import asyncio
import json
import os
import platform
import signal
from contextlib import suppress
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote

import anyio
import httpx2
from fastmcp import Skill
from httpcore2 import AsyncNetworkStream, NetworkError
from pydantic import AliasPath, BaseModel, Field, ValidationError

from octomate.mcp.transport import PublicMcpNetwork


class GitHubRepository(BaseModel):
    description: str | None = Field(
        validation_alias=AliasPath("payload", "sidebarAbout", "description"),
        description="Repository owner's published About summary, when provided.",
    )


class GitHubRepositoryPage(HTMLParser):
    reading: bool
    data: list[str]

    def __init__(self) -> None:
        super().__init__()
        self.reading = False
        self.data = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.reading = (
            tag == "script" and ("data-target", "react-app.embeddedData") in attrs
        )

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self.reading = False

    def handle_data(self, data: str) -> None:
        if self.reading:
            self.data.append(data)


@dataclass(frozen=True)
class GitFile:
    path: str
    mode: str
    oid: str
    size: int


@dataclass
class GitFetchState:
    root: Path
    received: int = 0  # Aggregate upstream bytes for this installation.


class GitSkillFetcher:
    def sandbox(self, state: GitFetchState) -> list[str]:
        """Expose OS tools and one scratch directory, with no direct networking."""
        if platform.system() == "Darwin":
            paths = [
                "/usr",
                "/bin",
                "/System/Library",
                "/System/Volumes/Preboot/Cryptexes/OS",
                "/Library/Developer/CommandLineTools",
            ]
            reads = " ".join(f"(subpath {json.dumps(path)})" for path in paths)
            root = json.dumps(str(state.root))
            socket = json.dumps(str(state.root / "proxy.sock"))
            policy = (
                "(version 1)(deny default)"
                "(allow process-exec process-fork sysctl-read)"
                "(allow signal (target same-sandbox))"
                "(allow file-read-metadata)"
                f"(allow file-read* {reads} (subpath {root})"
                ' (literal "/") (literal "/dev/null") (literal "/dev/urandom")'
                ' (literal "/private/etc/ssl/cert.pem")'
                ' (literal "/private/etc/ssl/openssl.cnf"))'
                f'(allow file-write* (subpath {root}) (literal "/dev/null"))'
                f"(allow network-outbound (remote unix-socket (path-literal {socket})))"
            )
            return ["/usr/bin/sandbox-exec", "-p", policy]
        if platform.system() != "Linux":
            raise ValueError(
                "Skill fetching requires macOS Seatbelt or Linux Bubblewrap"
            )
        args = [
            "bwrap",
            "--unshare-all",
            "--die-with-parent",
            "--new-session",
            "--cap-drop",
            "ALL",
        ]
        for path in ("/usr", "/bin", "/lib", "/lib64", "/etc/ssl/certs"):
            if Path(path).exists():
                args.extend(["--ro-bind", path, path])
        return [
            *args,
            "--dev",
            "/dev",
            "--bind",
            str(state.root),
            str(state.root),
            "--remount-ro",
            "/",
        ]

    async def run(
        self,
        state: GitFetchState,
        args: list[str],
        data: bytes = b"",
        limit: int = 17 * 1024 * 1024,
    ) -> bytes:
        """Bound subprocess output and kill the process group on cancellation."""
        git = (
            "/Library/Developer/CommandLineTools/usr/bin/git"
            if platform.system() == "Darwin"
            else "/usr/bin/git"
        )
        # Git decodes the proxy host but drops its path before calling libcurl.
        proxy = "socks5h://localhost" + quote(str(state.root / "proxy.sock"), safe="")
        command = [
            *self.sandbox(state),
            git,
            "-c",
            "credential.helper=",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "protocol.allow=never",
            "-c",
            "protocol.https.allow=always",
            "-c",
            "http.followRedirects=false",
            "-c",
            "http.sslVerify=true",
            "-c",
            f"http.proxy={proxy}",
            "-c",
            "fetch.unpackLimit=0",
            "-c",
            "gc.auto=0",
            "-c",
            "maintenance.auto=false",
            *args,
        ]
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=state.root,
                env={
                    "PATH": "/usr/bin:/bin",
                    "HOME": str(state.root),
                    "TMPDIR": str(state.root),
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": "/dev/null",
                    "GIT_TERMINAL_PROMPT": "0",
                    "OPENSSL_CONF": "/dev/null",
                    "GIT_SSL_CAINFO": "/etc/ssl/cert.pem"
                    if platform.system() == "Darwin"
                    else "/etc/ssl/certs/ca-certificates.crt",
                    "LC_ALL": "C",
                },
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
        except FileNotFoundError as error:
            raise ValueError(
                "Install Git and the platform's native sandbox (Bubblewrap on Linux)"
            ) from error
        try:
            if process.stdin is None or process.stdout is None:
                raise RuntimeError("Git subprocess pipes were not created")
            with suppress(BrokenPipeError, ConnectionResetError):
                process.stdin.write(data)
                await process.stdin.drain()
            process.stdin.close()
            output = bytearray()
            while chunk := await process.stdout.read(65536):
                if len(output) + len(chunk) > limit:
                    raise ValueError("Skill fetch exceeded its output budget")
                output.extend(chunk)
            code = await process.wait()
            if state.received > 64 * 1024 * 1024:
                raise ValueError("Skill fetch exceeded its network budget")
            if code != 0:
                raise ValueError(
                    "Sandboxed Git failed; check the public source and native sandbox availability"
                )
            return bytes(output)
        finally:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()

    async def send(
        self, reader: asyncio.StreamReader, upstream: AsyncNetworkStream
    ) -> None:
        while data := await reader.read(65536):
            await upstream.write(data)

    async def receive(
        self,
        state: GitFetchState,
        upstream: AsyncNetworkStream,
        writer: asyncio.StreamWriter,
    ) -> None:
        while data := await upstream.read(65536):
            state.received += len(data)
            if state.received > 64 * 1024 * 1024:
                return
            writer.write(data)
            await writer.drain()

    async def proxy(
        self,
        state: GitFetchState,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Accept only SOCKS5 domain requests for public github.com:443."""
        try:
            async with asyncio.timeout(60):
                version, count = await reader.readexactly(2)
                methods = await reader.readexactly(count)
                if version != 5 or 0 not in methods:
                    return
                writer.write(b"\x05\x00")
                await writer.drain()
                if await reader.readexactly(4) != b"\x05\x01\x00\x03":
                    return
                [length] = await reader.readexactly(1)
                host = await reader.readexactly(length)
                port = int.from_bytes(await reader.readexactly(2))
                if host != b"github.com" or port != 443:
                    return
                await self.tunnel(state, reader, writer)
        except (OSError, NetworkError, asyncio.IncompleteReadError, TimeoutError):
            return
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()

    async def tunnel(
        self,
        state: GitFetchState,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        upstream = await PublicMcpNetwork().connect_tcp("github.com", 443, timeout=15)
        try:
            writer.write(b"\x05\x00\x00\x01" + b"\x00" * 6)
            await writer.drain()
            try:
                async with asyncio.TaskGroup() as tasks:
                    outgoing = tasks.create_task(self.send(reader, upstream))
                    incoming = tasks.create_task(self.receive(state, upstream, writer))
                    await asyncio.wait(
                        (outgoing, incoming), return_when=asyncio.FIRST_COMPLETED
                    )
                    outgoing.cancel()
                    incoming.cancel()
            except* (OSError, NetworkError):
                pass
        finally:
            await upstream.aclose()

    async def blobs(
        self, state: GitFetchState, entries: list[GitFile]
    ) -> dict[str, bytes]:
        """Read only regular blobs, bounding the package before object expansion."""
        if (
            len(entries) > 512
            or sum(entry.size for entry in entries) > 16 * 1024 * 1024
        ):
            raise ValueError("A skill pack may contain at most 512 files and 16 MiB")
        if any(entry.mode not in {"100644", "100755"} for entry in entries):
            raise ValueError("Skill directories cannot contain symlinks or submodules")
        raw = await self.run(
            state,
            ["--git-dir=repo", "cat-file", "--batch"],
            "".join(f"{entry.oid}\n" for entry in entries).encode(),
        )
        contents: dict[str, bytes] = {}
        for entry in entries:
            header, separator, raw = raw.partition(b"\n")
            if (
                not separator
                or header != f"{entry.oid} blob {entry.size}".encode()
                or raw[entry.size : entry.size + 1] != b"\n"
            ):
                raise ValueError("Git returned an invalid blob")
            contents[entry.path] = raw[: entry.size]
            raw = raw[entry.size + 1 :]
        if raw:
            raise ValueError("Git returned unexpected blob data")
        return contents

    async def fetch(
        self,
        state: GitFetchState,
        repository: str,
        revision: str,
        directory: str,
        name: str | None,
    ) -> list[Skill]:
        await self.run(state, ["init", "--bare", "--template=", "repo"])
        await self.run(
            state,
            [
                "--git-dir=repo",
                "fetch",
                "--depth=1",
                "--no-tags",
                "--no-recurse-submodules",
                "--",
                f"https://github.com/{repository}.git",
                revision,
            ],
        )
        tree = await self.run(
            state,
            ["--git-dir=repo", "ls-tree", "-r", "-z", "-l", "FETCH_HEAD"],
            limit=4 * 1024 * 1024,
        )
        entries: list[GitFile] = []
        for record in tree.split(b"\0"):
            if not record:
                continue
            metadata, path = record.decode("utf-8").split("\t", 1)
            mode, kind, oid, size = metadata.split()
            entries.append(GitFile(path, mode, oid, int(size) if kind == "blob" else 0))
        prefix = f"{directory}/" if directory else ""
        if name is not None:
            manifests = await self.blobs(
                state,
                [
                    entry
                    for entry in entries
                    if entry.path.startswith(prefix)
                    and entry.path.split("/")[-1] == "SKILL.md"
                ],
            )
            matches = [
                path
                for path, data in manifests.items()
                if Skill.from_files({"SKILL.md": data}).name == name
            ]
            if len(matches) != 1:
                raise ValueError(
                    f"Expected one skill named {name!r}; found {len(matches)}. Select GitHub source and provide the skill directory URL."
                )
            roots = [matches[0].removesuffix("SKILL.md")]
        elif any(entry.path == f"{prefix}SKILL.md" for entry in entries):
            roots = [prefix]
        else:
            roots = [
                entry.path.removesuffix("SKILL.md")
                for entry in entries
                if entry.path.startswith(prefix)
                and entry.path.split("/")[-1] == "SKILL.md"
            ]
        if not roots:
            raise ValueError("No skills containing SKILL.md found in this source")
        groups: dict[str, list[GitFile]] = {root: [] for root in roots}
        deepest_first = sorted(roots, key=len, reverse=True)
        for entry in entries:
            root = next(
                (root for root in deepest_first if entry.path.startswith(root)), None
            )
            if root is not None:
                groups[root].append(entry)
        contents = await self.blobs(
            state, [entry for group in groups.values() for entry in group]
        )
        authored = [
            Skill.from_files(
                {entry.path.removeprefix(root): contents[entry.path] for entry in group}
            )
            for root, group in groups.items()
        ]
        if (
            name is None
            and directory
            and roots == [prefix]
            and directory.split("/")[-1] != authored[0].name
        ):
            raise ValueError("Skill directory name must match its SKILL.md name")
        return authored


@dataclass
class SkillFetcher:
    http_client: httpx2.AsyncClient
    git_fetcher: GitSkillFetcher = field(init=False)

    def __post_init__(self) -> None:
        self.git_fetcher = GitSkillFetcher()

    async def fetch_repository_description(self, repository: str) -> str | None:
        """Read bounded public GitHub metadata without credentials or redirects."""
        try:
            async with self.http_client.stream(
                "GET",
                f"https://github.com/{quote(repository, safe='/')}",
                headers={"Accept": "text/html"},
            ) as response:
                response.raise_for_status()
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    content.extend(chunk)
                    if len(content) > 2 * 1024 * 1024:
                        raise ValueError("GitHub repository page exceeds 2 MiB")
                page = GitHubRepositoryPage()
                page.feed(content.decode("utf-8"))
                page.close()
                return GitHubRepository.model_validate_json(
                    "".join(page.data)
                ).description
        except (httpx2.HTTPError, ValidationError, UnicodeDecodeError) as error:
            raise ValueError(
                "Could not fetch the public GitHub repository description"
            ) from error

    async def fetch_skill(
        self, repository: str, revision: str, directory: str, name: str | None
    ) -> list[Skill]:
        """Fetch in the service's temporary directory and remove the scratch on exit."""
        try:
            async with (
                anyio.TemporaryDirectory(prefix="skill-") as temporary,
                asyncio.timeout(120),
                asyncio.TaskGroup() as tasks,
            ):
                state = GitFetchState(Path(await anyio.Path(temporary).resolve()))
                server = await asyncio.start_unix_server(
                    lambda reader, writer: tasks.create_task(
                        self.git_fetcher.proxy(state, reader, writer)
                    ),
                    path=state.root / "proxy.sock",
                )
                async with server:
                    return await self.git_fetcher.fetch(
                        state, repository, revision, directory, name
                    )
        except* (ValueError, TimeoutError) as errors:
            error = errors.exceptions[0]
            if isinstance(error, TimeoutError):
                raise ValueError(
                    "Skill fetch exceeded its two-minute deadline"
                ) from error
            raise error from None
