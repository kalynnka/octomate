from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from contextvars import copy_context
from unicodedata import name

import anyio

logger = logging.getLogger(__name__)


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
