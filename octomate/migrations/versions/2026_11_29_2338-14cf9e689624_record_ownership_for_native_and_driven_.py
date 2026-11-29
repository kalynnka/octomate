"""Record thread ownership independently of agent and execution mode.

Existing threads belong to the first registered user who sent a message in them,
ordered by message time and then id. Threads without such a message remain unowned.

Revision ID: 14cf9e689624
Revises: 6be7bdf6bc41
Create Date: 2026-11-29 23:38:48.052751

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "14cf9e689624"
down_revision: str | Sequence[str] | None = "6be7bdf6bc41"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("threads", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "owner_id",
                sa.Uuid(),
                nullable=True,
                comment="The registered owner of this thread, independent of its agent or execution mode.",
            )
        )
        batch_op.create_foreign_key(
            "threads_owner_id_fkey", "users", ["owner_id"], ["id"]
        )

    op.execute(
        sa.text(
            """
            UPDATE threads
            SET owner_id = (
                SELECT user_profiles.user_id
                FROM thread_messages
                JOIN user_profiles ON user_profiles.id = thread_messages.sender_id
                WHERE thread_messages.thread_id = threads.id
                  AND thread_messages.direction = 'inbound'
                  AND thread_messages.actor_kind = 'human'
                  AND user_profiles.user_id IS NOT NULL
                ORDER BY thread_messages.happened_at, thread_messages.id
                LIMIT 1
            )
            WHERE owner_id IS NULL
            """
        )
    )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("threads", schema=None) as batch_op:
        batch_op.drop_constraint("threads_owner_id_fkey", type_="foreignkey")
        batch_op.drop_column("owner_id")
