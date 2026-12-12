"""Chinese index migrations preserve the ledger and remain visible to autogenerate."""

import asyncio
import sqlite3
from pathlib import Path
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.autogenerate import produce_migrations, render_python_code
from alembic.config import Config
from alembic.migration import MigrationContext
from octomate_cli import deployment
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate.config.database import database_settings
from octomate.managers import UserManager
from octomate.managers.thread import history_match_query
from octomate.migrations.history_search import HistoryIndexOp, include_name
from octomate.models import Base
from octomate.models.thread import ThreadMessageFTS
from octomate.nerve import Nerve
from octomate.schemas.events import MessageEvent
from octomate.schemas.segments import TextSegment
from octomate.schemas.user import UserProfile
from tests.support.managers import a_thread_manager


async def test_history_index_round_trip_and_backfill(
    in_memory_engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = a_thread_manager(nerve=Nerve(), users=UserManager())
    [message] = await manager.record_inbounds(
        [
            MessageEvent(
                tentacle_id="im",
                message_id="legacy",
                chat_type="group",
                shared=True,
                chat_id="alice",
                user_id="alice",
                sender=UserProfile(channel_user_id="alice", name="Alice"),
                segments=[TextSegment(data={"text": "今天部署corrected settings完成"})],
            )
        ]
    )
    source_path = in_memory_engine.url.database
    assert source_path is not None
    copy = tmp_path / "history.sqlite3"
    with sqlite3.connect(source_path) as source, sqlite3.connect(copy) as target:
        source.backup(target)
    url = f"sqlite+aiosqlite:///{copy}"
    monkeypatch.setenv("OCTOMATE_DB_URL", url)
    monkeypatch.setattr(database_settings, "db_url", url)
    monkeypatch.setattr("logging.config.fileConfig", Mock())
    config = Config(str(deployment.ALEMBIC_INI))
    await asyncio.to_thread(command.stamp, config, "ed9bae19879a")
    await asyncio.to_thread(command.downgrade, config, "a5eead0374db")
    with sqlite3.connect(copy) as db:
        before = db.execute("SELECT * FROM thread_messages").fetchall()
        assert db.execute(
            "SELECT message_text FROM thread_messages_fts"
        ).fetchall() == [(message.message_text,)]
    for _ in range(2):
        await asyncio.to_thread(command.upgrade, config, "head")
        await asyncio.to_thread(command.check, config)
        with sqlite3.connect(copy) as db:
            assert db.execute("SELECT * FROM thread_messages").fetchall() == before
            hits = db.execute(
                "SELECT message_id FROM thread_messages_fts WHERE message_text MATCH ? ORDER BY rank",
                (history_match_query("部署 correcting setting"),),
            ).fetchall()
            assert hits == [(message.id.hex,)]
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        await asyncio.to_thread(command.downgrade, config, "a5eead0374db")
        with sqlite3.connect(copy) as db:
            assert db.execute("SELECT * FROM thread_messages").fetchall() == before
            assert db.execute(
                "SELECT message_text FROM thread_messages_fts"
            ).fetchall() == [(message.message_text,)]


async def test_autogenerate_detects_history_definition_changes(
    in_memory_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        ThreadMessageFTS,
        "index_sql",
        tuple(
            statement.replace("porter unicode61", "unicode61")
            for statement in ThreadMessageFTS.index_sql
        ),
    )

    def inspect(connection: Connection) -> None:
        context = MigrationContext.configure(
            connection, opts={"include_name": include_name}
        )
        migration = produce_migrations(context, Base.metadata)
        operations = migration.upgrade_ops
        assert operations is not None
        index = [op for op in operations.ops if isinstance(op, HistoryIndexOp)]
        assert len(index) == len(operations.ops) == 1
        assert "history_search_text(message_text)" in index[0].statements[-1]
        rendered = render_python_code(operations)
        assert "op.execute(" in rendered
        assert "tokenize = 'unicode61'" in rendered
        assert migration.downgrade_ops is not None
        assert "porter unicode61" in render_python_code(migration.downgrade_ops)

    async with in_memory_engine.connect() as connection:
        await connection.run_sync(inspect)
