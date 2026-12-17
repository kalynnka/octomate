"""Preserve agent defaults while allowing project-specific execution habitats.

Revision ID: ff450c6a44d7
Revises: ed9bae19879a
Create Date: 2026-12-17 14:50:26.538614

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "ff450c6a44d7"
down_revision: str | Sequence[str] | None = "ed9bae19879a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("projects", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "habitat",
                sa.String(length=48),
                nullable=True,
                comment="Named project execution habitat. Null keeps the agent default.",
            )
        )
        batch_op.add_column(
            sa.Column(
                "keep_alive",
                sa.Boolean(),
                server_default=sa.text("0"),
                nullable=False,
                comment="Retain this project's runtime after its last active thread disconnects.",
            )
        )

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
                "usage IN ('memory', 'environments', 'attachments', 'native', 'srt', 'sbx', 'bubblewrap')"
            ),
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("volumes", schema=None) as batch_op:
        batch_op.drop_index(
            "uq_volumes_owner_slot",
            sqlite_where=sa.text(
                "usage IN ('memory', 'environments', 'attachments', 'native', 'srt', 'sbx', 'bubblewrap')"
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

    with op.batch_alter_table("projects", schema=None) as batch_op:
        batch_op.drop_column("keep_alive")
        batch_op.drop_column("habitat")
