"""The archive migration must preserve historical JSON and message references."""

import asyncio
import sqlite3
from pathlib import Path
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config
from octomate_cli import deployment
from pydantic_ai.messages import TextPart
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate.config.database import database_settings
from octomate.database import async_session
from octomate.models.messages import MessageParts
from octomate.schemas.messages import ModelResponse
from octomate.schemas.thread import Handoff
from tests.support.managers import a_conversation_manager, a_thread


async def test_message_parts_round_trip(
    in_memory_engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    thread_id = await a_thread()
    manager = a_conversation_manager()
    conversation = await manager.ensure(thread_id, agent_tentacle_id="inkling")
    response = ModelResponse(parts=[TextPart("searchable")])
    await manager.record_agent_run(conversation, str(uuid7()), [response])
    async with async_session() as session:
        session.add(
            Handoff(
                thread_id=thread_id,
                source_model_message_id=response.id,
                to_agent_tentacle_id="codex",
            )
        )
        await session.commit()

    source_path = in_memory_engine.url.database
    assert source_path is not None
    copy = tmp_path / "archive.sqlite3"
    with sqlite3.connect(source_path) as source, sqlite3.connect(copy) as target:
        source.backup(target)
    url = f"sqlite+aiosqlite:///{copy}"
    monkeypatch.setenv("OCTOMATE_DB_URL", url)
    monkeypatch.setattr(database_settings, "db_url", url)
    monkeypatch.setattr("logging.config.fileConfig", Mock())
    assert make_url(database_settings.db_url).database == str(copy)
    config = Config(str(deployment.ALEMBIC_INI))
    await asyncio.to_thread(command.stamp, config, "head")
    await asyncio.to_thread(command.downgrade, config, "9e9ec631c887")

    # A current Pydantic serializer would discard the unknown field and whitespace.
    legacy = (
        '[{ "part_kind":"text", "content":"searchable", "legacy":"'
        + "图" * 512
        + '" }]'
    )
    with sqlite3.connect(copy) as db:
        db.execute("UPDATE model_messages SET parts = ?", (legacy,))

    await asyncio.to_thread(command.upgrade, config, "831ca624c47e")
    with sqlite3.connect(copy) as db:
        [(raw, text)] = db.execute("SELECT parts, message_text FROM model_messages")
        assert text == "searchable"
        assert len(raw) < len(legacy.encode())
        assert MessageParts.decode(raw) == legacy.encode()
        assert db.execute(
            "SELECT source_model_message_id FROM channel_handoffs"
        ).fetchall() == [(response.id.hex,)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []

    await asyncio.to_thread(command.downgrade, config, "9e9ec631c887")
    with sqlite3.connect(copy) as db:
        assert db.execute("SELECT parts FROM model_messages").fetchall() == [(legacy,)]
        assert db.execute(
            "SELECT source_model_message_id FROM channel_handoffs"
        ).fetchall() == [(response.id.hex,)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
