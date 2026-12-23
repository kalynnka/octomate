"""Keep historical files protected until their lifecycle is known.

Revision ID: 9e9ec631c887
Revises: b12e450477a9
Create Date: 2026-12-23 23:11:07.536684

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import octomate.models.base

# revision identifiers, used by Alembic.
revision: str = "9e9ec631c887"
down_revision: str | Sequence[str] | None = "b12e450477a9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("files", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "expires_at",
                octomate.models.base.UTCDateTime(timezone=True),
                nullable=True,
                comment="When an unreferenced file becomes eligible for cleanup, in UTC. NULL keeps the file indefinitely.",
            )
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("files", schema=None) as batch_op:
        batch_op.drop_column("expires_at")
