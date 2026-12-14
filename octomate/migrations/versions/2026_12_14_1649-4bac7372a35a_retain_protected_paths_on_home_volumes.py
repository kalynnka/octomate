"""Retain home protections when agents are removed from configuration.

Existing homes may contain credentials from any built-in harness. Previous
custom declarations cannot be recovered from the volume record.

Revision ID: 4bac7372a35a
Revises: 2b016d08cc59
Create Date: 2026-12-14 16:49:31.255053

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "4bac7372a35a"
down_revision: str | Sequence[str] | None = "2b016d08cc59"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("volumes", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "protected_paths",
                sa.JSON(),
                server_default="[]",
                nullable=False,
                comment="Home-relative paths retained for sandbox protection after the declaring agent is removed.",
            )
        )

    volumes = sa.table(
        "volumes", sa.column("usage", sa.String), sa.column("protected_paths", sa.JSON)
    )
    op.execute(
        volumes.update()
        .where(volumes.c.usage == "home")
        .values(
            protected_paths=[
                ".claude/.credentials.json",
                ".codex/auth.json",
                ".codex/auth.lock",
                ".dsh/.credentials.yaml",
            ]
        )
    )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("volumes", schema=None) as batch_op:
        batch_op.drop_column("protected_paths")
