"""Artifact lifetime migration preserves content and refuses unsafe rollback."""

import sqlite3
from pathlib import Path
from typing import Literal
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config
from octomate_cli import deployment
from sqlalchemy.engine import make_url
from uuid_utils.compat import uuid7

from octomate.config.database import database_settings


@pytest.mark.parametrize("new_kind", [None, "file", "deleted"])
def test_artifact_lifetime_migrates_a_copy_and_guards_downgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    new_kind: Literal["file", "deleted"] | None,
) -> None:
    original = tmp_path / "original.sqlite3"
    url = f"sqlite+aiosqlite:///{original}"
    monkeypatch.setenv("OCTOMATE_DB_URL", url)
    monkeypatch.setattr(database_settings, "db_url", url)
    monkeypatch.setattr("logging.config.fileConfig", Mock())
    assert make_url(database_settings.db_url).database == str(original)
    config = Config(str(deployment.ALEMBIC_INI))
    command.upgrade(config, "f4f214b262bb")
    owner, file_id = uuid7().hex, uuid7().hex
    with sqlite3.connect(original) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(
            "INSERT INTO users (id, username, name) VALUES (?, 'owner', 'Owner')",
            (owner,),
        )
        db.execute(
            "INSERT INTO files (id, owner_id, name, media_type, size, provider, key, created_at) "
            "VALUES (?, ?, 'index.html', 'text/html', 8, 'filesystem', 'saved', CURRENT_TIMESTAMP)",
            (file_id, owner),
        )
        db.execute(
            "INSERT INTO artifacts (id, owner_id, kind, title, created_at, file_id, mode) "
            "VALUES (?, ?, 'html', 'HTML', CURRENT_TIMESTAMP, ?, 'wide')",
            (uuid7().hex, owner, file_id),
        )
        db.execute(
            "INSERT INTO artifacts (id, owner_id, kind, title, created_at, source, invocation) "
            "VALUES (?, ?, 'mcp_app', 'App', CURRENT_TIMESTAMP, ?, ?)",
            (uuid7().hex, owner, '{"kind":"captured"}', '{"saved":"invocation"}'),
        )
        before = db.execute("SELECT * FROM artifacts ORDER BY id").fetchall()
    copy = tmp_path / "copy.sqlite3"
    with (
        sqlite3.connect(f"file:{original}?mode=ro", uri=True) as source,
        sqlite3.connect(copy) as target,
    ):
        source.backup(target)
    url = f"sqlite+aiosqlite:///{copy}"
    monkeypatch.setenv("OCTOMATE_DB_URL", url)
    monkeypatch.setattr(database_settings, "db_url", url)
    assert make_url(database_settings.db_url).database == str(copy)
    command.upgrade(config, "9e7c8f2dfd49")
    command.check(config)
    with sqlite3.connect(copy) as db:
        assert db.execute("SELECT * FROM artifacts ORDER BY id").fetchall() == [
            (*row, None) for row in before
        ]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        if new_kind is not None:
            db.execute(
                "INSERT INTO artifacts (id, owner_id, kind, title, created_at, file_id, deleted_at) "
                "VALUES (?, ?, ?, 'New', CURRENT_TIMESTAMP, ?, ?)",
                (
                    uuid7().hex,
                    owner,
                    new_kind,
                    file_id if new_kind == "file" else None,
                    "2026-12-08 00:00:00" if new_kind == "deleted" else None,
                ),
            )
    if new_kind is None:
        command.downgrade(config, "f4f214b262bb")
        with sqlite3.connect(copy) as db:
            assert (
                db.execute("SELECT * FROM artifacts ORDER BY id").fetchall() == before
            )
    else:
        with pytest.raises(RuntimeError, match="backup"):
            command.downgrade(config, "f4f214b262bb")
        with sqlite3.connect(copy) as db:
            assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
                "9e7c8f2dfd49",
            )
            assert db.execute("SELECT COUNT(*) FROM artifacts").fetchone() == (3,)
    with sqlite3.connect(original) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "f4f214b262bb",
        )
        assert db.execute("SELECT * FROM artifacts ORDER BY id").fetchall() == before
