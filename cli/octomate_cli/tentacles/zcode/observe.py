"""Durable, owner-scoped ZCode display journals and the existing file transport.

The observer authenticates before acquisition. Only the server chooses the owner;
records contain no user identity. Journals survive source and network restarts and
are partitioned by server, owner and agent. Source failures are journal records,
never invented terminal turns. No client path is opened by the core.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import os
import sqlite3
import sys
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx2
from octomate_protocol.zcode_observe import Observation, TurnHeader
from pydantic import UUID7, BaseModel

from octomate_cli.auth import LoginRequired, bearer
from octomate_cli.config import cli_settings, user_config_path
from octomate_cli.streaming.files import SessionTail, run_tail
from octomate_cli.tentacles.zcode.history import HistoryStore


class ObserverIdentity(BaseModel):
    owner_id: UUID7


class ObservationTail(SessionTail):
    """Transfer the journal without inferring child transcripts from display rows."""

    def discover(self) -> dict[str, Path]:
        return {}


class Journal:
    """Append across source processes, with one uploading lease per native session."""

    def __init__(self, root: Path, url: str, token: str | None) -> None:
        self.root = root
        self.url = url
        self.token = token
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.last: dict[str, bytes] = {}
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)

    @classmethod
    async def connect(cls, url: str | None, agent: str) -> Journal:
        settings = cli_settings()
        base = (url or settings.url or "").rstrip("/")
        if not base:
            raise ValueError("Configure the Octomate CLI URL before observing ZCode")
        if not agent or any(
            char not in "abcdefghijklmnopqrstuvwxyz0123456789-_" for char in agent
        ):
            raise ValueError("Invalid agent id")
        credential = await asyncio.to_thread(bearer, base, settings.token)
        if credential is None:
            raise LoginRequired("Run `octomate login` before observing ZCode")
        async with httpx2.AsyncClient() as client:
            response = await client.get(
                f"{base}/hooks/{agent}/observer",
                headers={"Authorization": f"Bearer {credential.get_secret_value()}"},
            )
            response.raise_for_status()
            identity = ObserverIdentity.model_validate_json(response.content)
        parts = urlsplit(base)
        stream_url = urlunsplit(
            (
                "wss" if parts.scheme == "https" else "ws",
                parts.netloc,
                f"{parts.path}/hooks/{agent}/stream",
                "",
                "",
            )
        )
        scope = hashlib.sha256(
            f"{base}:{identity.owner_id}:{agent}".encode()
        ).hexdigest()
        journal = cls(
            user_config_path().parent / "zcode-observations" / scope,
            stream_url,
            settings.token,
        )
        # Resume unsent sessions even when the source no longer lists them.
        for path in journal.root.glob("*.jsonl"):
            with path.open("rb") as handle:
                first = handle.readline()
            if first:
                record = Observation.model_validate_json(first)
                journal.start(record.session_id, record.cwd, path)
        return journal

    def start(self, session_id: str, cwd: str, path: Path) -> None:
        task = self.tasks.get(session_id)
        if task is None or task.done():
            if task is not None:
                task.result()
            self.tasks[session_id] = asyncio.create_task(
                self.upload(session_id, cwd, path)
            )

    async def upload(self, session_id: str, cwd: str, path: Path) -> None:
        with path.with_suffix(".upload.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            await run_tail(
                self.url, session_id, path, cwd, self.token, tail_type=ObservationTail
            )

    async def append(self, record: Observation) -> None:
        if (
            record.kind == "snapshot"
            and record.rows
            and not any(
                isinstance(row, TurnHeader) and row.state == "running"
                for row in record.rows
            )
        ):
            store = HistoryStore()
            try:
                history = await asyncio.to_thread(store.export, record.session_id)
                if history.cwd != record.cwd:
                    raise ValueError(
                        "Native storage workspace does not match the observed session"
                    )
                record.compactions = history.compactions()
                history.require_portable()
                record.native_history = history
            except (OSError, ValueError, sqlite3.Error) as error:
                # Display observation remains useful when native export is unavailable.
                record.history_error = f"Native history export unavailable: {error}"
        raw = record.model_dump_json(by_alias=True, exclude_unset=True).encode() + b"\n"
        name = hashlib.sha256(record.session_id.encode()).hexdigest()
        path = self.root / f"{name}.jsonl"
        if self.last.get(record.session_id) == raw:
            self.start(record.session_id, record.cwd, path)
            return
        # One write under the process lock; fsync makes source restarts resumable.
        with path.open("ab") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            path.chmod(0o600)
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        self.last[record.session_id] = raw
        self.start(record.session_id, record.cwd, path)

    async def close(self) -> None:
        for task in self.tasks.values():
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)


async def relay(url: str | None, agent: str) -> None:
    """Consume extension NDJSON on stdin. Diagnostics never use stdout."""
    journal = await Journal.connect(url, agent)
    reader = asyncio.StreamReader(limit=64 * 1024 * 1024)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    try:
        while raw := await reader.readline():
            record = Observation.model_validate_json(raw)
            if record.source != "desktop":
                raise ValueError("The desktop relay only accepts desktop observations")
            await journal.append(record)
    finally:
        transport.close()
        await journal.close()
