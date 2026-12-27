"""Keep timing and pricing information available when reloading model responses.

Older responses have no recorded request timing or pricing override.

Revision ID: b7e6e5203515
Revises: df21aea705b6
Create Date: 2026-12-25 19:17:41.271887

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import octomate.models.base

# revision identifiers, used by Alembic.
revision: str = "b7e6e5203515"
down_revision: str | Sequence[str] | None = "df21aea705b6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("model_messages", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "request_timestamp",
                octomate.models.base.UTCDateTime(timezone=True),
                nullable=True,
                comment="When the model request that produced this response started.",
            )
        )
        batch_op.add_column(
            sa.Column(
                "duration",
                sa.Interval(),
                nullable=True,
                comment="Elapsed time from the start of the model request to the completed response.",
            )
        )
        batch_op.add_column(
            sa.Column(
                "pricing_provider",
                sa.String(),
                nullable=True,
                comment="Provider used to price this response when it differs from provider_name.",
            )
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("model_messages", schema=None) as batch_op:
        batch_op.drop_column("pricing_provider")
        batch_op.drop_column("duration")
        batch_op.drop_column("request_timestamp")
