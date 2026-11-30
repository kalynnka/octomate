"""Legacy project ownership is assigned to the selected stored user with SQL."""

import json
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


@pytest.fixture
def legacy_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Config]:
    database = tmp_path / "projects.sqlite3"
    url = f"sqlite+aiosqlite:///{database}"
    monkeypatch.setenv("OCTOMATE_DB_URL", url)
    monkeypatch.setattr(database_settings, "db_url", url)
    monkeypatch.setattr("logging.config.fileConfig", Mock())
    assert make_url(database_settings.db_url).database == str(database)
    config = Config(str(deployment.ALEMBIC_INI))
    command.upgrade(config, "14cf9e689624")
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executemany(
            "INSERT INTO users (id, username, name) VALUES (?, ?, ?)",
            [(uuid7().hex, name, name) for name in ("test", "bob")],
        )
        for name, source in (
            ("local", {"kind": "directory", "path": "/legacy/local"}),
            ("remote", {"kind": "remote", "url": "https://github.com/test/repo.git"}),
        ):
            project_id = uuid7().hex
            db.execute(
                "INSERT INTO projects "
                "(id, name, root, extra_roots, upstream, description, enabled) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    project_id,
                    name,
                    f"/legacy/{name}",
                    '["/legacy/extra"]',
                    json.dumps(source),
                    f"A {name} project",
                    name == "local",
                ),
            )
            db.execute(
                "INSERT INTO threads "
                "(id, kind, chat_type, chat_id, channel_tentacle_id, status, "
                "created_at, updated_at, project_id) "
                "VALUES (?, 'thread', 'thread', ?, 'native', 'idle', "
                "'2026-11-30', '2026-11-30', ?)",
                (uuid7().hex, name, project_id),
            )
    return database, config


def test_missing_legacy_owner_leaves_the_database_unchanged(
    legacy_projects: tuple[Path, Config],
) -> None:
    database, config = legacy_projects
    with sqlite3.connect(database) as db:
        db.execute("DELETE FROM users WHERE username = 'test'")
    with sqlite3.connect(database) as db:
        before = list(db.iterdump())
    with pytest.raises(RuntimeError, match="existing user named 'test'"):
        command.upgrade(config, "3b056ca1c824")
    with sqlite3.connect(database) as db:
        assert list(db.iterdump()) == before


def test_owner_assignment_preserves_projects_and_thread_bindings(
    legacy_projects: tuple[Path, Config],
) -> None:
    database, config = legacy_projects
    with sqlite3.connect(database) as db:
        before = db.execute(
            "SELECT id, name, root, extra_roots, upstream, description, enabled "
            "FROM projects ORDER BY id"
        ).fetchall()
        threads = db.execute("SELECT * FROM threads ORDER BY id").fetchall()
    command.upgrade(config, "3b056ca1c824")
    command.check(config)
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        assert (
            db.execute(
                "SELECT id, name, root, extra_roots, upstream, description, enabled "
                "FROM projects ORDER BY id"
            ).fetchall()
            == before
        )
        assert db.execute("SELECT * FROM threads ORDER BY id").fetchall() == threads
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute(
            "SELECT count(*) FROM projects JOIN users ON projects.owner_id = users.id "
            "WHERE users.username = 'test'"
        ).fetchone() == (2,)
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute("UPDATE projects SET name = 'local' WHERE name = 'remote'")
        with pytest.raises(sqlite3.IntegrityError, match="NOT NULL"):
            db.execute("UPDATE projects SET owner_id = NULL")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            db.execute("DELETE FROM users WHERE username = 'test'")
        db.execute(
            "UPDATE projects SET name = 'local', owner_id = "
            "(SELECT id FROM users WHERE username = 'bob') WHERE name = 'remote'"
        )
    with pytest.raises(RuntimeError, match="globally unique"):
        command.downgrade(config, "14cf9e689624")
    with sqlite3.connect(database) as db:
        db.execute("UPDATE projects SET name = 'remote' WHERE root = '/legacy/remote'")
    command.downgrade(config, "14cf9e689624")
    with sqlite3.connect(database) as db:
        assert (
            db.execute(
                "SELECT id, name, root, extra_roots, upstream, description, enabled "
                "FROM projects ORDER BY id"
            ).fetchall()
            == before
        )
        assert db.execute("SELECT * FROM threads ORDER BY id").fetchall() == threads
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_empty_project_registry_needs_no_legacy_owner(
    legacy_projects: tuple[Path, Config],
) -> None:
    database, config = legacy_projects
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("DELETE FROM threads")
        db.execute("DELETE FROM projects")
        db.execute("DELETE FROM users")
    command.upgrade(config, "3b056ca1c824")
    command.check(config)
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT count(*) FROM projects").fetchone() == (0,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
