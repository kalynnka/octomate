"""Keep ledger references valid after removing an artifact's content.

File artifacts reuse the existing file reference column. Deleted artifacts retain
their identity and deletion time without content references. Older versions cannot
read either new variant, so downgrade requires their absence or a database backup.

Revision ID: 9e7c8f2dfd49
Revises: f4f214b262bb
Create Date: 2026-12-08 16:35:53.737459

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import octomate.models.base

revision: str = "9e7c8f2dfd49"
down_revision: str | Sequence[str] | None = "f4f214b262bb"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("artifacts", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "deleted_at",
                octomate.models.base.UTCDateTime(timezone=True),
                nullable=True,
                comment="When content was removed and the artifact became a tombstone, in UTC.",
            )
        )


def downgrade() -> None:
    """Downgrade schema."""
    if (
        op.get_bind()
        .execute(
            sa.text("SELECT 1 FROM artifacts WHERE kind IN ('file', 'deleted') LIMIT 1")
        )
        .first()
    ):
        raise RuntimeError(
            "File or deleted artifacts require restoring a pre-upgrade database backup"
        )
    with op.batch_alter_table("artifacts", schema=None) as batch_op:
        batch_op.drop_column("deleted_at")
