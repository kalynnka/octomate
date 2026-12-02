"""Persist workspace memberships and require canonical project storage.

Stored project roots supply canonical volume locations without reading configuration
or moving files. Thread trees and mirrors retain their existing identities.
Agent config volumes become home volumes with matching storage directory names.
Move existing config directories to home separately before using the new paths.

Revision ID: b3cf9e3be222
Revises: 3b056ca1c824
Create Date: 2026-12-01 00:03:22.420933

"""

import json
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op
from uuid_utils.compat import uuid7

# revision identifiers, used by Alembic.
revision: str = "b3cf9e3be222"
down_revision: str | Sequence[str] | None = "3b056ca1c824"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Register canonical storage and rename the owner's persistent home."""
    with op.batch_alter_table("volumes", schema=None) as batch_op:
        batch_op.drop_index(
            batch_op.f("uq_volumes_owner_slot"),
            sqlite_where=sa.text("usage IN ('memory', 'cache', 'config')"),
        )
        batch_op.create_index(
            "uq_volumes_owner_shared_usage",
            ["owner_id", "usage"],
            unique=True,
            sqlite_where=sa.text("usage IN ('memory', 'cache', 'home')"),
        )
    op.execute(
        sa.text(
            "UPDATE volumes SET storage = json_set(storage, '$.path', "
            "substr(json_extract(storage, '$.path'), 1, "
            "length(json_extract(storage, '$.path')) - 6) || 'home') "
            "WHERE usage = 'config' AND json_extract(storage, '$.kind') = 'host-directory' "
            "AND (json_extract(storage, '$.path') = 'config' "
            "OR substr(json_extract(storage, '$.path'), -7) = '/config')"
        )
    )
    op.execute(sa.text("UPDATE volumes SET usage = 'home' WHERE usage = 'config'"))

    with op.batch_alter_table("projects", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "volume_id",
                sa.Uuid(),
                nullable=True,
                comment="The project's canonical Git storage, independent of thread working volumes.",
            )
        )
        batch_op.create_unique_constraint("uq_projects_volume_id", ["volume_id"])
        batch_op.create_foreign_key(
            "fk_projects_volume_id_volumes",
            "volumes",
            ["volume_id"],
            ["id"],
            ondelete="RESTRICT",
            use_alter=True,
        )

    connection = op.get_bind()
    projects = connection.execute(sa.text("SELECT id, owner_id, root FROM projects"))
    now = datetime.now(UTC).isoformat()
    for project_id, owner_id, root in projects:
        volume_id = uuid7().hex
        connection.execute(
            sa.text(
                "INSERT INTO volumes "
                "(id, owner_id, storage, kind, ephemeral, created_at, last_used_at) "
                "VALUES (:id, :owner_id, :storage, 'git', 0, :now, :now)"
            ),
            {
                "id": volume_id,
                "owner_id": owner_id,
                "storage": json.dumps({"kind": "host-directory", "path": root}),
                "now": now,
            },
        )
        connection.execute(
            sa.text("UPDATE projects SET volume_id = :volume_id WHERE id = :id"),
            {"volume_id": volume_id, "id": project_id},
        )

    with op.batch_alter_table("projects", schema=None) as batch_op:
        batch_op.alter_column(
            "volume_id", existing_type=sa.CHAR(length=32), nullable=False
        )
    op.create_table(
        "thread_additional_projects",
        sa.Column(
            "thread_id",
            sa.Uuid(),
            nullable=False,
            comment="The thread whose workspace includes this additional project.",
        ),
        sa.Column(
            "project_id",
            sa.Uuid(),
            nullable=False,
            comment="An additional workspace project, independent of the thread's primary project.",
        ),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["thread_id"], ["threads.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("thread_id", "project_id"),
    )
    with op.batch_alter_table("thread_additional_projects", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_thread_additional_projects_project_id"),
            ["project_id"],
            unique=False,
        )


def downgrade() -> None:
    """Keep memberships intact when the previous schema cannot represent them."""
    if (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM thread_additional_projects LIMIT 1"))
        .first()
        is not None
    ):
        raise RuntimeError("Cannot downgrade while threads have additional projects")
    with op.batch_alter_table("thread_additional_projects", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_thread_additional_projects_project_id"))

    op.drop_table("thread_additional_projects")

    with op.batch_alter_table("projects", schema=None) as batch_op:
        batch_op.drop_constraint("fk_projects_volume_id_volumes", type_="foreignkey")
        batch_op.drop_constraint("uq_projects_volume_id", type_="unique")
        batch_op.drop_column("volume_id")

    with op.batch_alter_table("volumes", schema=None) as batch_op:
        batch_op.drop_index(
            "uq_volumes_owner_shared_usage",
            sqlite_where=sa.text("usage IN ('memory', 'cache', 'home')"),
        )
        batch_op.create_index(
            batch_op.f("uq_volumes_owner_slot"),
            ["owner_id", "usage"],
            unique=1,
            sqlite_where=sa.text("usage IN ('memory', 'cache', 'config')"),
        )
    op.execute(
        sa.text(
            "UPDATE volumes SET storage = json_set(storage, '$.path', "
            "substr(json_extract(storage, '$.path'), 1, "
            "length(json_extract(storage, '$.path')) - 4) || 'config') "
            "WHERE usage = 'home' AND json_extract(storage, '$.kind') = 'host-directory' "
            "AND (json_extract(storage, '$.path') = 'home' "
            "OR substr(json_extract(storage, '$.path'), -5) = '/home')"
        )
    )
    op.execute(sa.text("UPDATE volumes SET usage = 'config' WHERE usage = 'home'"))
