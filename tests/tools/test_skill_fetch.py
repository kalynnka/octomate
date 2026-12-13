"""Skill fetch boundaries, bounded object reads, and disposable process lifetime."""

import asyncio
import json
import sys
import tempfile
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock

import anyio
import httpx2
import pytest
from fastmcp import Skill

from octomate.skills.fetch import (
    GitFetchState,
    GitFile,
    GitSkillFetcher,
    SkillFetcher,
)


@pytest.fixture
async def fetcher() -> AsyncGenerator[SkillFetcher]:
    async with httpx2.AsyncClient() as client:
        yield SkillFetcher(client)


@pytest.fixture
def git_fetcher() -> GitSkillFetcher:
    return GitSkillFetcher()


@pytest.fixture
def state(tmp_path: Path) -> GitFetchState:
    return GitFetchState(tmp_path)


@pytest.mark.parametrize("description", ["Animation skills for interfaces.", None])
async def test_repository_description_reads_public_metadata(
    description: str | None,
) -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        assert str(request.url) == "https://github.com/example/skills"
        assert "authorization" not in request.headers
        data = json.dumps({"payload": {"sidebarAbout": {"description": description}}})
        return httpx2.Response(
            200,
            text=f'<script>unrelated()</script><script type="application/json" data-target="react-app.embeddedData">{data}</script><p>Other text</p>',
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
        fetcher = SkillFetcher(client)
        assert (
            await fetcher.fetch_repository_description("example/skills") == description
        )
        assert not client.is_closed
        assert (
            await fetcher.fetch_repository_description("example/skills") == description
        )


@pytest.mark.parametrize(
    ("status", "content"),
    [
        (403, b"{}"),
        (302, b"{}"),
        (200, b"{}"),
        (
            200,
            b'<script data-target="react-app.embeddedData">{"payload":{"sidebarAbout":{"description":123}}}</script>',
        ),
        (200, b"x" * (2 * 1024 * 1024 + 1)),
    ],
)
async def test_repository_metadata_failure_is_explicit(
    status: int, content: bytes
) -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            status, content=content, headers={"Location": "https://example.com"}
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
        fetcher = SkillFetcher(client)
        with pytest.raises(ValueError, match="GitHub"):
            await fetcher.fetch_repository_description("example/skills")
        assert not client.is_closed


@pytest.mark.parametrize("oversized", [False, True])
async def test_package_limits_precede_object_expansion(
    git_fetcher: GitSkillFetcher,
    state: GitFetchState,
    monkeypatch: pytest.MonkeyPatch,
    oversized: bool,
) -> None:
    run = AsyncMock()
    monkeypatch.setattr(git_fetcher, "run", run)
    entries = [
        GitFile(
            f"file-{index}",
            "100644",
            "a" * 40,
            16 * 1024 * 1024 + 1 if oversized else 1,
        )
        for index in range(1 if oversized else 513)
    ]
    with pytest.raises(ValueError, match="at most"):
        await git_fetcher.blobs(state, entries)
    run.assert_not_awaited()


@pytest.mark.parametrize(
    "raw", [b"wrong blob 1\nx\n", b"abc blob 1\nx", b"abc blob 1\nx\nextra"]
)
async def test_invalid_git_object_framing_is_rejected(
    git_fetcher: GitSkillFetcher,
    state: GitFetchState,
    monkeypatch: pytest.MonkeyPatch,
    raw: bytes,
) -> None:
    monkeypatch.setattr(git_fetcher, "run", AsyncMock(return_value=raw))
    with pytest.raises(ValueError, match="Git returned"):
        await git_fetcher.blobs(state, [GitFile("SKILL.md", "100644", "abc", 1)])


@pytest.mark.parametrize(
    "packet",
    [
        b"\x05\x01\x00\x03\x09localhost\x01\xbb",
        b"\x05\x01\x00\x03\x0bexample.com\x01\xbb",
        b"\x05\x01\x00\x03\x0agithub.com\x00\x50",
        b"\x05\x01\x00\x01\x7f\x00\x00\x01\x01\xbb",
        b"\x05\x02\x00\x03\x0agithub.com\x01\xbb",
    ],
)
async def test_proxy_rejects_other_hosts_ports_addresses_and_operations(
    git_fetcher: GitSkillFetcher,
    state: GitFetchState,
    monkeypatch: pytest.MonkeyPatch,
    packet: bytes,
) -> None:
    connect = AsyncMock(side_effect=AssertionError("Unexpected connection"))
    monkeypatch.setattr("octomate.skills.fetch.PublicMcpNetwork.connect_tcp", connect)
    # Keep the socket path short enough for macOS's Unix socket limit.
    async with anyio.TemporaryDirectory(dir="/tmp", prefix="skill-test-") as directory:
        server = await asyncio.start_unix_server(
            lambda reader, writer: git_fetcher.proxy(state, reader, writer),
            path=f"{directory}/proxy.sock",
        )
        async with server:
            reader, writer = await asyncio.open_unix_connection(
                f"{directory}/proxy.sock"
            )
            try:
                writer.write(b"\x05\x01\x00")
                await writer.drain()
                assert await reader.readexactly(2) == b"\x05\x00"
                writer.write(packet)
                await writer.drain()
                assert await reader.read() == b""
            finally:
                writer.close()
                await writer.wait_closed()
    connect.assert_not_awaited()


@pytest.mark.parametrize("outcome", ["success", "failure", "cancelled"])
async def test_fetch_uses_service_temp_and_removes_only_its_scratch(
    fetcher: SkillFetcher,
    monkeypatch: pytest.MonkeyPatch,
    outcome: Literal["success", "failure", "cancelled"],
) -> None:
    roots: list[Path] = []
    entered = asyncio.Event()

    async def fetch(
        self: GitSkillFetcher,
        state: GitFetchState,
        repository: str,
        revision: str,
        directory: str,
        name: str | None,
    ) -> list[Skill]:
        roots.append(state.root)
        assert await anyio.Path(state.root / "proxy.sock").exists()
        entered.set()
        if outcome == "success":
            return [
                Skill(name="review", description="Review code.", instructions="Review.")
            ]
        if outcome == "cancelled":
            await asyncio.Event().wait()
        raise ValueError("Invalid skill")

    monkeypatch.setattr(GitSkillFetcher, "fetch", fetch)
    async with anyio.TemporaryDirectory(prefix="service-", dir="/tmp") as service_temp:
        parent = await anyio.Path(service_temp).resolve()
        sentinel = parent / "unrelated"
        await sentinel.write_text("Keep this file")
        monkeypatch.setenv("TMPDIR", str(parent))
        monkeypatch.setattr(tempfile, "tempdir", None)
        task = asyncio.create_task(
            fetcher.fetch_skill("example/skills", "HEAD", "", None)
        )
        await entered.wait()
        if outcome == "cancelled":
            task.cancel()
        if outcome == "success":
            assert [skill.name for skill in await task] == ["review"]
        else:
            with pytest.raises(
                asyncio.CancelledError if outcome == "cancelled" else ValueError
            ):
                await task
        assert roots[0].parent == Path(parent)
        assert not await anyio.Path(roots[0]).exists()
        assert await sentinel.read_text() == "Keep this file"
        assert [path async for path in parent.iterdir()] == [sentinel]


@pytest.mark.parametrize("cancel", [False, True])
async def test_run_kills_process_on_cancellation_or_output_limit(
    git_fetcher: GitSkillFetcher,
    state: GitFetchState,
    monkeypatch: pytest.MonkeyPatch,
    cancel: bool,
) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; print('too much output', flush=True); time.sleep(60)",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    launch = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    monkeypatch.setenv("GITHUB_TOKEN", "must-not-be-inherited")
    try:
        if cancel:
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.2):
                    await git_fetcher.run(state, ["--version"])
        else:
            with pytest.raises(ValueError, match="output budget"):
                await git_fetcher.run(state, ["--version"], limit=1)
        assert process.returncode == -9
        assert "GITHUB_TOKEN" not in launch.call_args.kwargs["env"]
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()


async def test_missing_sandbox_never_falls_back_to_host_execution(
    git_fetcher: GitSkillFetcher,
    state: GitFetchState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launch = AsyncMock(side_effect=FileNotFoundError)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    with pytest.raises(ValueError, match="native sandbox"):
        await git_fetcher.run(state, ["--version"])
    assert launch.await_count == 1
