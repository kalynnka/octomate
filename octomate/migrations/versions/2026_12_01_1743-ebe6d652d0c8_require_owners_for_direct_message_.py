"""Backfill owners for existing direct-message threads.

Preserve assigned owners, backfill from the first registered inbound human, and
let legacy children inherit the parent owner. Unresolved ownership aborts the
upgrade without changing history, so the operator can resolve it explicitly.

Revision ID: ebe6d652d0c8
Revises: 3b056ca1c824
Create Date: 2026-12-01 17:43:10.197976

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "ebe6d652d0c8"
down_revision: str | Sequence[str] | None = "3b056ca1c824"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Assign existing DM owners without guessing or deleting history."""
    connection = op.get_bind()
    connection.execute(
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
            WHERE kind = 'dm' AND owner_id IS NULL
            """
        )
    )
    connection.execute(
        sa.text(
            """
            WITH RECURSIVE dm_owners(id, owner_id) AS (
                SELECT id, owner_id FROM threads
                WHERE kind = 'dm' AND owner_id IS NOT NULL
                UNION ALL
                SELECT child.id, parent.owner_id FROM threads AS child
                JOIN dm_owners AS parent ON parent.id = child.parent_thread_id
                WHERE child.kind = 'dm' AND child.owner_id IS NULL
            )
            UPDATE threads
            SET owner_id = (
                SELECT owner_id FROM dm_owners WHERE dm_owners.id = threads.id
            )
            WHERE kind = 'dm' AND owner_id IS NULL AND parent_thread_id IS NOT NULL
            """
        )
    )
    unresolved = (
        connection.execute(
            sa.text(
                "SELECT id FROM threads WHERE kind = 'dm' AND owner_id IS NULL LIMIT 5"
            )
        )
        .scalars()
        .all()
    )
    if unresolved:
        raise RuntimeError(
            "DM threads still need a registered owner (up to 5 shown): "
            f"{', '.join(unresolved)}. Resolve their ownership before retrying."
        )


def downgrade() -> None:
    """Retain assigned owners; no schema changes to reverse."""
