"""Retain installation catalogs across processes without upstream discovery.

Revision ID: cab6a4840057
Revises: f4f214b262bb
Create Date: 2026-12-09 17:21:51.267542

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "cab6a4840057"
down_revision: str | Sequence[str] | None = "f4f214b262bb"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "mcp_catalogs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "mcp_id",
            sa.Uuid(),
            nullable=False,
            comment="Installation owning this catalog; credentials are never shared by URL.",
        ),
        sa.Column(
            "mode",
            sa.String(),
            nullable=False,
            comment="Protocol mode used to discover this catalog.",
        ),
        sa.Column(
            "supports_mcp_apps",
            sa.Boolean(),
            nullable=False,
            comment="Whether discovery advertised MCP Apps support to the upstream.",
        ),
        sa.Column(
            "context_key",
            sa.String(),
            nullable=False,
            comment="Secret-free fingerprint of the installation and authorization context.",
        ),
        sa.Column(
            "snapshot",
            sa.JSON(none_as_null=True),
            nullable=True,
            comment="Complete published catalog with revision and refresh time; NULL means never prepared.",
        ),
        sa.Column(
            "last_refresh",
            sa.JSON(none_as_null=True),
            nullable=True,
            comment="Latest completed refresh attempt and outcome, independent of the last good snapshot.",
        ),
        sa.Column(
            "version",
            sa.Integer(),
            nullable=False,
            comment="Optimistic concurrency version preventing stale catalog state writes.",
        ),
        sa.ForeignKeyConstraint(["mcp_id"], ["mcp.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "mcp_id", "mode", "supports_mcp_apps", name="uq_mcp_catalog_profile"
        ),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("mcp_catalogs")
