"""Let attachment cards reuse a stored thumbnail without fetching the original.

Revision ID: 2b016d08cc59
Revises: a5eead0374db
Create Date: 2026-12-14 10:51:28.347608

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "2b016d08cc59"
down_revision: str | Sequence[str] | None = "a5eead0374db"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("files", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "thumbnail_id",
                sa.Uuid(),
                nullable=True,
                comment="Stored thumbnail for this file, when available.",
            )
        )
        batch_op.create_index(
            batch_op.f("ix_files_thumbnail_id"), ["thumbnail_id"], unique=False
        )
        batch_op.create_foreign_key(
            "fk_files_thumbnail_id_files",
            "files",
            ["thumbnail_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("files", schema=None) as batch_op:
        batch_op.drop_constraint("fk_files_thumbnail_id_files", type_="foreignkey")
        batch_op.drop_index(batch_op.f("ix_files_thumbnail_id"))
        batch_op.drop_column("thumbnail_id")
