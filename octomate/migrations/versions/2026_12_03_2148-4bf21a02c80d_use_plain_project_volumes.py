"""Use ordinary volumes without automatic Git or checkpoint lifecycles.

Existing volume identities, storage paths, and files are retained. Legacy
project trees and mirrors become retained standalone volumes; sessions now
use the project volume directly. No filesystem operations run in this migration.

Revision ID: 4bf21a02c80d
Revises: 9ff13dd227c0
Create Date: 2026-12-03 21:48:52.199104

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "4bf21a02c80d"
down_revision: str | Sequence[str] | None = "9ff13dd227c0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("volumes", schema=None) as batch_op:
        batch_op.drop_constraint("ck_volumes_mirror_source", type_="check")
        batch_op.drop_constraint("ck_volumes_git_ref", type_="check")
        batch_op.drop_constraint("ck_volumes_usage_scope", type_="check")
        batch_op.drop_constraint("ck_volumes_persisted_owner", type_="check")
        batch_op.drop_index(
            "uq_volumes_chat_tree",
            sqlite_where=sa.text("usage = 'tree' AND project_id IS NULL"),
        )

    op.execute(
        sa.text(
            "UPDATE volumes SET usage = NULL, thread_id = NULL, ephemeral = 0 "
            "WHERE usage = 'mirror' OR project_id IS NOT NULL"
        )
    )
    with op.batch_alter_table("projects", schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f("uq_projects_root"), type_="unique")
        batch_op.drop_column("extra_roots")
        batch_op.drop_column("root")
        batch_op.drop_column("kind")
        batch_op.drop_column("remote_url")

    with op.batch_alter_table("volumes", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_volumes_project_id"))
        batch_op.drop_index(
            batch_op.f("uq_volumes_blank_mirror"),
            sqlite_where=sa.text("usage = 'mirror' AND project_id IS NULL"),
        )
        batch_op.drop_index(
            batch_op.f("uq_volumes_project_mirror"),
            sqlite_where=sa.text("usage = 'mirror' AND project_id IS NOT NULL"),
        )
        batch_op.drop_index(
            batch_op.f("uq_volumes_project_tree"),
            sqlite_where=sa.text("usage = 'tree' AND project_id IS NOT NULL"),
        )
        batch_op.drop_constraint(
            batch_op.f("fk_volumes_project_id_projects"), type_="foreignkey"
        )
        batch_op.drop_constraint(
            batch_op.f("fk_volumes_mirror_id_volumes"), type_="foreignkey"
        )
        batch_op.drop_column("mirror_id")
        batch_op.drop_column("project_id")
        batch_op.drop_column("kind")
        batch_op.drop_column("base_ref")

    with op.batch_alter_table("volumes", schema=None) as batch_op:
        batch_op.create_index(
            "uq_volumes_chat_tree",
            ["owner_id", "thread_id"],
            unique=True,
            sqlite_where=sa.text("usage = 'tree'"),
        )

    with op.batch_alter_table("threads", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "worktree",
                sa.Boolean(),
                server_default=sa.text("0"),
                nullable=False,
                comment="Prepare a persistent Git worktree for each selected project; fixed when the thread is created.",
            )
        )


def downgrade() -> None:
    raise RuntimeError(
        "Restore a database backup to recover the removed Git lifecycle metadata"
    )
