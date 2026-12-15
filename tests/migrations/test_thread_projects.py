"""Additional workspace memberships preserve existing threads and primary projects."""

import json
import sqlite3
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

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
from octomate.schemas.project import Project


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
    command.upgrade(config, "fbe6670fd7ad")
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
        mirror_id = uuid7().hex
        db.execute(
            "INSERT INTO volumes (id, storage, kind, usage, ephemeral, project_id, "
            "created_at, last_used_at) VALUES (?, ?, 'git', 'mirror', 0, ?, "
            "'2026-12-01', '2026-12-01')",
            (
                mirror_id,
                json.dumps({"kind": "host-directory", "path": "mirrors/primary"}),
                primary_id,
            ),
        )
        mirror = db.execute(
            "SELECT * FROM volumes WHERE id = ?", (mirror_id,)
        ).fetchone()
    with sqlite3.connect(database) as db:
        before = list(db.iterdump())

    run_migrations = MigrationContext.run_migrations

    def fail_after_backfill(context: MigrationContext) -> None:
        run_migrations(context)
        raise RuntimeError("Injected failure after volume backfill")

    with monkeypatch.context() as patch:
        patch.setattr(MigrationContext, "run_migrations", fail_after_backfill)
        with pytest.raises(RuntimeError, match="after volume backfill"):
            command.upgrade(config, "b3cf9e3be222")
    with sqlite3.connect(database) as db:
        assert list(db.iterdump()) == before

    command.upgrade(config, "b3cf9e3be222")
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        assert [
            row[:-1] for row in db.execute("SELECT * FROM projects ORDER BY id")
        ] == projects
        assert db.execute("SELECT * FROM threads ORDER BY id").fetchall() == threads
        assert (
            db.execute("SELECT * FROM volumes WHERE id = ?", (mirror_id,)).fetchone()
            == mirror
        )
        source_volumes = db.execute(
            "SELECT p.id, p.root, v.id, v.owner_id, v.kind, v.storage, "
            "v.usage, v.thread_id, v.project_id, v.ephemeral FROM projects p "
            "JOIN volumes v ON v.id = p.volume_id ORDER BY p.id"
        ).fetchall()
        assert len(source_volumes) == 2
        for (
            project_id,
            root,
            volume_id,
            owner,
            kind,
            storage,
            usage,
            thread,
            project,
            ephemeral,
        ) in source_volumes:
            assert project_id in {primary_id, additional_id}
            assert UUID(volume_id).version == 7
            assert volume_id not in {primary_id, additional_id, mirror_id}
            assert owner == owner_id
            assert kind == "git"
            assert json.loads(storage) == {"kind": "host-directory", "path": root}
            assert (usage, thread, project, ephemeral) == (None, None, None, 0)
        with pytest.raises(sqlite3.IntegrityError, match="NOT NULL"):
            db.execute(
                "UPDATE projects SET volume_id = NULL WHERE id = ?", (primary_id,)
            )
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            db.execute(
                "UPDATE projects SET volume_id = ? WHERE id = ?",
                (uuid7().hex, primary_id),
            )
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute(
                "UPDATE projects SET volume_id = (SELECT volume_id FROM projects WHERE id = ?) WHERE id = ?",
                (additional_id, primary_id),
            )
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
        command.downgrade(config, "b3cf9e3be222@3b056ca1c824")
    with sqlite3.connect(database) as db:
        assert list(db.iterdump()) == before
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        db.execute("DELETE FROM thread_additional_projects")
    command.downgrade(config, "b3cf9e3be222@3b056ca1c824")
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT * FROM projects ORDER BY id").fetchall() == projects
        assert db.execute("SELECT * FROM threads ORDER BY id").fetchall() == threads
        assert (
            db.execute("PRAGMA table_info(thread_additional_projects)").fetchall() == []
        )
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "fbe6670fd7ad",
        )

    command.upgrade(config, "head")
    engine = create_engine(f"sqlite:///{database}")
    try:
        with sqlalchemy_materia, Session(bind=engine) as session:
            migrated = session.list(Project, limit=None)
            assert len(migrated) == 2
            for project in migrated:
                assert project.volume.value.id == project.volume_id
                assert project.volume.value.owner_id == project.owner_id
                assert project.volume.value.path == project.root
                assert project.volume.value.protected_paths == []
    finally:
        engine.dispose()
