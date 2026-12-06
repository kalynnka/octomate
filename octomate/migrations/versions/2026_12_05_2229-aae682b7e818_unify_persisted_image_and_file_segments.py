"""Unify persisted images and files in ledger messages and command receipts.

Only typed segment containers change; native payloads and raw transcripts remain
intact. Image MIME types preserve the old image interpretation. The original
segment kind cannot be recovered after new file segments are written, so rollback
requires restoring the pre-upgrade database backup.

Revision ID: aae682b7e818
Revises: 4bf21a02c80d
Create Date: 2026-12-05 22:29:19.851440

"""

import mimetypes
from collections.abc import Sequence
from typing import TypedDict

import sqlalchemy as sa
from alembic import op
from pydantic import JsonValue, TypeAdapter

revision: str = "aae682b7e818"
down_revision: str | Sequence[str] | None = "4bf21a02c80d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

type JsonObject = dict[str, JsonValue]


class MessageRow(TypedDict):
    id: str
    segments: JsonValue
    intent: JsonObject | None
    outcome: JsonObject | None


row_adapter = TypeAdapter(MessageRow)
ledger = sa.table(
    "thread_messages",
    sa.column("id", sa.String()),
    sa.column("segments", sa.JSON()),
    sa.column("intent", sa.JSON()),
    sa.column("outcome", sa.JSON()),
)


def normalize_segments(value: JsonValue) -> bool:
    if not isinstance(value, list):
        raise ValueError("Persisted message segments must be a list")
    changed = False
    for segment in value:
        if not isinstance(segment, dict) or segment.get("type") != "image":
            continue
        data = segment.get("data")
        if not isinstance(data, dict):
            raise ValueError("Persisted image segment must contain a file location")
        file = data.get("file")
        if not isinstance(file, str):
            raise ValueError("Persisted image segment must contain a file location")
        name = data.get("name")
        if not data.get("media_type"):
            data["media_type"] = (
                mimetypes.guess_type(file)[0]
                or (mimetypes.guess_type(name)[0] if isinstance(name, str) else None)
                or "image/png"
            )
        segment["type"] = "file"
        changed = True
    return changed


def upgrade() -> None:
    connection = op.get_bind()
    for stored in connection.execute(sa.select(ledger)).mappings():
        row = row_adapter.validate_python(stored)
        updates: dict[str, JsonValue] = {}
        if normalize_segments(row["segments"]):
            updates["segments"] = row["segments"]
        intent = row["intent"]
        if intent is not None and normalize_segments(intent.get("attachments", [])):
            updates["intent"] = intent
        outcome = row["outcome"]
        if outcome is not None and normalize_segments(outcome.get("segments", [])):
            updates["outcome"] = outcome
        if updates:
            connection.execute(
                ledger.update().where(ledger.c.id == row["id"]).values(**updates)
            )


def downgrade() -> None:
    raise RuntimeError(
        "Restore the pre-upgrade database backup to recover image segment kinds"
    )
