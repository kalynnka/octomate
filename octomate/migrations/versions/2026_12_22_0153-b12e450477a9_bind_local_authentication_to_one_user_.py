"""Keep local ownership stable across restarts and configuration changes.

Leave existing installations unbound so setup cannot claim a registered user.

Revision ID: b12e450477a9
Revises: 418688a660cf
Create Date: 2026-12-22 01:53:03.062843

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b12e450477a9"
down_revision: str | Sequence[str] | None = "418688a660cf"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "local_owner",
        sa.Column(
            "id",
            sa.Integer(),
            autoincrement=False,
            nullable=False,
            comment="The only owner slot.",
        ),
        sa.Column(
            "user_id",
            sa.Uuid(),
            nullable=False,
            comment="Account provisioned by local setup.",
        ),
        sa.CheckConstraint("id = 1", name="ck_local_owner_singleton"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("local_owner")
