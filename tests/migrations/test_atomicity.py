"""A failed migration invocation restores its original schema and revision."""

import sqlite3
from pathlib import Path
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from octomate_cli import deployment
from sqlalchemy.engine import make_url

from octomate.config.database import database_settings


@pytest.mark.parametrize(
    ("start", "target", "direction"),
    [
        ("base", "14cf9e689624", "upgrade"),
        ("9ff13dd227c0", "4bf21a02c80d", "upgrade"),
        ("6be7bdf6bc41", "14cf9e689624", "upgrade"),
        ("14cf9e689624", "6be7bdf6bc41", "downgrade"),
        ("3b056ca1c824", "b3cf9e3be222", "upgrade"),
        ("b3cf9e3be222", "3b056ca1c824", "downgrade"),
        ("4bac7372a35a", "ed9bae19879a", "upgrade"),
        ("ed9bae19879a", "4bac7372a35a", "downgrade"),
        ("ed9bae19879a", "ff450c6a44d7", "upgrade"),
        ("ff450c6a44d7", "ed9bae19879a", "downgrade"),
    ],
)
def test_failed_migration_restores_schema_and_revision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    start: str,
    target: str,
    direction: str,
) -> None:
    database = tmp_path / "atomic.sqlite3"
    url = f"sqlite+aiosqlite:///{database}"
    monkeypatch.setenv("OCTOMATE_DB_URL", url)
    monkeypatch.setattr(database_settings, "db_url", url)
    monkeypatch.setattr("logging.config.fileConfig", Mock())
    assert make_url(database_settings.db_url).database == str(database)
    config = Config(str(deployment.ALEMBIC_INI))
    command.upgrade(config, start)
    with sqlite3.connect(database) as db:
        before = list(db.iterdump())

    run_migrations = MigrationContext.run_migrations

    def fail_before_commit(context: MigrationContext) -> None:
        run_migrations(context)
        raise RuntimeError("Injected migration failure")

    monkeypatch.setattr(MigrationContext, "run_migrations", fail_before_commit)
    migrate = command.upgrade if direction == "upgrade" else command.downgrade
    with pytest.raises(RuntimeError, match="Injected migration failure"):
        migrate(config, target)
    with sqlite3.connect(database) as db:
        assert list(db.iterdump()) == before
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
