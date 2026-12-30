"""Shared bulk history import runner, time-window parsing, and reverse tail probing."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO, Literal, TypedDict

import typer
from rich.console import Console
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
)

from octomate_cli.config import CLISettings, cli_settings

TAIL_PROBE_INITIAL_BYTES = 64 * 1024
TAIL_PROBE_MAX_BYTES = 4 * 1024 * 1024


class ImportProgress(TypedDict):
    """Structured progress snapshot emitted during bulk import."""

    type: Literal["discovering", "progress", "complete"]
    agent: str | None
    conversationsDone: int
    conversationsTotal: int
    imported: int
    messages: int
    failed: int
    done: bool


@dataclass(frozen=True)
class DiscoveredSession:
    """One local agent session ready to backfill through its stream endpoint."""

    agent: str
    session_id: str
    path: Path
    cwd: str
    end_offset: int


def parse_since(value: str, *, now: datetime | None = None) -> datetime | None:
    """Parse a relative window (`7d`, `30d`, `24h`, `7`, `all`) or ISO date."""
    normalized = value.strip().lower()
    if normalized == "all":
        return None
    clock = now or datetime.now(UTC)
    if normalized.endswith("d") and normalized[:-1].isdigit():
        days = int(normalized[:-1])
        if days <= 0:
            raise ValueError("--since days must be positive")
        return clock - timedelta(days=days)
    if normalized.endswith("h") and normalized[:-1].isdigit():
        hours = int(normalized[:-1])
        if hours <= 0:
            raise ValueError("--since hours must be positive")
        return clock - timedelta(hours=hours)
    if normalized.isdigit():
        days = int(normalized)
        if days <= 0:
            raise ValueError("--since days must be positive")
        return clock - timedelta(days=days)
    parsed = datetime.fromisoformat(value.strip())
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def iter_lines_reverse(source: BinaryIO, size: int) -> Iterator[tuple[bytes, int]]:
    """Yield `(raw_line, exclusive_end_offset)` from EOF backwards in growing chunks."""
    cursor = size
    chunk_size = TAIL_PROBE_INITIAL_BYTES
    eof_trimmed = False
    carry = b""
    carry_end = size

    while cursor > 0:
        start = max(0, cursor - chunk_size)
        source.seek(start)
        block = source.read(cursor - start)
        cursor = start
        chunk_size = min(chunk_size * 2, TAIL_PROBE_MAX_BYTES)
        if not eof_trimmed:
            last_nl = block.rfind(b"\n")
            if last_nl == -1:
                continue
            eof_trimmed = True
            data = block[:last_nl]
            line_end = start + last_nl + 1
        else:
            data = block + carry
            line_end = carry_end
        parts = data.split(b"\n")
        if cursor > 0:
            carry = parts[0]
            carry_end = line_end if len(parts) == 1 else start + len(carry) + 1
            complete = parts[1:]
        else:
            complete = parts
        for raw in reversed(complete):
            yield raw, line_end
            line_end -= len(raw) + 1


def discover_jsonl_files(
    profile: Path,
    patterns: tuple[str, ...],
    inspect: Callable[[Path], DiscoveredSession | None],
    *,
    agent: str,
) -> tuple[list[DiscoveredSession], int]:
    """Walk candidate JSONL transcripts under `profile`, rejecting symlinks and escapes."""
    if not profile.is_dir():
        return [], 0
    sessions: list[DiscoveredSession] = []
    failed = 0
    root = profile.resolve()
    for pattern in patterns:
        for path in sorted(root.glob(pattern)):
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                continue
            try:
                discovered = inspect(path)
            except (ValueError, KeyError, TypeError, OSError) as error:
                print(
                    f"octomate {agent} import skipped {path.name}: "
                    f"{type(error).__name__}",
                    file=sys.stderr,
                )
                failed += 1
                continue
            if discovered is not None:
                sessions.append(discovered)
    return sessions, failed


async def run_import(
    agent: str,
    *,
    discover: Callable[[], Awaitable[tuple[list[DiscoveredSession], int]]],
    stream: Callable[[DiscoveredSession, Callable[[int, int], None]], Awaitable[None]],
    concurrency: int = 8,
    on_progress: Callable[[ImportProgress], None] | None = None,
) -> ImportProgress:
    """Discover and stream one agent's local sessions with bounded concurrency."""
    if concurrency < 1:
        raise ValueError("concurrency must be at least 1")

    def emit(
        event_type: Literal["discovering", "progress", "complete"],
        *,
        active_agent: str | None,
        done_count: int,
        total_count: int,
        imported_count: int,
        messages_count: int,
        failed_count: int,
        done: bool,
    ) -> ImportProgress:
        snapshot: ImportProgress = {
            "type": event_type,
            "agent": active_agent,
            "conversationsDone": done_count,
            "conversationsTotal": total_count,
            "imported": imported_count,
            "messages": messages_count,
            "failed": failed_count,
            "done": done,
        }
        if on_progress is not None:
            on_progress(snapshot)
        return snapshot

    emit(
        "discovering",
        active_agent=agent,
        done_count=0,
        total_count=0,
        imported_count=0,
        messages_count=0,
        failed_count=0,
        done=False,
    )

    sessions, failed = await discover()
    total = len(sessions)
    conversations_done = 0
    imported = 0
    messages = 0
    last_emit = 0.0

    emit(
        "progress",
        active_agent=agent if sessions else None,
        done_count=0,
        total_count=total,
        imported_count=0,
        messages_count=0,
        failed_count=failed,
        done=False,
    )

    semaphore = asyncio.Semaphore(concurrency)

    def bump_messages(delta: int) -> None:
        nonlocal messages, last_emit
        if delta <= 0:
            return
        messages += delta
        now = time.monotonic()
        if now - last_emit >= 0.12:
            last_emit = now
            emit(
                "progress",
                active_agent=agent,
                done_count=conversations_done,
                total_count=total,
                imported_count=imported,
                messages_count=messages,
                failed_count=failed,
                done=False,
            )

    async def run_one(session: DiscoveredSession) -> None:
        nonlocal conversations_done, imported, failed, last_emit
        frames_sent = 0

        def on_frame(lines_delta: int, messages_delta: int) -> None:
            nonlocal frames_sent
            frames_sent += lines_delta
            bump_messages(messages_delta)

        async with semaphore:
            try:
                await stream(session, on_frame)
                if frames_sent > 0:
                    imported += 1
            except Exception as error:
                failed += 1
                print(
                    f"octomate {agent} import {session.session_id} failed: "
                    f"{type(error).__name__}: {error}",
                    file=sys.stderr,
                )
            finally:
                conversations_done += 1
                last_emit = time.monotonic()
                emit(
                    "progress",
                    active_agent=agent,
                    done_count=conversations_done,
                    total_count=total,
                    imported_count=imported,
                    messages_count=messages,
                    failed_count=failed,
                    done=False,
                )

    if sessions:
        async with asyncio.TaskGroup() as group:
            for session in sessions:
                group.create_task(run_one(session))

    return emit(
        "complete",
        active_agent=None,
        done_count=conversations_done,
        total_count=total,
        imported_count=imported,
        messages_count=messages,
        failed_count=failed,
        done=True,
    )


def resolve_import_options(url: str | None, since: str) -> tuple[str, datetime | None]:
    """Resolve CLI `--url` and `--since` options into validated values."""
    base = url or cli_settings().url
    if not base:
        raise typer.BadParameter(
            f"no --url given, {CLISettings.env('url')} is unset, and no cli.toml "
            "names a url"
        )
    try:
        since_dt = parse_since(since)
    except ValueError as error:
        raise typer.BadParameter(str(error), param_hint="--since") from error
    return base, since_dt


def run_import_cli(
    agent: str,
    *,
    run: Callable[[Callable[[ImportProgress], None]], Awaitable[ImportProgress]],
    json_output: bool,
) -> None:
    """Execute one agent import with either NDJSON progress or a Rich progress bar."""
    if json_output:

        def emit_json(progress: ImportProgress) -> None:
            print(json.dumps(progress), flush=True)

        summary = asyncio.run(run(emit_json))
        if (
            summary["failed"]
            and summary["imported"] == 0
            and summary["conversationsTotal"] > 0
        ):
            raise typer.Exit(1)
        return

    console = Console(stderr=True)
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        TextColumn("{task.fields[detail]}"),
        console=console,
    ) as bar:
        task_id = bar.add_task(
            f"Discovering {agent} sessions…",
            total=None,
            detail="",
        )

        def update_bar(progress: ImportProgress) -> None:
            if progress["type"] == "discovering":
                bar.update(task_id, description=f"Discovering {agent} sessions…")
                return
            total = progress["conversationsTotal"]
            done = progress["conversationsDone"]
            msgs = progress["messages"]
            label = (
                f"Importing {agent}" if not progress["done"] else f"Imported {agent}"
            )
            detail = f"{done}/{total} conversations · {msgs} messages"
            if progress["failed"]:
                detail += f" · {progress['failed']} failed"
            bar.update(
                task_id,
                description=label,
                total=max(total, 1),
                completed=done if total else 1,
                detail=detail,
            )

        summary = asyncio.run(run(update_bar))
    if (
        summary["failed"]
        and summary["imported"] == 0
        and summary["conversationsTotal"] > 0
    ):
        raise typer.Exit(1)
