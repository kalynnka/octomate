"""Restore client preferences across devices without migrating individual settings.

Revision ID: 930018989b85
Revises: 9e9ec631c887
Create Date: 2026-12-23 23:13:56.233480

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "930018989b85"
down_revision: str | Sequence[str] | None = "9e9ec631c887"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "preferences",
                sa.JSON(),
                server_default="{}",
                nullable=False,
                comment="Private backup of the account's client preferences.",
            )
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.drop_column("preferences")
