"""Renaming an agent home updates storage paths without changing owner scope."""

import json
import sqlite3
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from arcanus.materia.sqlalchemy.database import Session
from octomate_cli import deployment
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from uuid_utils.compat import uuid7

from octomate.config.database import database_settings
from octomate.schemas.base import sqlalchemy_materia
from octomate.schemas.volumes import Volume


@pytest.fixture
def legacy_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Config, UUID]:
    database = tmp_path / "home.sqlite3"
    url = f"sqlite+aiosqlite:///{database}"
    monkeypatch.setenv("OCTOMATE_DB_URL", url)
    monkeypatch.setattr(database_settings, "db_url", url)
    monkeypatch.setattr("logging.config.fileConfig", Mock())
    assert make_url(database_settings.db_url).database == str(database)
    config = Config(str(deployment.ALEMBIC_INI))
    command.upgrade(config, "3b056ca1c824")
    owner_id, volume_id = uuid7(), uuid7()
    home = tmp_path / "volumes" / str(owner_id) / "config"
    home.mkdir(parents=True)
    (home / "MEMORY.md").write_text("Keep these notes")
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(
            "INSERT INTO users (id, username, name) VALUES (?, 'owner', 'Owner')",
            (owner_id.hex,),
        )
        db.executemany(
            "INSERT INTO volumes (id, owner_id, storage, kind, usage, ephemeral, "
            "created_at, last_used_at) VALUES (?, ?, ?, 'directory', ?, 0, "
            "'2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00')",
            [
                (
                    volume_id.hex,
                    owner_id.hex,
                    json.dumps({"kind": "host-directory", "path": str(home)}),
                    "config",
                ),
                (
                    uuid7().hex,
                    owner_id.hex,
                    json.dumps(
                        {"kind": "host-directory", "path": str(home.with_name("cache"))}
                    ),
                    "cache",
                ),
            ],
        )
    return database, config, volume_id


def test_home_rename_preserves_storage_and_owner_uniqueness(
    legacy_home: tuple[Path, Config, UUID],
) -> None:
    database, config, volume_id = legacy_home
    fields = "id, owner_id, kind, ephemeral, created_at, last_used_at"
    with sqlite3.connect(database) as db:
        before = db.execute(f"SELECT {fields} FROM volumes ORDER BY id").fetchall()
        original = db.execute("SELECT * FROM volumes ORDER BY id").fetchall()
        previous = Path(
            json.loads(
                db.execute(
                    "SELECT storage FROM volumes WHERE id = ?", (volume_id.hex,)
                ).fetchone()[0]
            )["path"]
        )
    command.upgrade(config, "b3cf9e3be222")
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        usage, storage = db.execute(
            "SELECT usage, storage FROM volumes WHERE id = ?", (volume_id.hex,)
        ).fetchone()
        assert usage == "home"
        home = Path(json.loads(storage)["path"])
        assert home == previous.with_name("home")
        assert previous.is_dir()
        assert not home.exists()
        previous.rename(home)
        assert (home / "MEMORY.md").read_text() == "Keep these notes"
        assert (
            db.execute(f"SELECT {fields} FROM volumes ORDER BY id").fetchall() == before
        )
        assert db.execute(
            "SELECT count(*) FROM volumes WHERE usage = 'config'"
        ).fetchone() == (0,)
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute(
                "INSERT INTO volumes (id, owner_id, storage, kind, usage, ephemeral, created_at, last_used_at) "
                "SELECT ?, owner_id, storage, kind, usage, ephemeral, created_at, last_used_at "
                "FROM volumes WHERE id = ?",
                (uuid7().hex, volume_id.hex),
            )
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    command.downgrade(config, "3b056ca1c824")
    with sqlite3.connect(database) as db:
        restored = db.execute("SELECT * FROM volumes ORDER BY id").fetchall()
        assert [(*row[:2], json.loads(row[2]), *row[3:]) for row in restored] == [
            (*row[:2], json.loads(row[2]), *row[3:]) for row in original
        ]


@pytest.mark.parametrize("relative", [False, True])
def test_native_profile_keeps_home_identity_and_protections(
    legacy_home: tuple[Path, Config, UUID],
    relative: bool,
) -> None:
    database, config, volume_id = legacy_home
    command.upgrade(config, "2b016d08cc59")
    with sqlite3.connect(database) as db:
        storage = json.loads(
            db.execute(
                "SELECT storage FROM volumes WHERE id = ?", (volume_id.hex,)
            ).fetchone()[0]
        )
        home_path = Path(storage["path"])
        home_path.with_name("config").rename(home_path)
        if relative:
            storage["path"] = str(home_path.relative_to(database.parent))
            db.execute(
                "UPDATE volumes SET storage = ? WHERE id = ?",
                (json.dumps(storage), volume_id.hex),
            )
    expected = Path(storage["path"]).parent / "profiles/native"
    command.upgrade(config, "head")
    engine = create_engine(f"sqlite:///{database}")
    try:
        with sqlalchemy_materia, Session(bind=engine) as session:
            home = session.get(Volume, volume_id)
            assert home is not None
            assert home.usage == "native"
            assert home.path == expected
            assert home.protected_paths == [
                ".claude/.credentials.json",
                ".codex/auth.json",
                ".codex/auth.lock",
                ".dsh/.credentials.yaml",
            ]
    finally:
        engine.dispose()
    with sqlite3.connect(database) as db:
        other = db.execute(
            "SELECT protected_paths FROM volumes WHERE id != ?", (volume_id.hex,)
        ).fetchone()
        assert json.loads(other[0]) == []
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    destination = database.parent / expected
    assert not destination.exists()
    destination.parent.mkdir()
    home_path.rename(destination)
    assert (destination / "MEMORY.md").read_text() == "Keep these notes"
    command.downgrade(config, "2b016d08cc59")
    with sqlite3.connect(database) as db:
        usage, restored = db.execute(
            "SELECT usage, storage FROM volumes WHERE id = ?", (volume_id.hex,)
        ).fetchone()
        assert usage == "home"
        assert json.loads(restored) == storage
    assert destination.is_dir()


def test_one_volume_per_owner_and_usage(
    legacy_home: tuple[Path, Config, UUID],
) -> None:
    database, config, volume_id = legacy_home
    command.upgrade(config, "head")
    insert = (
        "INSERT INTO volumes (id, owner_id, storage, usage, ephemeral, created_at, last_used_at) "
        "SELECT ?, owner_id, storage, ?, ephemeral, created_at, last_used_at "
        "FROM volumes WHERE id = ?"
    )
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        for usage in ("memory", "attachments", "srt", "sbx"):
            db.execute(insert, (uuid7().hex, usage, volume_id.hex))
        for usage in ("memory", "environments", "attachments", "native", "srt", "sbx"):
            with pytest.raises(
                sqlite3.IntegrityError,
                match=r"UNIQUE constraint failed: volumes\.owner_id, volumes\.usage",
            ):
                db.execute(insert, (uuid7().hex, usage, volume_id.hex))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_conflicting_native_profile_preserves_existing_home(
    legacy_home: tuple[Path, Config, UUID],
) -> None:
    database, config, volume_id = legacy_home
    command.upgrade(config, "2b016d08cc59")
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO volumes (id, owner_id, storage, usage, ephemeral, created_at, last_used_at) "
            "SELECT ?, owner_id, storage, 'native', ephemeral, created_at, last_used_at "
            "FROM volumes WHERE id = ?",
            (uuid7().hex, volume_id.hex),
        )
    with sqlite3.connect(database) as db:
        before = list(db.iterdump())
    with pytest.raises(IntegrityError, match="UNIQUE"):
        command.upgrade(config, "head")
    with sqlite3.connect(database) as db:
        assert list(db.iterdump()) == before


def test_conflicting_home_rolls_back_the_entire_migration(
    legacy_home: tuple[Path, Config, UUID],
) -> None:
    database, config, volume_id = legacy_home
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO volumes (id, owner_id, storage, kind, usage, ephemeral, created_at, last_used_at) "
            "SELECT ?, owner_id, storage, kind, 'home', ephemeral, created_at, last_used_at "
            "FROM volumes WHERE id = ?",
            (uuid7().hex, volume_id.hex),
        )
    with sqlite3.connect(database) as db:
        before = list(db.iterdump())
    with pytest.raises(IntegrityError, match="UNIQUE"):
        command.upgrade(config, "b3cf9e3be222")
    with sqlite3.connect(database) as db:
        assert list(db.iterdump()) == before
