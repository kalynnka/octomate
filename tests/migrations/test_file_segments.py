"""Persisted segment kinds change without rewriting native payloads or history."""

import json
import sqlite3
from pathlib import Path
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config
from octomate_cli import deployment
from pydantic import TypeAdapter
from sqlalchemy.engine import make_url
from uuid_utils.compat import uuid7

from octomate.config.database import database_settings
from octomate.schemas.commands import CommandIntent, CommandOutcome
from octomate.schemas.segments import MessageSegment
from octomate.types.json import JsonObject

segments_adapter = TypeAdapter(list[MessageSegment])
outcome_adapter = TypeAdapter(CommandOutcome)


def test_image_segments_migrate_in_messages_and_command_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "file-segments.sqlite3"
    url = f"sqlite+aiosqlite:///{path}"
    monkeypatch.setenv("OCTOMATE_DB_URL", url)
    monkeypatch.setattr(database_settings, "db_url", url)
    monkeypatch.setattr("logging.config.fileConfig", Mock())
    assert make_url(database_settings.db_url).database == str(path)
    config = Config(str(deployment.ALEMBIC_INI))
    command.upgrade(config, "4bf21a02c80d")

    thread, profile = (uuid7().hex for _ in range(2))
    image_data: JsonObject = {
        "file": "/old/photo.jpg",
        "name": "opaque-key",
        "summary": "Photo",
    }
    image: JsonObject = {"type": "image", "data": image_data}
    card: JsonObject = {
        "type": "card",
        "data": {"payload": {"type": "image", "data": {"file": "native-key"}}},
    }
    file: JsonObject = {"type": "file", "data": {"file": "/existing/image.png"}}
    stored: JsonObject = {"type": "file", "data": {"file_id": str(uuid7())}}
    intent: JsonObject = {
        "command_id": "inspect",
        "arguments": '  {"type":"image"}  ',
        "attachments": [{"type": "image", "data": {"file": "/old/opaque"}}],
    }
    outcome: JsonObject = {
        "status": "completed",
        "segments": [
            {
                "type": "image",
                "data": {"file": "/old/output.webp", "media_type": "image/gif"},
            }
        ],
    }
    records = [
        (uuid7().hex, "message", "inbound", json.dumps([image, card]), None, None),
        (uuid7().hex, "message", "outbound", json.dumps([image]), None, None),
        (
            uuid7().hex,
            "command",
            "inbound",
            "[]",
            json.dumps(intent),
            json.dumps(outcome),
        ),
        (uuid7().hex, "message", "inbound", json.dumps([file, stored]), None, None),
        (uuid7().hex, "command", "inbound", "[]", '{"command_id":"pending"}', "null"),
        (
            uuid7().hex,
            "command",
            "inbound",
            "[]",
            '{"command_id":"failed"}',
            '{"status":"failed","message":"Error"}',
        ),
    ]
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(
            "INSERT INTO user_profiles (id, channel_tentacle_id, channel_user_id, name) "
            "VALUES (?, 'im', 'alice', 'Alice')",
            (profile,),
        )
        db.execute(
            "INSERT INTO threads (id, kind, chat_type, chat_id, channel_tentacle_id, "
            "status, created_at, updated_at) VALUES "
            "(?, 'group', 'group', 'chat', 'im', 'idle', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (thread,),
        )
        db.executemany(
            "INSERT INTO thread_messages (id, kind, direction, segments, intent, outcome, "
            "thread_id, sender_id, platform_message_id, happened_at, actor_kind, reply_id, "
            "user_id, raw, message_text, created_at) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, 'human', '', 'alice', "
            "'{\"type\":\"image\"}', 'Original searchable text', CURRENT_TIMESTAMP)",
            [(*record, thread, profile, record[0]) for record in records],
        )
        db.row_factory = sqlite3.Row
        before = {
            row["id"]: dict(row) for row in db.execute("SELECT * FROM thread_messages")
        }

    command.upgrade(config, "aae682b7e818")
    command.upgrade(config, "head")
    command.check(config)
    command.downgrade(config, "aae682b7e818")
    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        after = {
            row["id"]: dict(row) for row in db.execute("SELECT * FROM thread_messages")
        }
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []

    assert after.keys() == before.keys()
    for record_id, row in after.items():
        for key, value in row.items():
            if key not in {"segments", "intent", "outcome"}:
                assert value == before[record_id][key]
        segments_adapter.validate_json(row["segments"])
        if row["intent"] is not None:
            CommandIntent.model_validate_json(row["intent"])
        if row["outcome"] not in (None, "null"):
            outcome_adapter.validate_json(row["outcome"])

    inbound = json.loads(after[records[0][0]]["segments"])
    assert inbound == [
        {"type": "file", "data": {**image_data, "media_type": "image/jpeg"}},
        card,
    ]
    assert json.loads(after[records[1][0]]["segments"]) == [inbound[0]]
    command_intent = json.loads(after[records[2][0]]["intent"])
    assert command_intent["arguments"] == intent["arguments"]
    assert command_intent["attachments"] == [
        {"type": "file", "data": {"file": "/old/opaque", "media_type": "image/png"}}
    ]
    command_outcome = json.loads(after[records[2][0]]["outcome"])
    assert command_outcome["segments"] == [
        {
            "type": "file",
            "data": {"file": "/old/output.webp", "media_type": "image/gif"},
        }
    ]
    for record in records[3:]:
        assert after[record[0]] == before[record[0]]
    with pytest.raises(RuntimeError, match="backup"):
        command.downgrade(config, "4bf21a02c80d")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "aae682b7e818",
        )
