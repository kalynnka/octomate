"""Additional workspace memberships preserve existing threads and primary projects."""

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


def test_additional_memberships_preserve_primary_bindings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "thread_projects.sqlite3"
    url = f"sqlite+aiosqlite:///{database}"
    monkeypatch.setenv("OCTOMATE_DB_URL", url)
    monkeypatch.setattr(database_settings, "db_url", url)
    monkeypatch.setattr("logging.config.fileConfig", Mock())
    assert make_url(database_settings.db_url).database == str(database)
    config = Config(str(deployment.ALEMBIC_INI))
    command.upgrade(config, "3b056ca1c824")
    owner_id, primary_id, additional_id, thread_id = [uuid7().hex for _ in range(4)]
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(
            "INSERT INTO users (id, username, name) VALUES (?, 'owner', 'Owner')",
            (owner_id,),
        )
        db.executemany(
            "INSERT INTO projects (id, owner_id, name, root, extra_roots, kind) "
            "VALUES (?, ?, ?, ?, '[]', 'project')",
            [
                (primary_id, owner_id, "primary", "/primary"),
                (additional_id, owner_id, "additional", "/additional"),
            ],
        )
        db.execute(
            "INSERT INTO threads "
            "(id, kind, owner_id, project_id, chat_type, chat_id, "
            "channel_tentacle_id, status, created_at, updated_at) "
            "VALUES (?, 'thread', ?, ?, 'thread', 'chat', 'native', 'idle', "
            "'2026-12-01', '2026-12-01')",
            (thread_id, owner_id, primary_id),
        )
        projects = db.execute("SELECT * FROM projects ORDER BY id").fetchall()
        threads = db.execute("SELECT * FROM threads ORDER BY id").fetchall()

    command.upgrade(config, "b3cf9e3be222")
    command.check(config)
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        assert db.execute("SELECT * FROM projects ORDER BY id").fetchall() == projects
        assert db.execute("SELECT * FROM threads ORDER BY id").fetchall() == threads
        assert db.execute("SELECT * FROM thread_additional_projects").fetchall() == []
        db.execute(
            "INSERT INTO thread_additional_projects (thread_id, project_id) "
            "VALUES (?, ?)",
            (thread_id, additional_id),
        )
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute(
                "INSERT INTO thread_additional_projects (thread_id, project_id) "
                "VALUES (?, ?)",
                (thread_id, additional_id),
            )
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            db.execute(
                "INSERT INTO thread_additional_projects (thread_id, project_id) "
                "VALUES (?, ?)",
                (thread_id, uuid7().hex),
            )
    with sqlite3.connect(database) as db:
        before = list(db.iterdump())
    with pytest.raises(RuntimeError, match="threads have additional projects"):
        command.downgrade(config, "3b056ca1c824")
    with sqlite3.connect(database) as db:
        assert list(db.iterdump()) == before
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        db.execute("DELETE FROM thread_additional_projects")
    command.downgrade(config, "3b056ca1c824")
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT * FROM projects ORDER BY id").fetchall() == projects
        assert db.execute("SELECT * FROM threads ORDER BY id").fetchall() == threads
        assert (
            db.execute("PRAGMA table_info(thread_additional_projects)").fetchall() == []
        )
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "3b056ca1c824",
        )
