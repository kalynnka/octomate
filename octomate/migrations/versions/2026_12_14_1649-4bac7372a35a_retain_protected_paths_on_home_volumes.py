"""Retain home protections when agents are removed from configuration.

Existing homes may contain credentials from any built-in harness. Previous
custom declarations cannot be recovered from the volume record.
Each owner's former home becomes their native profile.
Move existing home directories to profiles/native separately during deployment.

Revision ID: 4bac7372a35a
Revises: 2b016d08cc59
Create Date: 2026-12-14 16:49:31.255053

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "4bac7372a35a"
down_revision: str | Sequence[str] | None = "2b016d08cc59"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("volumes", schema=None) as batch_op:
        batch_op.drop_index(
            batch_op.f("uq_volumes_owner_environment_usage"),
            sqlite_where=sa.text(
                "usage IN ('memory', 'environments', 'attachments', 'home')"
            ),
        )
        batch_op.create_index(
            "uq_volumes_owner_usage",
            ["owner_id", "usage"],
            unique=True,
            sqlite_where=sa.text(
                "usage IN ('memory', 'environments', 'attachments', 'native', 'srt', 'sbx')"
            ),
        )
        batch_op.add_column(
            sa.Column(
                "protected_paths",
                sa.JSON(),
                server_default="[]",
                nullable=False,
                comment="Home-relative paths retained for sandbox protection after the declaring agent is removed.",
            )
        )

    op.execute(
        sa.text(
            "UPDATE volumes SET storage = json_set(storage, '$.path', "
            "substr(json_extract(storage, '$.path'), 1, "
            "length(json_extract(storage, '$.path')) - length('home')) || 'profiles/native') "
            "WHERE usage = 'home' AND json_extract(storage, '$.kind') = 'host-directory' "
            "AND (json_extract(storage, '$.path') = 'home' "
            "OR json_extract(storage, '$.path') GLOB '*/home')"
        )
    )
    volumes = sa.table(
        "volumes", sa.column("usage", sa.String), sa.column("protected_paths", sa.JSON)
    )
    op.execute(
        volumes.update()
        .where(volumes.c.usage == "home")
        .values(
            usage="native",
            protected_paths=[
                ".claude/.credentials.json",
                ".codex/auth.json",
                ".codex/auth.lock",
                ".dsh/.credentials.yaml",
            ],
        )
    )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("volumes", schema=None) as batch_op:
        batch_op.drop_index(
            "uq_volumes_owner_usage",
            sqlite_where=sa.text(
                "usage IN ('memory', 'environments', 'attachments', 'native', 'srt', 'sbx')"
            ),
        )
        batch_op.create_index(
            batch_op.f("uq_volumes_owner_environment_usage"),
            ["owner_id", "usage"],
            unique=1,
            sqlite_where=sa.text(
                "usage IN ('memory', 'environments', 'attachments', 'home')"
            ),
        )
        batch_op.drop_column("protected_paths")
    op.execute(
        sa.text(
            "UPDATE volumes SET storage = json_set(storage, '$.path', "
            "substr(json_extract(storage, '$.path'), 1, "
            "length(json_extract(storage, '$.path')) - length('profiles/native')) || 'home') "
            "WHERE usage = 'native' AND json_extract(storage, '$.kind') = 'host-directory' "
            "AND (json_extract(storage, '$.path') = 'profiles/native' "
            "OR json_extract(storage, '$.path') GLOB '*/profiles/native')"
        )
    )
    op.execute(sa.text("UPDATE volumes SET usage = 'home' WHERE usage = 'native'"))
