"""Index Chinese keywords without changing stored message text.

Revision ID: ed9bae19879a
Revises: 4bac7372a35a
Create Date: 2026-12-16 17:31:27.259646

"""

from collections.abc import Sequence

from alembic import op

from octomate.history_search import history_search_text

# revision identifiers, used by Alembic.
revision: str = "ed9bae19879a"
down_revision: str | Sequence[str] | None = "4bac7372a35a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("DROP TRIGGER thread_messages_fts_insert")
    op.execute("DROP TRIGGER thread_messages_fts_update")
    op.execute("DELETE FROM thread_messages_fts")
    connection = op.get_bind()
    messages = connection.exec_driver_sql(
        "SELECT id, message_text FROM thread_messages "
        "WHERE message_text IS NOT NULL AND message_text != ''"
    )
    for batch in messages.partitions(500):
        connection.exec_driver_sql(
            "INSERT INTO thread_messages_fts (message_id, message_text) VALUES (?, ?)",
            [(row.id, history_search_text(row.message_text)) for row in batch],
        )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute(
        "CREATE TRIGGER thread_messages_fts_insert\n        AFTER INSERT ON thread_messages\n        WHEN new.message_text IS NOT NULL AND new.message_text != ''\n        BEGIN\n            INSERT INTO thread_messages_fts (message_id, message_text)\n            VALUES (new.id, new.message_text);\n        END"
    )
    op.execute(
        "CREATE TRIGGER thread_messages_fts_update\n        AFTER UPDATE OF id, message_text ON thread_messages\n        WHEN old.id IS NOT new.id OR old.message_text IS NOT new.message_text\n        BEGIN\n            DELETE FROM thread_messages_fts\n            WHERE thread_messages_fts.message_id = old.id;\n            INSERT INTO thread_messages_fts (message_id, message_text)\n            SELECT new.id, new.message_text\n            WHERE new.message_text IS NOT NULL AND new.message_text != '';\n        END"
    )
    op.execute("DELETE FROM thread_messages_fts")
    op.execute(
        "INSERT INTO thread_messages_fts (message_id, message_text) "
        "SELECT id, message_text FROM thread_messages "
        "WHERE message_text IS NOT NULL AND message_text != ''"
    )
