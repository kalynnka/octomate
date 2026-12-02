"""Native snapshots preserve artifacts without copying another session or queue."""

import base64
import json
import sqlite3
from pathlib import Path

import pytest
from octomate_cli.tentacles.zcode.history import HistoryStore
from octomate_protocol.zcode_history import HistoryArtifact, NativeHistory
from pydantic import ValidationError
from uuid_utils.compat import uuid7


@pytest.fixture
def native_store(tmp_path: Path) -> tuple[HistoryStore, str]:
    store = HistoryStore(tmp_path / "source")
    store.path.parent.mkdir(parents=True)
    sid, message, parent, artifact = (str(uuid7()) for _ in range(4))
    uri = f"zcode-artifact://{parent}/{artifact}"
    directory = store.root / "cli/artifacts" / parent
    directory.mkdir(parents=True)
    (directory / f"attachment-{artifact}.txt").write_bytes(
        b"data:image/png;base64,fixture"
    )
    with sqlite3.connect(store.path) as db:
        db.executescript("""
            CREATE TABLE schema_migration (id TEXT PRIMARY KEY, checksum TEXT);
            INSERT INTO schema_migration VALUES ('fixture', 'checksum');
            CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT, task_type TEXT, parent_id TEXT);
            CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT REFERENCES session(id) ON DELETE CASCADE, data TEXT);
            CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT REFERENCES session(id) ON DELETE CASCADE, message_id TEXT REFERENCES message(id) ON DELETE CASCADE, data TEXT, time_updated INTEGER);
            CREATE TABLE session_entry (id TEXT PRIMARY KEY, session_id TEXT REFERENCES session(id) ON DELETE CASCADE, type TEXT, data TEXT);
            CREATE TABLE todo (session_id TEXT REFERENCES session(id) ON DELETE CASCADE, content TEXT);
            CREATE TABLE session_target (session_id TEXT REFERENCES session(id) ON DELETE CASCADE);
            CREATE TABLE session_input (session_id TEXT, status TEXT);
        """)
        db.execute(
            "INSERT INTO session VALUES (?, '/client/project', 'interactive', ?)",
            (sid, parent),
        )
        db.execute(
            "INSERT INTO session VALUES (?, '/client/unrelated', 'interactive', NULL)",
            (str(uuid7()),),
        )
        db.execute(
            "INSERT INTO message VALUES (?, ?, ?)",
            (message, sid, json.dumps({"role": "user"})),
        )
        db.execute(
            "INSERT INTO part VALUES (?, ?, ?, ?, 1000)",
            (
                str(uuid7()),
                sid,
                message,
                json.dumps(
                    {
                        "type": "file",
                        "mime": "image/png",
                        "url": uri,
                        "metadata": {"storageKind": "artifact"},
                    }
                ),
            ),
        )
        db.execute(
            "INSERT INTO session_entry VALUES (?, ?, 'runtime/model_selection', '{}')",
            (str(uuid7()), sid),
        )
        db.execute("INSERT INTO session_input VALUES (?, 'admitted')", (sid,))
    return store, sid


@pytest.fixture
def destination(native_store: tuple[HistoryStore, str], tmp_path: Path) -> HistoryStore:
    source, _ = native_store
    target = HistoryStore(tmp_path / "destination")
    target.path.parent.mkdir(parents=True)
    with sqlite3.connect(source.path) as src, sqlite3.connect(target.path) as dst:
        for (sql,) in src.execute("SELECT sql FROM sqlite_schema WHERE type='table'"):
            dst.execute(sql)
        dst.execute("INSERT INTO schema_migration VALUES ('fixture', 'checksum')")
    return target


def test_export_stage_preserves_cross_session_artifacts_and_excludes_queue(
    native_store: tuple[HistoryStore, str], destination: HistoryStore
) -> None:
    source, sid = native_store
    history = source.export(sid)
    history.require_portable()
    assert len(history.tables["session"]) == 1
    assert "session_input" not in history.tables
    destination.stage(history)
    copied = destination.export(sid)
    assert copied == history
    with sqlite3.connect(destination.path) as db:
        assert db.execute("SELECT count(*) FROM session_input").fetchone()[0] == 0
    destination.remove_staged(sid)
    with sqlite3.connect(destination.path) as db:
        assert db.execute("SELECT count(*) FROM message").fetchone()[0] == 0
    assert list((destination.root / "cli/artifacts").rglob("*.txt"))


def test_stage_rejects_schema_change_collision_and_foreign_session(
    native_store: tuple[HistoryStore, str], destination: HistoryStore
) -> None:
    source, sid = native_store
    history = source.export(sid)
    incompatible = history.model_copy(update={"migrations": {"fixture": "different"}})
    with pytest.raises(ValueError, match="schemas differ"):
        destination.stage(incompatible)
    destination.stage(history)
    with pytest.raises(ValueError, match="already exists"):
        destination.stage(history)
    payload = history.model_dump()
    payload["tables"]["message"][0]["session_id"] = str(uuid7())
    with pytest.raises(ValidationError, match="another session"):
        NativeHistory.model_validate(payload)


def test_missing_corrupt_and_traversal_artifacts_are_rejected(
    native_store: tuple[HistoryStore, str],
) -> None:
    source, sid = native_store
    history = source.export(sid)
    artifact = history.artifacts[0]
    with pytest.raises(ValidationError, match="digest"):
        HistoryArtifact.model_validate(
            {**artifact.model_dump(), "data": base64.b64encode(b"changed").decode()}
        )
    with pytest.raises(ValidationError, match="filename"):
        HistoryArtifact.model_validate(
            {**artifact.model_dump(), "filename": "../" + artifact.filename}
        )
    with pytest.raises(ValidationError, match="identity"):
        HistoryArtifact.model_validate(
            {**artifact.model_dump(), "uri": "zcode-artifact://../secret"}
        )
    history.artifacts.clear()
    with pytest.raises(ValueError, match="missing"):
        history.require_portable()
    next((source.root / "cli/artifacts").rglob("*.txt")).unlink()
    with pytest.raises(ValueError, match="missing"):
        source.export(sid)


def test_artifact_symlinks_cannot_escape_destination(
    native_store: tuple[HistoryStore, str], destination: HistoryStore, tmp_path: Path
) -> None:
    source, sid = native_store
    outside = tmp_path / "outside"
    outside.mkdir()
    (destination.root / "cli/artifacts").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        destination.stage(source.export(sid))
    assert not list(outside.rglob("*.txt"))


def test_stage_failure_rolls_back_rows_and_new_artifacts(
    native_store: tuple[HistoryStore, str], destination: HistoryStore
) -> None:
    source, sid = native_store
    history = source.export(sid)
    history.tables["message"][0]["unexpected_column"] = "invalid"
    with pytest.raises(ValueError, match="columns"):
        destination.stage(history)
    with sqlite3.connect(destination.path) as db:
        assert db.execute("SELECT count(*) FROM session").fetchone()[0] == 0
    assert not list((destination.root / "cli/artifacts").rglob("*.txt"))


def test_export_accepts_native_fork_but_rejects_background_session(
    native_store: tuple[HistoryStore, str],
) -> None:
    source, sid = native_store
    with sqlite3.connect(source.path) as db:
        db.execute("UPDATE session SET task_type='fork' WHERE id=?", (sid,))
    source.export(sid).require_portable()
    with sqlite3.connect(source.path) as db:
        db.execute("UPDATE session SET task_type='background' WHERE id=?", (sid,))
    with pytest.raises(ValueError, match="interactive"):
        source.export(sid)


def test_export_rejects_artifact_root_symlink(
    native_store: tuple[HistoryStore, str], tmp_path: Path
) -> None:
    source, sid = native_store
    artifacts = source.root / "cli/artifacts"
    outside = tmp_path / "outside"
    artifacts.rename(outside)
    artifacts.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="escapes"):
        source.export(sid)


def test_completed_compaction_keeps_summary_and_skips_failed(
    native_store: tuple[HistoryStore, str],
) -> None:
    source, sid = native_store
    summary, boundary = str(uuid7()), str(uuid7())
    with sqlite3.connect(source.path) as db:
        db.execute(
            "INSERT INTO message VALUES (?, ?, ?)",
            (summary, sid, json.dumps({"role": "user"})),
        )
        db.execute(
            "INSERT INTO part VALUES (?, ?, ?, ?, 2000)",
            (
                str(uuid7()),
                sid,
                summary,
                json.dumps({"type": "text", "text": "preserved summary"}),
            ),
        )
        for status in (
            "completed",
            "failed",
            "started",
            "retrying",
            "cancelled",
            "unknown",
        ):
            db.execute(
                "INSERT INTO part VALUES (?, ?, ?, ?, 2000)",
                (
                    str(uuid7()),
                    sid,
                    summary,
                    json.dumps(
                        {
                            "type": "compaction",
                            "timelineStatus": status,
                            "compactBoundary": {
                                "boundaryId": boundary,
                                "trigger": "manual",
                                "summaryMessageIds": [summary],
                            },
                        }
                    ),
                ),
            )
    result = source.compactions(sid)
    assert len(result.boundaries) == 1
    assert result.boundaries[0].id == boundary
    assert result.boundaries[0].summary == "preserved summary"
    assert result.boundaries[0].trigger == "manual"
    assert result.boundaries[0].timestamp == 2000
