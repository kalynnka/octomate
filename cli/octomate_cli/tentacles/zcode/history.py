"""Read and stage native storage beside ZCode, never on the core server.

SQL here is exclusively an adapter for ZCode's upstream database. Octomate's own
persistence remains owned by its managers. No uploaded schema or SQL is executed.
"""

import base64
import hashlib
import os
import sqlite3
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlsplit

from octomate_protocol.zcode_history import (
    ARTIFACT_REFERENCE,
    TABLES,
    CompactionHistory,
    HistoryArtifact,
    NativeHistory,
)


class HistoryStore:
    """Use one SQLite transaction for a snapshot or an exclusive temporary import."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or Path(
            os.environ.get(
                "ZCODE_STORAGE_DIR",
                str(
                    Path(os.environ.get("ZCODE_DATA_BASE_DIR", str(Path.home())))
                    / ".zcode"
                ),
            )
        )
        self.path = self.root / "cli/db/db.sqlite"

    def export(self, session_id: str, artifacts: bool = True) -> NativeHistory:
        with sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            tables = {
                table: [
                    dict(row)
                    for row in db.execute(
                        f"SELECT * FROM {table} WHERE {'id' if table == 'session' else 'session_id'}=?",
                        (session_id,),
                    )
                ]
                for table in TABLES
            }
            if not tables["session"]:
                raise ValueError("Native ZCode session is missing from local storage")
            history = NativeHistory.model_validate(
                {
                    "session_id": session_id,
                    "cwd": tables["session"][0]["directory"],
                    "migrations": dict(
                        db.execute("SELECT id, checksum FROM schema_migration")
                    ),
                    "tables": tables,
                }
            )
        if not artifacts:
            return history
        for uri in sorted(set(ARTIFACT_REFERENCE.findall(history.model_dump_json()))):
            parsed = urlsplit(uri)
            if not parsed.netloc or not parsed.path.strip("/"):
                raise ValueError("Invalid artifact reference")
            directory = self.root / "cli/artifacts" / parsed.netloc
            if directory.is_symlink() or not directory.resolve().is_relative_to(
                self.root.resolve()
            ):
                raise ValueError("Artifact reference escapes native storage")
            matches = [
                path for path in directory.iterdir() if parsed.path[1:] in path.name
            ]
            if len(matches) != 1 or matches[0].is_symlink() or not matches[0].is_file():
                raise ValueError("Referenced ZCode artifact is missing or ambiguous")
            data = matches[0].read_bytes()
            history.artifacts.append(
                HistoryArtifact(
                    uri=uri,
                    filename=matches[0].name,
                    data=base64.b64encode(data).decode(),
                    sha256=hashlib.sha256(data).hexdigest(),
                )
            )
        return history

    def stage(self, history: NativeHistory) -> None:
        """Insert source rows atomically; an existing identity is never overwritten."""
        history.require_portable()
        with (
            ExitStack() as rollback,
            sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True) as db,
        ):
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            if (
                dict(db.execute("SELECT id, checksum FROM schema_migration"))
                != history.migrations
            ):
                raise ValueError("ZCode history and installed runtime schemas differ")
            if db.execute(
                "SELECT 1 FROM session WHERE id=?", (history.session_id,)
            ).fetchone():
                raise ValueError(
                    "ZCode import source already exists in destination storage"
                )
            for artifact in history.artifacts:
                directory = self.root / "cli/artifacts" / urlsplit(artifact.uri).netloc
                target = directory / artifact.filename
                if (
                    directory.is_symlink()
                    or target.is_symlink()
                    or not directory.resolve().is_relative_to(self.root.resolve())
                ):
                    raise ValueError("Cannot import through an artifact symlink")
                directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                data = base64.b64decode(artifact.data, validate=True)
                if target.exists():
                    if target.read_bytes() != data:
                        raise ValueError("Existing ZCode artifact has different bytes")
                else:
                    with target.open("xb") as output:
                        rollback.callback(target.unlink)
                        target.chmod(0o600)
                        output.write(data)
            for table in TABLES:
                columns = [row[1] for row in db.execute(f"PRAGMA table_info({table})")]
                rows = history.tables[table]
                if any(set(row) != set(columns) for row in rows):
                    raise ValueError(
                        "ZCode history columns do not match the installed runtime"
                    )
                db.executemany(
                    f"INSERT INTO {table} VALUES ({','.join('?' for _ in columns)})",
                    [[row[column] for column in columns] for row in rows],
                )
            db.commit()
            rollback.pop_all()

    def remove_staged(self, session_id: str) -> None:
        with sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("DELETE FROM session WHERE id=?", (session_id,))

    def compactions(self, session_id: str) -> CompactionHistory:
        """Read completed boundaries without requiring attachment bytes."""
        return self.export(session_id, artifacts=False).compactions()
