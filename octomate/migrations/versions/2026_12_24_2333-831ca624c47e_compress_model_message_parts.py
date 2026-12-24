"""Compress the original message JSON and track stored transcript sizes separately.

Revision ID: 831ca624c47e
Revises: 9e9ec631c887
Create Date: 2026-12-24 23:33:41.697616

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import sqlite

from octomate.models.messages import MessageParts

# revision identifiers, used by Alembic.
revision: str = "831ca624c47e"
down_revision: str | Sequence[str] | None = "9e9ec631c887"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("files", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "compressed_size",
                sa.BigInteger(),
                nullable=True,
                comment="Byte length of the Zstandard frames in storage. NULL for uncompressed files.",
            )
        )

    # Shrink rows before SQLite copies the table. The function processes one row at a time.
    op.get_bind().connection.create_function("encode_parts", 1, MessageParts.encode)
    op.execute("UPDATE model_messages SET parts = encode_parts(CAST(parts AS BLOB))")
    with op.batch_alter_table("model_messages", schema=None) as batch_op:
        batch_op.alter_column(
            "parts",
            existing_type=sqlite.JSON(),
            type_=MessageParts(),
            existing_nullable=False,
        )


def downgrade() -> None:
    """Downgrade schema."""
    if op.get_bind().scalar(
        sa.text("SELECT 1 FROM files WHERE compressed_size IS NOT NULL LIMIT 1")
    ):
        raise RuntimeError(
            "Restore uncompressed files before dropping their compressed sizes"
        )
    with op.batch_alter_table("model_messages", schema=None) as batch_op:
        batch_op.alter_column(
            "parts",
            existing_type=MessageParts(),
            type_=sqlite.JSON(),
            existing_nullable=False,
        )

    op.get_bind().connection.create_function("decode_parts", 1, MessageParts.decode)
    op.execute("UPDATE model_messages SET parts = CAST(decode_parts(parts) AS TEXT)")

    with op.batch_alter_table("files", schema=None) as batch_op:
        batch_op.drop_column("compressed_size")
