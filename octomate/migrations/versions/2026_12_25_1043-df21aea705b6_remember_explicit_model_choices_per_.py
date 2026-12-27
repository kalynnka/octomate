"""Keep explicit model choices with the conversation across follow-up turns.

Existing chat handoffs provide the most recent selection per target. A run's
reported model alone does not imply that the user chose an override.

Revision ID: df21aea705b6
Revises: 930018989b85
Create Date: 2026-12-25 10:43:06.816180

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "df21aea705b6"
down_revision: str | Sequence[str] | None = "930018989b85"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("conversations", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "model",
                sa.String(),
                nullable=True,
                comment="Explicit model route for this conversation. NULL inherits the user's default.",
            )
        )

    op.execute(
        """
        UPDATE conversations
        SET model = (
            SELECT to_model FROM channel_handoffs
            WHERE target_conversation_id = conversations.id
            ORDER BY created_at DESC, id DESC LIMIT 1
        )
        WHERE EXISTS (
            SELECT 1 FROM channel_handoffs
            WHERE target_conversation_id = conversations.id
        )
        """
    )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("conversations", schema=None) as batch_op:
        batch_op.drop_column("model")
