"""Bulk historical conversation import for native Codex rollouts."""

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
from octomate_cli.streaming.codex import CodexSessionTail
from octomate_cli.tentacles.codex.hooks import CODEX_HOOK_PATH, stream_url_for

CODEX_PATTERNS: tuple[str, ...] = (
    "sessions/*/*/*/rollout-*.jsonl",
    "archived_sessions/rollout-*.jsonl",
)


def default_profile_dir() -> Path:
    """Locate the default local Codex home directory."""
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()


def count_message(raw: bytes) -> int:
    """Count human prompts and assistant replies in one raw Codex rollout line."""
    if (
        b'"response_item"' not in raw
        or b'"message"' not in raw
        or (b'"user"' not in raw and b'"assistant"' not in raw)
    ):
        return 0
    try:
        record = json.loads(raw)
    except ValueError:
        return 0
    if not isinstance(record, dict) or record.get("type") != "response_item":
        return 0
    payload = record.get("payload")
    if (
        isinstance(payload, dict)
        and payload.get("type") == "message"
        and payload.get("role") in {"user", "assistant"}
    ):
        return 1
    return 0


def probe_head(source: BinaryIO) -> tuple[str, str] | None:
    """Read opening records to identify the session and reject subagent rollouts."""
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
        match record:
            case {"type": "session_meta", "payload": dict() as meta}:
                if meta.get("thread_source") == "subagent" or (
                    isinstance(meta.get("source"), dict)
                    and "subagent" in meta["source"]
                ):
                    return None
                raw_id = meta.get("session_id") or meta.get("id")
                if not cwd and isinstance(meta_cwd := meta.get("cwd"), str):
                    cwd = meta_cwd
                if isinstance(raw_id, str) and raw_id:
                    return raw_id, cwd
    return None


def inspect_session(path: Path, since: datetime | None) -> DiscoveredSession | None:
    """Probe a Codex rollout's head and tail without reading the middle."""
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
            ts_candidate = need_ts and (
                b'"event_msg"' in raw or b'"response_item"' in raw
            )
            end_candidate = need_end and (
                b'"task_complete"' in raw or b'"turn_aborted"' in raw
            )
            if not ts_candidate and not end_candidate:
                continue
            record = json.loads(raw)
            if not isinstance(record, dict):
                raise ValueError("Invalid transcript record")
            if ts_candidate and since is not None:
                kind = record.get("type")
                timestamp = record.get("timestamp")
                if kind in ("event_msg", "response_item") and isinstance(
                    timestamp, str
                ):
                    saw_timestamp = True
                    recent = datetime.fromisoformat(timestamp) >= since
                    if not recent:
                        return None
            if end_candidate:
                match record:
                    case {
                        "type": "event_msg",
                        "payload": {"type": "task_complete" | "turn_aborted"},
                    }:
                        end_offset = line_end
    if not session_id or not end_offset or not recent:
        return None
    return DiscoveredSession(
        agent="codex",
        session_id=session_id,
        path=path,
        cwd=cwd,
        end_offset=end_offset,
    )


def discover_sessions(
    profile: Path, since: datetime | None
) -> tuple[list[DiscoveredSession], int]:
    """Find all eligible local Codex rollouts under `profile`."""
    return discover_jsonl_files(
        profile,
        CODEX_PATTERNS,
        lambda path: inspect_session(path, since),
        agent="codex",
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
    """Discover and stream local Codex rollouts concurrently."""
    profile = profile_dir if profile_dir is not None else default_profile_dir()
    stream_url = stream_url_for(base_url.rstrip("/") + CODEX_HOOK_PATH)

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
            tail_type=CodexSessionTail,
            once=True,
            max_offset=session.end_offset,
            count_message=count_message,
            on_frame=on_frame,
        )

    return await run_import(
        "codex",
        discover=discover,
        stream=stream,
        concurrency=concurrency,
        on_progress=on_progress,
    )
