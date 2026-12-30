"""Bulk historical conversation import for native Claude Code sessions."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from octomate_cli.history import (
    DiscoveredSession,
    ImportProgress,
    discover_jsonl_files,
    iter_lines_reverse,
    run_import,
)
from octomate_cli.streaming import files as file_stream
from octomate_cli.tentacles.claude.hooks import CLAUDE_HOOK_PATH, stream_url_for

CLAUDE_PATTERNS: tuple[str, ...] = ("projects/*/*.jsonl",)


def default_profile_dir() -> Path:
    """Locate the default local Claude Code data directory."""
    return Path(
        os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
    ).expanduser()


def count_message(raw: bytes) -> int:
    """Count human prompts and finished assistant replies in one raw Claude JSONL line."""
    if b'"user"' not in raw and b'"assistant"' not in raw:
        return 0
    try:
        record = json.loads(raw)
    except ValueError:
        return 0
    if not isinstance(record, dict) or record.get("isSidechain"):
        return 0
    match record:
        case {"type": "user", "isMeta": True}:
            return 0
        case {"type": "user", "message": {"content": list() as blocks}} if (
            blocks
            and all(
                isinstance(block, dict) and block.get("type") == "tool_result"
                for block in blocks
            )
        ):
            return 0
        case {"type": "user"}:
            return 1
        case {
            "type": "assistant",
            "message": {"stop_reason": "end_turn" | "stop_sequence" | "max_tokens"},
        }:
            return 1
        case _:
            return 0


def probe_head(source: BinaryIO) -> tuple[str, str] | None:
    """Read opening records until the Claude `sessionId` (and `cwd`) is found."""
    cwd: str = ""
    for line in source:
        if not line.endswith(b"\n"):
            break
        if not line.strip():
            continue
        record = json.loads(line)
        if not isinstance(record, dict):
            raise ValueError("Invalid transcript record")
        if record.get("isSidechain"):
            continue
        if not cwd and isinstance(raw_cwd := record.get("cwd"), str):
            cwd = raw_cwd
        if isinstance(sid := record.get("sessionId"), str) and sid:
            return sid, cwd
    return None


def inspect_session(path: Path, since: datetime | None) -> DiscoveredSession | None:
    """Probe a Claude transcript's head and tail without reading the middle."""
    if path.is_symlink() or not path.is_file():
        return None
    stat = path.stat()
    if stat.st_size == 0:
        return None
    if since is not None and stat.st_mtime < since.timestamp():
        return None

    with path.open("rb") as source:
        head = probe_head(source)
        if head is None:
            return None
        session_id, cwd = head
        end_offset: int | None = None
        saw_timestamp = since is None
        recent = since is None

        for raw, line_end in iter_lines_reverse(source, stat.st_size):
            if not raw.strip():
                continue
            need_ts = not saw_timestamp
            need_end = end_offset is None
            if not need_ts and not need_end:
                break
            ts_candidate = need_ts and (b'"user"' in raw or b'"assistant"' in raw)
            end_candidate = need_end and (
                b'"stop_hook_summary"' in raw
                or (
                    b'"assistant"' in raw
                    and (
                        b'"end_turn"' in raw
                        or b'"stop_sequence"' in raw
                        or b'"max_tokens"' in raw
                    )
                )
            )
            if not ts_candidate and not end_candidate:
                continue
            record = json.loads(raw)
            if not isinstance(record, dict):
                raise ValueError("Invalid transcript record")
            if record.get("isSidechain"):
                continue
            if ts_candidate and since is not None:
                kind = record.get("type")
                timestamp = record.get("timestamp")
                if kind in ("user", "assistant") and isinstance(timestamp, str):
                    saw_timestamp = True
                    recent = datetime.fromisoformat(timestamp) >= since
                    if not recent:
                        return None
            if end_candidate:
                match record:
                    case {
                        "type": "assistant",
                        "message": {
                            "stop_reason": "end_turn" | "stop_sequence" | "max_tokens"
                        },
                    }:
                        end_offset = line_end
                    case {"type": "system", "subtype": "stop_hook_summary"}:
                        end_offset = line_end
    if not session_id or not end_offset or not recent:
        return None
    return DiscoveredSession(
        agent="claude",
        session_id=session_id,
        path=path,
        cwd=cwd,
        end_offset=end_offset,
    )


def discover_sessions(
    profile: Path, since: datetime | None
) -> tuple[list[DiscoveredSession], int]:
    """Find all eligible local Claude Code transcripts under `profile`."""
    return discover_jsonl_files(
        profile,
        CLAUDE_PATTERNS,
        lambda path: inspect_session(path, since),
        agent="claude",
    )


async def import_sessions(
    *,
    base_url: str,
    since: datetime | None,
    concurrency: int = 8,
    token: str | None = None,
    profile_dir: Path | None = None,
    on_progress: Callable[[ImportProgress], None] | None = None,
) -> ImportProgress:
    """Discover and stream local Claude Code sessions concurrently."""
    profile = profile_dir if profile_dir is not None else default_profile_dir()
    stream_url = stream_url_for(base_url.rstrip("/") + CLAUDE_HOOK_PATH)

    async def discover() -> tuple[list[DiscoveredSession], int]:
        return await asyncio.to_thread(discover_sessions, profile, since)

    async def stream(
        session: DiscoveredSession, on_frame: Callable[[int, int], None]
    ) -> None:
        await file_stream.stream_session(
            stream_url,
            session.session_id,
            session.path,
            session.cwd,
            token,
            once=True,
            max_offset=session.end_offset,
            count_message=count_message,
            on_frame=on_frame,
        )

    return await run_import(
        "claude",
        discover=discover,
        stream=stream,
        concurrency=concurrency,
        on_progress=on_progress,
    )
