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


def test_task_entry_upgrade_preserves_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "task-entry.sqlite3"
    url = f"sqlite+aiosqlite:///{path}"
    monkeypatch.setenv("OCTOMATE_DB_URL", url)
    monkeypatch.setattr(database_settings, "db_url", url)
    monkeypatch.setattr("logging.config.fileConfig", Mock())
    assert make_url(database_settings.db_url).database == str(path)
    config = Config(str(deployment.ALEMBIC_INI))
    command.upgrade(config, "ebe6d652d0c8")
    main, task, other, profile, entry = (uuid7().hex for _ in range(5))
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
            [(main, "main"), (task, "task"), (other, "other")],
        )
        db.execute(
            "INSERT INTO thread_messages (id, thread_id, platform_message_id, "
            "happened_at, direction, actor_kind, sender_id, reply_id, user_id, segments, raw, created_at) "
            "VALUES (?, ?, 'entry', CURRENT_TIMESTAMP, 'inbound', 'human', ?, '', "
            "'alice', '[]', 'original request', CURRENT_TIMESTAMP)",
            (entry, main, profile),
        )
        original = db.execute("SELECT * FROM thread_messages").fetchall()

    command.upgrade(config, "fbe6670fd7ad")
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys=ON")
        assert db.execute("SELECT * FROM thread_messages").fetchall() == original
        assert (
            db.execute("SELECT entry_message_id FROM threads").fetchall()
            == [(None,)] * 3
        )
        db.execute(
            "UPDATE threads SET entry_message_id = ? WHERE id = ?", (entry, task)
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "UPDATE threads SET entry_message_id = ? WHERE id = ?", (entry, other)
            )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "UPDATE threads SET entry_message_id = ? WHERE id = ?",
                (uuid7().hex, other),
            )
        db.execute("DELETE FROM thread_messages WHERE id = ?", (entry,))
        assert db.execute(
            "SELECT entry_message_id FROM threads WHERE id = ?", (task,)
        ).fetchone() == (None,)
        assert db.execute("SELECT COUNT(*) FROM threads").fetchone() == (3,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    command.downgrade(config, "ebe6d652d0c8")
    with sqlite3.connect(path) as db:
        assert "entry_message_id" not in {
            row[1] for row in db.execute("PRAGMA table_info(threads)")
        }
        assert db.execute("SELECT COUNT(*) FROM threads").fetchone() == (3,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
