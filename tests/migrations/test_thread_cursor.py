import sqlite3
from pathlib import Path
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config
from octomate_cli import deployment
from sqlalchemy.engine import make_url
from uuid_utils.compat import uuid7

from octomate.config.database import database_settings


def test_thread_cursor_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "thread-cursor.sqlite3"
    url = f"sqlite+aiosqlite:///{path}"
    monkeypatch.setenv("OCTOMATE_DB_URL", url)
    monkeypatch.setattr(database_settings, "db_url", url)
    monkeypatch.setattr("logging.config.fileConfig", Mock())
    assert make_url(database_settings.db_url).database == str(path)
    config = Config(str(deployment.ALEMBIC_INI))
    command.upgrade(config, "ed9bae19879a")
    thread, empty, profile, first, last = (uuid7().hex for _ in range(5))
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(
            "INSERT INTO user_profiles (id, channel_tentacle_id, channel_user_id, name) "
            "VALUES (?, 'im', 'alice', 'Alice')",
            (profile,),
        )
        db.executemany(
            "INSERT INTO threads (id, kind, chat_type, chat_id, channel_tentacle_id, "
            "status, created_at, updated_at) "
            "VALUES (?, 'group', 'group', ?, 'im', 'active', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            [(thread, "main"), (empty, "empty")],
        )
        db.executemany(
            "INSERT INTO thread_messages (id, thread_id, happened_at, direction, "
            "actor_kind, sender_id, reply_id, user_id, segments, raw, created_at) "
            "VALUES (?, ?, CURRENT_TIMESTAMP, 'inbound', 'human', ?, '', 'alice', '[]', '', CURRENT_TIMESTAMP)",
            [(first, thread, profile), (last, thread, profile)],
        )
        db.execute(
            "UPDATE threads SET source_cursor_message_id = ? WHERE id = ?",
            (first, thread),
        )

    command.upgrade(config, "418688a660cf")
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT thread_id, position, target FROM thread_cursors"
        ).fetchall() == [(thread, first, None)]
        db.execute("UPDATE thread_cursors SET target = ?", (last,))

    command.downgrade(config, "ed9bae19879a")
    with sqlite3.connect(path) as db:
        assert dict(db.execute("SELECT id, source_cursor_message_id FROM threads")) == {
            thread: first,
            empty: None,
        }
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
