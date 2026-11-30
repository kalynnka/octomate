"""Legacy project ownership is assigned to the selected stored user with SQL."""

import json
import logging
import sqlite3
from pathlib import Path
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from arcanus.materia.sqlalchemy.database import Session
from octomate_cli import deployment
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from uuid_utils.compat import uuid7

from octomate.config.database import database_settings
from octomate.schemas.base import sqlalchemy_materia
from octomate.schemas.project import GithubProject, Project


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
            "SELECT id, name, root, extra_roots, description, enabled "
            "FROM projects ORDER BY id"
        ).fetchall()
        sources = {
            name: json.loads(source)
            for name, source in db.execute("SELECT name, upstream FROM projects")
        }
        threads = db.execute("SELECT * FROM threads ORDER BY id").fetchall()
    command.upgrade(config, "3b056ca1c824")
    command.check(config)
    engine = create_engine(f"sqlite:///{database}")
    try:
        with sqlalchemy_materia, Session(bind=engine) as session:
            projects = {
                project.name: project for project in session.list(Project, limit=None)
            }
            assert type(projects["local"]) is Project
            remote = projects["remote"]
            assert isinstance(remote, GithubProject)
            assert remote.remote_url == sources["remote"]["url"]
            assert projects["local"].root == Path(sources["local"]["path"])
    finally:
        engine.dispose()
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        assert (
            db.execute(
                "SELECT id, name, root, extra_roots, description, enabled "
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
        with pytest.raises(sqlite3.IntegrityError, match="NOT NULL"):
            db.execute("UPDATE projects SET kind = NULL")
        assert {row[1] for row in db.execute("PRAGMA table_info(projects)")} >= {
            "kind",
            "remote_url",
            "owner_id",
        }
        assert "upstream" not in {
            row[1] for row in db.execute("PRAGMA table_info(projects)")
        }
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
        assert {
            name: json.loads(source)
            for name, source in db.execute("SELECT name, upstream FROM projects")
        } == sources
        assert (
            db.execute(
                "SELECT id, name, root, extra_roots, description, enabled "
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


@pytest.mark.parametrize(
    ("direction", "incompatible"),
    [("upgrade", False), ("downgrade", False), ("upgrade", True)],
)
def test_failed_owner_migration_restores_schema_and_data(
    legacy_projects: tuple[Path, Config],
    monkeypatch: pytest.MonkeyPatch,
    direction: str,
    incompatible: bool,
) -> None:
    database, config = legacy_projects
    if incompatible:
        with sqlite3.connect(database) as db:
            db.execute(
                "UPDATE projects SET upstream = ? WHERE name = 'local'",
                ('{"kind":"unknown"}',),
            )
    if direction == "downgrade":
        command.upgrade(config, "3b056ca1c824")
    with sqlite3.connect(database) as db:
        before = list(db.iterdump())
    run_migrations = MigrationContext.run_migrations

    def fail_before_commit(context: MigrationContext) -> None:
        run_migrations(context)
        raise RuntimeError("Injected migration failure")

    monkeypatch.setattr(MigrationContext, "run_migrations", fail_before_commit)
    migrate = command.upgrade if direction == "upgrade" else command.downgrade
    target = "3b056ca1c824" if direction == "upgrade" else "14cf9e689624"
    with pytest.raises(RuntimeError, match="Injected migration failure"):
        migrate(config, target)
    with sqlite3.connect(database) as db:
        assert list(db.iterdump()) == before
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(
    "source",
    [
        {"kind": "directory", "path": "/another/source"},
        {"kind": "remote", "url": "https://gitlab.com/test/repo.git"},
        {"kind": "unknown"},
    ],
)
def test_incompatible_legacy_source_warns_and_preserves_bindings(
    legacy_projects: tuple[Path, Config],
    source: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    database, config = legacy_projects
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(
            "UPDATE projects SET upstream = ? WHERE name = 'local'",
            (json.dumps(source),),
        )
        project = db.execute(
            "SELECT id, root FROM projects WHERE name = 'local'"
        ).fetchone()
        db.execute(
            "INSERT INTO volumes "
            "(id, kind, usage, ephemeral, project_id, storage, created_at, last_used_at) "
            "VALUES (?, 'git', 'mirror', 0, ?, ?, '2026-11-30', '2026-11-30')",
            (
                uuid7().hex,
                project[0],
                json.dumps({"kind": "host-directory", "path": "/legacy/mirror"}),
            ),
        )
        threads = db.execute("SELECT * FROM threads ORDER BY id").fetchall()
        volumes = db.execute("SELECT * FROM volumes ORDER BY id").fetchall()
    with caplog.at_level(logging.WARNING):
        command.upgrade(config, "3b056ca1c824")
    assert "Ignoring incompatible legacy sources for projects ['local']" in caplog.text
    with sqlite3.connect(database) as db:
        assert db.execute(
            "SELECT id, root, kind, remote_url, enabled FROM projects WHERE name = 'local'"
        ).fetchone() == (*project, "project", None, 0)
        assert db.execute(
            "SELECT kind, remote_url FROM projects WHERE name = 'remote'"
        ).fetchone() == ("github", "https://github.com/test/repo.git")
        assert db.execute("SELECT * FROM threads ORDER BY id").fetchall() == threads
        assert db.execute("SELECT * FROM volumes ORDER BY id").fetchall() == volumes
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
