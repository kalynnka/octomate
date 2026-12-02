"""Existing DM ownership is backfilled without changing the database schema."""

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config
from octomate_cli import deployment
from sqlalchemy.engine import make_url
from uuid_utils.compat import uuid7

from octomate.config.database import database_settings

PREVIOUS_REVISION = "3b056ca1c824"
REVISION = "ebe6d652d0c8"
USER_IDS = {name: uuid7().hex for name in ("alice", "bob")}
PROFILE_IDS = {name: uuid7().hex for name in ("alice", "bob", "unknown")}
NOW = datetime.now(UTC)


@pytest.fixture
def migration_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Config]:
    database = tmp_path / "dm-owners.sqlite3"
    url = f"sqlite+aiosqlite:///{database}"
    monkeypatch.setenv("OCTOMATE_DB_URL", url)
    monkeypatch.setattr(database_settings, "db_url", url)
    monkeypatch.setattr("logging.config.fileConfig", Mock())
    assert make_url(database_settings.db_url).database == str(database)
    config = Config(str(deployment.ALEMBIC_INI))
    command.upgrade(config, PREVIOUS_REVISION)
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executemany(
            "INSERT INTO users (id, username, name) VALUES (?, ?, ?)",
            [(user_id, name, name) for name, user_id in USER_IDS.items()],
        )
        db.executemany(
            "INSERT INTO user_profiles "
            "(id, channel_tentacle_id, user_id, channel_user_id, name) "
            "VALUES (?, 'test', ?, ?, ?)",
            [
                (profile_id, USER_IDS.get(name), name, name)
                for name, profile_id in PROFILE_IDS.items()
            ],
        )
    return database, config


def insert_thread(
    db: sqlite3.Connection,
    *,
    owner: str | None = None,
    parent: str | None = None,
    kind: str = "dm",
) -> str:
    thread_id = uuid7().hex
    db.execute(
        "INSERT INTO threads "
        "(id, kind, chat_type, chat_id, channel_tentacle_id, status, "
        "created_at, updated_at, owner_id, parent_thread_id) "
        "VALUES (?, ?, ?, ?, 'test', 'idle', ?, ?, ?, ?)",
        (
            thread_id,
            kind,
            "dm" if kind == "dm" else "group",
            parent or thread_id,
            NOW.isoformat(),
            NOW.isoformat(),
            owner,
            parent,
        ),
    )
    db.execute(
        "INSERT INTO thread_ledgers (thread_id, ledger_id) VALUES (?, ?)",
        (thread_id, thread_id),
    )
    return thread_id


def insert_message(
    db: sqlite3.Connection,
    thread_id: str,
    sender: str,
    *,
    seconds: int = 0,
    direction: str = "inbound",
    actor: str = "human",
) -> str:
    message_id = uuid7().hex
    db.execute(
        "INSERT INTO thread_messages "
        "(id, thread_id, happened_at, direction, actor_kind, sender_id, "
        "created_at, reply_id, user_id, segments, raw) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, '', '', '[]', '')",
        (
            message_id,
            thread_id,
            (NOW + timedelta(seconds=seconds)).isoformat(),
            direction,
            actor,
            PROFILE_IDS[sender],
            NOW.isoformat(),
        ),
    )
    return message_id


def test_backfill_preserves_owners_and_uses_own_registered_messages(
    migration_database: tuple[Path, Config],
) -> None:
    database, config = migration_database
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        owned = insert_thread(db, owner=USER_IDS["bob"])
        insert_message(db, owned, "alice")
        chronological = insert_thread(db)
        for sender, seconds, direction, actor in (
            ("bob", 2, "inbound", "human"),
            ("unknown", -3, "inbound", "human"),
            ("bob", -2, "outbound", "human"),
            ("bob", -1, "inbound", "bot"),
            ("alice", 1, "inbound", "human"),
        ):
            insert_message(
                db,
                chronological,
                sender,
                seconds=seconds,
                direction=direction,
                actor=actor,
            )
        tied = insert_thread(db)
        insert_message(db, tied, "alice")
        insert_message(db, tied, "bob")
        alias = insert_thread(db, parent=owned)
        grandchild = insert_thread(db, parent=alias)
        own_message = insert_thread(db, parent=owned)
        insert_message(db, own_message, "alice")
        group = insert_thread(db, kind="group")
        insert_message(db, group, "alice")
        db.execute(
            "INSERT INTO thread_ledgers (thread_id, ledger_id) VALUES (?, ?)",
            (alias, tied),
        )
        messages_before = db.execute(
            "SELECT * FROM thread_messages ORDER BY id"
        ).fetchall()

    command.upgrade(config, REVISION)
    with sqlite3.connect(database) as db:
        assert dict(db.execute("SELECT id, owner_id FROM threads")) == {
            owned: USER_IDS["bob"],
            chronological: USER_IDS["alice"],
            tied: USER_IDS["alice"],
            alias: USER_IDS["bob"],
            grandchild: USER_IDS["bob"],
            own_message: USER_IDS["alice"],
            group: None,
        }
        assert (
            db.execute("SELECT * FROM thread_messages ORDER BY id").fetchall()
            == messages_before
        )
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(("sender", "actor"), [("unknown", "human"), ("alice", "bot")])
def test_unresolved_owner_preserves_history_and_rolls_back_backfill(
    migration_database: tuple[Path, Config], sender: str, actor: str
) -> None:
    database, config = migration_database
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        insert_message(db, insert_thread(db), "alice")
        unresolved = insert_thread(db)
        message_id = insert_message(db, unresolved, sender, actor=actor)
        conversation_id, run_id, model_message_id = (uuid7().hex for _ in range(3))
        db.execute(
            "INSERT INTO conversations "
            "(id, thread_id, agent_tentacle_id, status, allowed_tools) "
            "VALUES (?, ?, 'test', 'idle', '[]')",
            (conversation_id, unresolved),
        )
        db.execute(
            "INSERT INTO agent_runs (id, conversation_id) VALUES (?, ?)",
            (run_id, conversation_id),
        )
        db.execute(
            "INSERT INTO conversation_runs (conversation_id, run_id) VALUES (?, ?)",
            (conversation_id, run_id),
        )
        db.execute(
            "INSERT INTO model_messages (id, run_id, kind, parts, state) "
            "VALUES (?, ?, 'response', '[]', 'complete')",
            (model_message_id, run_id),
        )
        db.execute(
            "INSERT INTO message_binding "
            "(thread_message_id, model_message_id, kind, run_id, position, created_at) "
            "VALUES (?, ?, 'text', ?, 0, ?)",
            (message_id, model_message_id, run_id, NOW.isoformat()),
        )
        before = list(db.iterdump())
    with pytest.raises(
        RuntimeError, match="DM threads still need a registered owner"
    ) as error:
        command.upgrade(config, REVISION)
    assert unresolved in str(error.value)
    with sqlite3.connect(database) as db:
        assert list(db.iterdump()) == before
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_upgrade_preserves_database_schema(
    migration_database: tuple[Path, Config],
) -> None:
    database, config = migration_database
    schema_query = (
        "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
    )
    with sqlite3.connect(database) as db:
        before = db.execute(schema_query).fetchall()
    command.upgrade(config, REVISION)
    with sqlite3.connect(database) as db:
        assert db.execute(schema_query).fetchall() == before


def test_downgrade_keeps_assigned_ownership(
    migration_database: tuple[Path, Config],
) -> None:
    database, config = migration_database
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        thread_id = insert_thread(db)
        insert_message(db, thread_id, "alice")
    command.upgrade(config, REVISION)
    command.downgrade(config, PREVIOUS_REVISION)
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA foreign_keys=ON")
        assert db.execute(
            "SELECT owner_id FROM threads WHERE id = ?", (thread_id,)
        ).fetchone() == (USER_IDS["alice"],)
        insert_thread(db)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
