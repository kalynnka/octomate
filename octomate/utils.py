from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import copy_context
from pathlib import Path
from typing import TYPE_CHECKING
from unicodedata import name

import anyio
from anyio.abc import Process

if TYPE_CHECKING:
    from octomate.types.files import AsyncFileStream

logger = logging.getLogger(__name__)

CHUNK_SIZE = 512 * 1024


def seatbelt_command(
    read_only: list[Path], *, map_executable: bool = False, extra_rules: str = ""
) -> list[str]:
    """Build a deny-by-default macOS sandbox prefix for a subprocess."""
    paths = [
        *read_only,
        Path("/System/Library"),
        Path("/System/Volumes/Preboot/Cryptexes/OS"),
    ]
    reads = " ".join(f"(subpath {json.dumps(str(path))})" for path in paths)
    access = "file-read* file-map-executable" if map_executable else "file-read*"
    policy = (
        "(version 1)(deny default)"
        "(allow process-exec sysctl-read file-read-metadata)"
        f"(allow {access} {reads}"
        ' (literal "/") (literal "/dev/null") (literal "/dev/urandom"))'
        f"{extra_rules}"
    )
    return ["/usr/bin/sandbox-exec", "-p", policy]


def bubblewrap_args(
    read_only: list[Path],
    *,
    writable: Path | None = None,
    library_path: Path | None = None,
) -> list[str]:
    """Isolate Linux namespaces and expose only the requested mounts and devices."""
    args = ["--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL"]
    if library_path is not None:
        args.extend(["--setenv", "LD_LIBRARY_PATH", str(library_path)])
    for path in dict.fromkeys([*read_only, Path("/lib"), Path("/lib64")]):
        if path.exists():
            args.extend(["--ro-bind", str(path), str(path)])
    args.extend(["--dev", "/dev"])
    if writable is not None:
        args.extend(["--bind", str(writable), str(writable)])
    return [*args, "--remount-ro", "/"]


def bubblewrap_python_paths() -> tuple[str, Path | None]:
    """Normalize the launcher directory but keep the venv's Python symlink."""
    path = Path(sys.executable)
    launcher = path.parent.resolve() / path.name
    # uv can point the venv at a minor-version alias of the installed Python.
    executable = launcher
    while executable.is_symlink():
        executable = executable.parent / executable.readlink()
    alias = executable.parent.parent
    if alias.is_symlink() and alias.resolve() == Path(sys.base_prefix):
        return str(launcher), alias
    return str(launcher), None


@asynccontextmanager
async def sandboxed_python(script: Path, *args: str) -> AsyncGenerator[Process]:
    """Run a script with read-only runtime access and reap it on context exit."""
    executable = sys.executable
    runtime = [
        Path(sys.base_prefix) / "lib",
        Path(sys.base_prefix) / "bin",
        Path(sys.prefix) / "lib",
        Path(sys.prefix) / "bin",
        Path(sys.prefix) / "pyvenv.cfg",
        script,
    ]
    match sys.platform:
        case "darwin":
            sandbox = seatbelt_command(
                [Path("/usr/lib"), *runtime],
                map_executable=True,
                extra_rules='(allow file-read* file-map-executable (literal "/dev/random"))',
            )
        case "linux":
            sandbox = ["/usr/bin/bwrap"]
            executable, alias = bubblewrap_python_paths()
            if alias is not None:
                sandbox.extend(["--symlink", sys.base_prefix, str(alias)])
            sandbox.extend(
                bubblewrap_args(
                    [Path("/usr/lib"), Path("/etc/ld.so.cache"), *runtime],
                    library_path=Path(sys.base_prefix) / "lib",
                )
            )
        case _:
            raise OSError("Sandboxed Python requires Seatbelt or Bubblewrap")
    command = [executable, "-I", "-B", str(script), *args]
    async with await anyio.open_process(
        [*sandbox, *command], cwd="/", env={}, stderr=asyncio.subprocess.DEVNULL
    ) as process:
        try:
            yield process
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()


async def complete_on_cancel[ResultT](operation: Awaitable[ResultT]) -> ResultT:
    """Finish the operation before propagating caller cancellation or returning its result."""
    task = asyncio.ensure_future(operation)
    cancellation: asyncio.CancelledError | None = None
    with anyio.CancelScope(shield=True):
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as error:
                cancellation = error
    result = task.result()
    if cancellation is not None:
        raise cancellation
    return result


async def prefetch(
    stream: AsyncFileStream,
    *,
    expected_size: int,
) -> AsyncGenerator[bytes]:
    """Read one chunk ahead while the consumer sends the current chunk."""
    received = 0
    pending = asyncio.ensure_future(stream.read(CHUNK_SIZE))
    try:
        while chunk := await pending:
            received += len(chunk)
            if received > expected_size:
                raise ValueError("Content size differs from file metadata")
            pending = asyncio.ensure_future(stream.read(CHUNK_SIZE))
            yield chunk
        if received != expected_size:
            raise ValueError("Content size differs from file metadata")
    finally:
        pending.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.gather(pending, return_exceptions=True)


async def acquire_in_thread[ResultT](
    call: Callable[[], ResultT], *, discard: Callable[[ResultT], None]
) -> ResultT:
    """Run a blocking call with context propagation and dispose of abandoned results.

    Caller cancellation returns immediately without cancelling the worker.
    `discard` runs on the event loop if the result can no longer be returned.
    Late failures are retrieved and logged; successful callers own their result.
    """
    operation = asyncio.get_running_loop().run_in_executor(
        None, copy_context().run, call
    )
    try:
        return await asyncio.shield(operation)
    except asyncio.CancelledError:

        def complete(completed: asyncio.Future[ResultT]) -> None:
            try:
                discard(completed.result())
            except Exception:
                logger.debug("Cancelled blocking call cleanup failed", exc_info=True)

        operation.add_done_callback(complete)
        raise


@contextmanager
def require_extra_deps(extra: str, subject: str) -> Generator[None]:
    """Translate a missing third-party import into an install hint for an optional extra."""
    try:
        yield
    except ImportError as error:
        if error.name is not None and error.name.startswith(("octomate", "tentacles")):
            raise
        raise ImportError(
            f"{subject} requires optional dependencies; install `octomate[{extra}]`",
            name=error.name,
            path=error.path,
        ) from error


def strip_markdown(text: str) -> str:
    text = re.sub(r"^```\w*\n?", "", text, flags=re.MULTILINE)
    text = re.sub(r"^```$", "", text, flags=re.MULTILINE)
    text = re.sub(r"`(.+?)`", r"\1", text)
    text = re.sub(r"\*{3}(.+?)\*{3}", r"\1", text)
    text = re.sub(r"_{3}(.+?)_{3}", r"\1", text)
    text = re.sub(r"\*{2}(.+?)\*{2}", r"\1", text)
    text = re.sub(r"_{2}(.+?)_{2}", r"\1", text)
    text = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"\1", text)
    text = re.sub(r"(?<!_)_(?!_)(.+?)(?<!_)_(?!_)", r"\1", text)
    text = re.sub(r"~~(.+?)~~", r"\1", text)
    text = re.sub(r"\[(.+?)\]\((.+?)\)", r"\1 (\2)", text)
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^>\s?", "", text, flags=re.MULTILINE)
    return text


def is_zh_char(character: str) -> bool:
    return name(character, "").startswith(
        ("CJK UNIFIED IDEOGRAPH-", "CJK COMPATIBILITY IDEOGRAPH-")
    )


def separate_zh_chars(value: str) -> str:
    """Surround each Han character with spaces and leave other text unchanged."""
    return "".join(
        f" {character} " if is_zh_char(character) else character for character in value
    )
