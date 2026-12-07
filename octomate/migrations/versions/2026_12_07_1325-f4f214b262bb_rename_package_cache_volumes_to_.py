"""Reuse package-cache volumes for downloaded and installed dependencies.

Only the usage changes: identities, owners, storage paths and contents remain.
Existing directories can retain their cache name without relocating environments.

Revision ID: f4f214b262bb
Revises: aae682b7e818
Create Date: 2026-12-07 13:25:09.776451

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f4f214b262bb"
down_revision: str | Sequence[str] | None = "aae682b7e818"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("volumes", schema=None) as batch_op:
        batch_op.drop_index(
            batch_op.f("uq_volumes_owner_shared_usage"),
            sqlite_where=sa.text("usage IN ('memory', 'cache', 'home')"),
        )
        batch_op.create_index(
            "uq_volumes_owner_environment_usage",
            ["owner_id", "usage"],
            unique=True,
            sqlite_where=sa.text("usage IN ('memory', 'environments', 'home')"),
        )

    op.execute(
        sa.text("UPDATE volumes SET usage = 'environments' WHERE usage = 'cache'")
    )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("volumes", schema=None) as batch_op:
        batch_op.drop_index(
            "uq_volumes_owner_environment_usage",
            sqlite_where=sa.text("usage IN ('memory', 'environments', 'home')"),
        )
        batch_op.create_index(
            batch_op.f("uq_volumes_owner_shared_usage"),
            ["owner_id", "usage"],
            unique=1,
            sqlite_where=sa.text("usage IN ('memory', 'cache', 'home')"),
        )

    op.execute(
        sa.text("UPDATE volumes SET usage = 'cache' WHERE usage = 'environments'")
    )
