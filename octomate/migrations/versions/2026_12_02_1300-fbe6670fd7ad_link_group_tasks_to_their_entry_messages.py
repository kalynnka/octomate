"""Resolve quoted group requests to their original owner-controlled tasks.

Keep the source message in the public ledger without binding it to model history.
Historical tasks have no reliable entry link, so leave those references unset.

Revision ID: fbe6670fd7ad
Revises: ebe6d652d0c8
Create Date: 2026-12-02 13:00:46.809236

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "fbe6670fd7ad"
down_revision: str | Sequence[str] | None = "ebe6d652d0c8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("threads", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "entry_message_id",
                sa.Uuid(),
                nullable=True,
                comment="The group-main message that started this task; NULL for tasks without a recorded entry.",
            )
        )
        batch_op.create_index(
            batch_op.f("ix_threads_entry_message_id"), ["entry_message_id"], unique=True
        )
        batch_op.create_foreign_key(
            "threads_entry_message_id_fkey",
            "thread_messages",
            ["entry_message_id"],
            ["id"],
            ondelete="SET NULL",
            use_alter=True,
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("threads", schema=None) as batch_op:
        batch_op.drop_constraint("threads_entry_message_id_fkey", type_="foreignkey")
        batch_op.drop_index(batch_op.f("ix_threads_entry_message_id"))
        batch_op.drop_column("entry_message_id")
