"""The dependency-volume rename preserves storage and shared owner identity."""

import json
import sqlite3
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from octomate_cli import deployment
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from uuid_utils.compat import uuid7

from octomate.config.database import database_settings


@pytest.fixture(params=[False, True], ids=["absolute", "relative"])
def legacy_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> tuple[Path, Config, UUID, Path]:
    database = tmp_path / "environments.sqlite3"
    url = f"sqlite+aiosqlite:///{database}"
    monkeypatch.setenv("OCTOMATE_DB_URL", url)
    monkeypatch.setattr(database_settings, "db_url", url)
    monkeypatch.setattr("logging.config.fileConfig", Mock())
    resolved = make_url(database_settings.db_url).database
    assert resolved is not None
    assert Path(resolved).resolve() == database.resolve()
    config = Config(str(deployment.ALEMBIC_INI))
    command.upgrade(config, "aae682b7e818")
    owner_id, volume_id = uuid7(), uuid7()
    cache = tmp_path / "volumes" / str(owner_id) / "cache"
    (cache / "uv").mkdir(parents=True)
    (cache / "uv/package.whl").write_bytes(b"retained package")
    storage_path = cache.relative_to(tmp_path) if request.param else cache
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(
            "INSERT INTO users (id, username, name) VALUES (?, 'owner', 'Owner')",
            (owner_id.hex,),
        )
        db.executemany(
            "INSERT INTO volumes (id, owner_id, storage, usage, ephemeral, "
            "created_at, last_used_at) VALUES (?, ?, ?, ?, 0, "
            "'2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00')",
            [
                (
                    volume_id.hex if usage == "cache" else uuid7().hex,
                    owner_id.hex,
                    json.dumps({"kind": "host-directory", "path": str(storage_path)}),
                    usage,
                )
                for usage in ("cache", "attachments", "home", "memory", None)
            ],
        )
    return database, config, volume_id, cache


def test_environment_rename_preserves_storage_and_owner_uniqueness(
    legacy_cache: tuple[Path, Config, UUID, Path],
) -> None:
    database, config, volume_id, cache = legacy_cache
    fields = "id, owner_id, storage, ephemeral, thread_id, created_at, last_used_at"
    with sqlite3.connect(database) as db:
        before = db.execute(f"SELECT {fields} FROM volumes ORDER BY id").fetchall()
        original = db.execute("SELECT * FROM volumes ORDER BY id").fetchall()
    command.upgrade(config, "f4f214b262bb")
    command.upgrade(config, "head")
    command.check(config)
    command.downgrade(config, "f4f214b262bb")
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        assert (
            db.execute(f"SELECT {fields} FROM volumes ORDER BY id").fetchall() == before
        )
        assert db.execute(
            "SELECT usage FROM volumes WHERE id = ?", (volume_id.hex,)
        ).fetchone() == ("environments",)
        assert db.execute(
            "SELECT count(*) FROM volumes WHERE usage = 'cache'"
        ).fetchone() == (0,)
        for usage in ("environments", "attachments", "home", "memory"):
            with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
                db.execute(
                    "INSERT INTO volumes (id, owner_id, storage, usage, ephemeral, created_at, last_used_at) "
                    "SELECT ?, owner_id, storage, usage, ephemeral, created_at, last_used_at "
                    "FROM volumes WHERE usage = ?",
                    (uuid7().hex, usage),
                )
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert (cache / "uv/package.whl").read_bytes() == b"retained package"
    assert not cache.with_name("environments").exists()
    command.downgrade(config, "aae682b7e818")
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT * FROM volumes ORDER BY id").fetchall() == original
    assert (cache / "uv/package.whl").read_bytes() == b"retained package"


def test_conflicting_environment_rolls_back_the_entire_migration(
    legacy_cache: tuple[Path, Config, UUID, Path],
) -> None:
    database, config, volume_id, _ = legacy_cache
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO volumes (id, owner_id, storage, usage, ephemeral, created_at, last_used_at) "
            "SELECT ?, owner_id, storage, 'environments', ephemeral, created_at, last_used_at "
            "FROM volumes WHERE id = ?",
            (uuid7().hex, volume_id.hex),
        )
    with sqlite3.connect(database) as db:
        before = list(db.iterdump())
    with pytest.raises(IntegrityError, match="UNIQUE"):
        command.upgrade(config, "f4f214b262bb")
    with sqlite3.connect(database) as db:
        assert list(db.iterdump()) == before
