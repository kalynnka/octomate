"""The storage cutover keeps projects, legacy volume identities, and files."""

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


def test_cutover_retains_legacy_storage_without_running_git(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "volumes.sqlite3"
    url = f"sqlite+aiosqlite:///{database}"
    monkeypatch.setenv("OCTOMATE_DB_URL", url)
    monkeypatch.setattr(database_settings, "db_url", url)
    monkeypatch.setattr("logging.config.fileConfig", Mock())
    resolved_database = make_url(database_settings.db_url).database
    assert resolved_database is not None
    assert Path(resolved_database).resolve() == database
    config = Config(str(deployment.ALEMBIC_INI))
    command.upgrade(config, "9ff13dd227c0")
    owner, project, canonical, mirror, tree, thread = [uuid7().hex for _ in range(6)]
    for name in ("canonical", "mirror", "tree"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "work.txt").write_text(name)
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(
            "INSERT INTO users (id, username, name) VALUES (?, 'owner', 'Owner')",
            (owner,),
        )
        db.execute(
            "INSERT INTO volumes (id, owner_id, storage, kind, ephemeral, created_at, last_used_at) "
            "VALUES (?, ?, ?, 'git', 0, '2026-12-03', '2026-12-03')",
            (
                canonical,
                owner,
                json.dumps(
                    {"kind": "host-directory", "path": str(tmp_path / "canonical")}
                ),
            ),
        )
        db.execute(
            "INSERT INTO projects (id, owner_id, volume_id, name, root, extra_roots, kind, remote_url) "
            "VALUES (?, ?, ?, 'repo', ?, '[]', 'github', 'https://github.com/example/repo')",
            (project, owner, canonical, str(tmp_path / "canonical")),
        )
        db.execute(
            "INSERT INTO threads (id, kind, owner_id, project_id, chat_type, chat_id, "
            "channel_tentacle_id, status, created_at, updated_at) VALUES "
            "(?, 'thread', ?, ?, 'thread', 'chat', 'native', 'idle', '2026-12-03', '2026-12-03')",
            (thread, owner, project),
        )
        db.execute(
            "INSERT INTO volumes (id, storage, kind, usage, ephemeral, project_id, created_at, last_used_at) "
            "VALUES (?, ?, 'git', 'mirror', 0, ?, '2026-12-03', '2026-12-03')",
            (
                mirror,
                json.dumps(
                    {"kind": "host-directory", "path": str(tmp_path / "mirror")}
                ),
                project,
            ),
        )
        db.execute(
            "INSERT INTO volumes (id, owner_id, storage, kind, usage, ephemeral, project_id, thread_id, mirror_id, created_at, last_used_at) "
            "VALUES (?, ?, ?, 'git', 'tree', 0, ?, ?, ?, '2026-12-03', '2026-12-03')",
            (
                tree,
                owner,
                json.dumps({"kind": "host-directory", "path": str(tmp_path / "tree")}),
                project,
                thread,
                mirror,
            ),
        )
        storage = db.execute("SELECT id, storage FROM volumes ORDER BY id").fetchall()
    command.upgrade(config, "head")
    command.check(config)
    with sqlite3.connect(database) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert (
            db.execute("SELECT id, storage FROM volumes ORDER BY id").fetchall()
            == storage
        )
        assert db.execute(
            "SELECT id, owner_id, volume_id, name FROM projects"
        ).fetchall() == [(project, owner, canonical, "repo")]
        assert db.execute(
            "SELECT project_id, worktree FROM threads WHERE id = ?", (thread,)
        ).fetchone() == (project, 0)
        assert db.execute(
            "SELECT usage, thread_id, ephemeral FROM volumes WHERE id IN (?, ?)",
            (mirror, tree),
        ).fetchall() == [(None, None, 0), (None, None, 0)]
    for name in ("canonical", "mirror", "tree"):
        assert (tmp_path / name / "work.txt").read_text() == name
    with pytest.raises(RuntimeError, match="backup"):
        command.downgrade(config, "9ff13dd227c0")
