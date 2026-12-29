"""Keep one temporary file volume per owner across concurrent threads.

Revision ID: 5e4bed121a63
Revises: 831ca624c47e
Create Date: 2026-12-28 22:51:39.233228

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "5e4bed121a63"
down_revision: str | Sequence[str] | None = "831ca624c47e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("volumes", schema=None) as batch_op:
        batch_op.drop_index(
            batch_op.f("uq_volumes_owner_usage"),
            sqlite_where=sa.text(
                "usage IN ('memory', 'environments', 'attachments', 'native', 'srt', 'sbx')"
            ),
        )
        batch_op.create_index(
            "uq_volumes_owner_slot",
            ["owner_id", "usage"],
            unique=True,
            sqlite_where=sa.text(
                "usage IN ('memory', 'environments', 'attachments', 'tmp', 'native', 'srt', 'sbx')"
            ),
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("volumes", schema=None) as batch_op:
        batch_op.drop_index(
            "uq_volumes_owner_slot",
            sqlite_where=sa.text(
                "usage IN ('memory', 'environments', 'attachments', 'tmp', 'native', 'srt', 'sbx')"
            ),
        )
        batch_op.create_index(
            batch_op.f("uq_volumes_owner_usage"),
            ["owner_id", "usage"],
            unique=True,
            sqlite_where=sa.text(
                "usage IN ('memory', 'environments', 'attachments', 'native', 'srt', 'sbx')"
            ),
        )
