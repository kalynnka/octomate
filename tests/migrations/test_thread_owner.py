"""Existing thread ownership follows the first registered human message."""

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config
from octomate_cli import deployment
from sqlalchemy.engine import make_url
from uuid_utils.compat import uuid7

from octomate.config.database import database_settings


def test_thread_owner_backfill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = tmp_path / "thread-owners.sqlite3"
    url = f"sqlite+aiosqlite:///{database}"
    monkeypatch.setenv("OCTOMATE_DB_URL", url)
    monkeypatch.setattr(database_settings, "db_url", url)
    monkeypatch.setattr("logging.config.fileConfig", Mock())
    assert make_url(database_settings.db_url).database == str(database)
    config = Config(str(deployment.ALEMBIC_INI))
    command.upgrade(config, "eef203f241a4")

    alice, bob = uuid7().hex, uuid7().hex
    profiles = {name: uuid7().hex for name in ("alice", "bob", "unknown")}
    now = datetime.now(UTC)
    expected: dict[str, str | None] = {}
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executemany(
            "INSERT INTO users (id, username, name) VALUES (?, ?, ?)",
            [(alice, "alice", "Alice"), (bob, "bob", "Bob")],
        )
        db.executemany(
            "INSERT INTO user_profiles "
            "(id, channel_tentacle_id, user_id, channel_user_id, name) "
            "VALUES (?, 'native', ?, ?, ?)",
            [
                (profiles[name], user, name, name)
                for name, user in (("alice", alice), ("bob", bob), ("unknown", None))
            ],
        )
        messages = {
            "empty": [],
            "unregistered": [(0, "unknown", "inbound", "human")],
            "chronological": [
                (-3, "unknown", "inbound", "human"),
                (-2, "bob", "outbound", "human"),
                (-1, "bob", "inbound", "bot"),
                (2, "bob", "inbound", "human"),
                (1, "alice", "inbound", "human"),
            ],
            "tied": [
                (0, "alice", "inbound", "human"),
                (0, "bob", "inbound", "human"),
            ],
        }
        for kind, case in (
            (kind, case) for kind in ("thread", "native_thread") for case in messages
        ):
            thread_id = uuid7().hex
            expected[thread_id] = alice if case in {"chronological", "tied"} else None
            db.execute(
                "INSERT INTO threads "
                "(id, kind, chat_type, chat_id, channel_tentacle_id, status, "
                "created_at, updated_at) VALUES (?, ?, 'thread', ?, 'native', "
                "'idle', ?, ?)",
                (thread_id, kind, thread_id, now.isoformat(), now.isoformat()),
            )
            rows = [
                (
                    uuid7().hex,
                    thread_id,
                    (now + timedelta(seconds=seconds)).isoformat(),
                    direction,
                    actor,
                    profiles[sender],
                    now.isoformat(),
                )
                for seconds, sender, direction, actor in messages[case]
            ]
            db.executemany(
                "INSERT INTO thread_messages "
                "(id, thread_id, happened_at, direction, actor_kind, sender_id, "
                "created_at, reply_id, user_id, segments, raw) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, '', '', '[]', '')",
                reversed(rows),
            )
        before = db.execute("SELECT * FROM thread_messages ORDER BY id").fetchall()

    for _ in range(2):
        command.upgrade(config, "14cf9e689624")
        with sqlite3.connect(database) as db:
            assert dict(db.execute("SELECT id, owner_id FROM threads")) == expected
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
            assert (
                db.execute("SELECT * FROM thread_messages ORDER BY id").fetchall()
                == before
            )
        command.downgrade(config, "eef203f241a4")
