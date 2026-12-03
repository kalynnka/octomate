"""Keep a GitHub project bound to the owner-selected MCP installation.

Existing projects remain disconnected until an owner selects a connection.
Deleting an installation clears the binding without deleting project storage.

Revision ID: 82e7bdec5ddd
Revises: 9ff13dd227c0
Create Date: 2026-12-03 10:58:52.101079

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "82e7bdec5ddd"
down_revision: str | Sequence[str] | None = "9ff13dd227c0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("projects", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "mcp_id",
                sa.Uuid(),
                nullable=True,
                comment="The owner's selected GitHub MCP installation; null when no connection is selected or the installation was removed.",
            )
        )
        batch_op.create_index(
            batch_op.f("ix_projects_mcp_id"), ["mcp_id"], unique=False
        )
        batch_op.create_foreign_key(
            "fk_projects_mcp_id_mcp", "mcp", ["mcp_id"], ["id"], ondelete="SET NULL"
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("projects", schema=None) as batch_op:
        batch_op.drop_constraint("fk_projects_mcp_id_mcp", type_="foreignkey")
        batch_op.drop_index(batch_op.f("ix_projects_mcp_id"))
        batch_op.drop_column("mcp_id")
