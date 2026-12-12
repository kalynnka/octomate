"""Index Chinese keywords without changing stored message text.

Revision ID: ed9bae19879a
Revises: a5eead0374db
Create Date: 2026-12-12 21:24:00.918879

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "ed9bae19879a"
down_revision: str | Sequence[str] | None = "a5eead0374db"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("DROP TRIGGER IF EXISTS thread_messages_fts_delete")
    op.execute("DROP TRIGGER IF EXISTS thread_messages_fts_update")
    op.execute("DROP TRIGGER IF EXISTS thread_messages_fts_insert")
    op.execute("DROP TABLE IF EXISTS thread_messages_fts")
    op.execute(
        "CREATE VIRTUAL TABLE thread_messages_fts USING fts5(\n            message_id UNINDEXED,\n            message_text,\n            tokenize = 'porter unicode61'\n        )"
    )
    op.execute(
        "CREATE TRIGGER thread_messages_fts_insert\n        AFTER INSERT ON thread_messages\n        WHEN new.message_text IS NOT NULL AND new.message_text != ''\n        BEGIN\n            INSERT INTO thread_messages_fts (message_id, message_text)\n            VALUES (new.id, history_search_text(new.message_text));\n        END"
    )
    op.execute(
        "CREATE TRIGGER thread_messages_fts_update\n        AFTER UPDATE OF id, message_text ON thread_messages\n        WHEN old.id IS NOT new.id OR old.message_text IS NOT new.message_text\n        BEGIN\n            DELETE FROM thread_messages_fts\n            WHERE thread_messages_fts.message_id = old.id;\n            INSERT INTO thread_messages_fts (message_id, message_text)\n            SELECT new.id, history_search_text(new.message_text)\n            WHERE new.message_text IS NOT NULL AND new.message_text != '';\n        END"
    )
    op.execute(
        "CREATE TRIGGER thread_messages_fts_delete\n        AFTER DELETE ON thread_messages\n        WHEN old.message_text IS NOT NULL AND old.message_text != ''\n        BEGIN\n            DELETE FROM thread_messages_fts\n            WHERE thread_messages_fts.message_id = old.id;\n        END"
    )
    op.execute(
        "INSERT INTO thread_messages_fts (message_id, message_text) SELECT id, history_search_text(message_text) FROM thread_messages WHERE message_text IS NOT NULL AND message_text != ''"
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("DROP TRIGGER IF EXISTS thread_messages_fts_delete")
    op.execute("DROP TRIGGER IF EXISTS thread_messages_fts_update")
    op.execute("DROP TRIGGER IF EXISTS thread_messages_fts_insert")
    op.execute("DROP TABLE IF EXISTS thread_messages_fts")
    op.execute(
        "CREATE VIRTUAL TABLE thread_messages_fts USING fts5(\n            message_id UNINDEXED,\n            message_text,\n            tokenize = 'porter unicode61'\n        )"
    )
    op.execute(
        "CREATE TRIGGER thread_messages_fts_delete\n        AFTER DELETE ON thread_messages\n        WHEN old.message_text IS NOT NULL AND old.message_text != ''\n        BEGIN\n            DELETE FROM thread_messages_fts\n            WHERE thread_messages_fts.message_id = old.id;\n        END"
    )
    op.execute(
        "CREATE TRIGGER thread_messages_fts_insert\n        AFTER INSERT ON thread_messages\n        WHEN new.message_text IS NOT NULL AND new.message_text != ''\n        BEGIN\n            INSERT INTO thread_messages_fts (message_id, message_text)\n            VALUES (new.id, new.message_text);\n        END"
    )
    op.execute(
        "CREATE TRIGGER thread_messages_fts_update\n        AFTER UPDATE OF id, message_text ON thread_messages\n        WHEN old.id IS NOT new.id OR old.message_text IS NOT new.message_text\n        BEGIN\n            DELETE FROM thread_messages_fts\n            WHERE thread_messages_fts.message_id = old.id;\n            INSERT INTO thread_messages_fts (message_id, message_text)\n            SELECT new.id, new.message_text\n            WHERE new.message_text IS NOT NULL AND new.message_text != '';\n        END"
    )
    op.execute(
        "INSERT INTO thread_messages_fts (message_id, message_text) SELECT id, message_text FROM thread_messages WHERE message_text IS NOT NULL AND message_text != ''"
    )
