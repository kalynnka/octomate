"""Track cursor progress without changing thread activity or listing order.

Revision ID: 418688a660cf
Revises: ed9bae19879a
Create Date: 2026-12-20 14:15:18.861662

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "418688a660cf"
down_revision: str | Sequence[str] | None = "ed9bae19879a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "thread_cursors",
        sa.Column("thread_id", sa.Uuid(), nullable=False),
        sa.Column(
            "position",
            sa.Uuid(),
            nullable=True,
            comment="ID of the last message the agent accepted. Reading resumes after it.",
        ),
        sa.Column(
            "target",
            sa.Uuid(),
            nullable=True,
            comment="ID of the last message the owner asked the agent to read, inclusive.",
        ),
        sa.ForeignKeyConstraint(
            ["position"], ["thread_messages.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["target"], ["thread_messages.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(["thread_id"], ["threads.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("thread_id"),
    )
    with op.batch_alter_table("thread_cursors", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_thread_cursors_position"), ["position"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_thread_cursors_target"), ["target"], unique=False
        )

    op.execute(
        "INSERT INTO thread_cursors (thread_id, position) "
        "SELECT id, source_cursor_message_id FROM threads "
        "WHERE source_cursor_message_id IS NOT NULL"
    )
    # SQLite left the original cursor foreign key unnamed.
    with op.batch_alter_table(
        "threads", naming_convention={"fk": "%(table_name)s_%(column_0_name)s_fkey"}
    ) as batch_op:
        batch_op.drop_index(batch_op.f("ix_threads_source_cursor_message_id"))
        batch_op.drop_constraint(
            batch_op.f("threads_source_cursor_message_id_fkey"), type_="foreignkey"
        )
        batch_op.drop_column("source_cursor_message_id")


def downgrade() -> None:
    """Restore the last accepted message. The old schema has no target."""
    with op.batch_alter_table("threads", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("source_cursor_message_id", sa.Uuid(), nullable=True)
        )
        batch_op.create_foreign_key(
            batch_op.f("threads_source_cursor_message_id_fkey"),
            "thread_messages",
            ["source_cursor_message_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_index(
            batch_op.f("ix_threads_source_cursor_message_id"),
            ["source_cursor_message_id"],
            unique=False,
        )

    op.execute(
        "UPDATE threads SET source_cursor_message_id = "
        "(SELECT position FROM thread_cursors WHERE thread_id = threads.id)"
    )
    with op.batch_alter_table("thread_cursors", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_thread_cursors_target"))
        batch_op.drop_index(batch_op.f("ix_thread_cursors_position"))

    op.drop_table("thread_cursors")
