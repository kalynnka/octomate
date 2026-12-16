"""The history index migration preserves the ledger and backfills searchable text."""

import asyncio
import sqlite3
from pathlib import Path
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config
from octomate_cli import deployment
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate.config.database import database_settings
from octomate.managers import UserManager
from octomate.managers.thread import history_match_query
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
    await asyncio.to_thread(command.downgrade, config, "4bac7372a35a")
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
            assert db.execute(
                "SELECT name FROM sqlite_schema WHERE type = 'trigger' "
                "AND tbl_name = 'thread_messages'"
            ).fetchall() == [("thread_messages_fts_delete",)]
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        await asyncio.to_thread(command.downgrade, config, "4bac7372a35a")
        with sqlite3.connect(copy) as db:
            assert db.execute("SELECT * FROM thread_messages").fetchall() == before
            assert db.execute(
                "SELECT message_text FROM thread_messages_fts"
            ).fetchall() == [(message.message_text,)]
