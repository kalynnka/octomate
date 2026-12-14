"""Assign project ownership and replace nested sources with local/GitHub variants.

Legacy projects require an existing owner selected with Alembic's
``-x legacy_project_owner=<username>`` option. Compatible GitHub URLs move into
remote_url. Incompatible sources are ignored with a warning; their project rows
remain as disabled local projects. Identities, roots and bindings survive. All
backfills use stored database records only.

Revision ID: 3b056ca1c824
Revises: 14cf9e689624
Create Date: 2026-11-30 13:30:17.223172

"""

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import sqlite

revision: str = "3b056ca1c824"
down_revision: str | Sequence[str] | None = "14cf9e689624"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger(__name__)


def upgrade() -> None:
    """Map stored owners and sources before enforcing the new project shape."""
    connection = op.get_bind()
    owner_id = None
    if connection.execute(sa.text("SELECT 1 FROM projects LIMIT 1")).scalar():
        username = context.get_x_argument(as_dictionary=True).get(
            "legacy_project_owner"
        )
        if not username:
            raise RuntimeError(
                "Legacy projects require an owner. Pass "
                "-x legacy_project_owner=<username> to Alembic."
            )
        owner_id = connection.execute(
            sa.text("SELECT id FROM users WHERE username = :username"),
            {"username": username},
        ).scalar_one_or_none()
        if owner_id is None:
            raise RuntimeError(f"Legacy project owner {username!r} does not exist")
    incompatible = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT name FROM projects WHERE "
                "json_extract(upstream, '$.kind') IS NULL OR "
                "json_extract(upstream, '$.kind') NOT IN ('directory', 'remote') OR "
                "(json_extract(upstream, '$.kind') = 'directory' AND "
                "json_extract(upstream, '$.path') IS NOT root) OR "
                "(json_extract(upstream, '$.kind') = 'remote' AND "
                "(json_extract(upstream, '$.url') IS NULL OR NOT ("
                "json_extract(upstream, '$.url') LIKE 'https://github.com/%/%' OR "
                "json_extract(upstream, '$.url') LIKE 'git@github.com:%/%' OR "
                "json_extract(upstream, '$.url') LIKE 'ssh://git@github.com/%/%')))"
            )
        )
        .scalars()
        .all()
    )
    with op.batch_alter_table("projects", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "owner_id",
                sa.Uuid(),
                nullable=True,
                comment="The registered user who owns this project.",
            )
        )
        batch_op.add_column(
            sa.Column(
                "kind",
                sa.String(),
                nullable=True,
                comment="Project source: a local directory or a GitHub repository. Both use local Git volumes.",
            )
        )
        batch_op.add_column(
            sa.Column(
                "remote_url",
                sa.String(),
                nullable=True,
                comment="The GitHub repository URL; present only for GitHub projects.",
            )
        )

    op.execute(
        sa.text(
            "UPDATE projects SET owner_id = :owner_id, "
            "kind = CASE json_extract(upstream, '$.kind') "
            "WHEN 'directory' THEN 'project' WHEN 'remote' THEN 'github' END, "
            "remote_url = CASE WHEN json_extract(upstream, '$.kind') = 'remote' "
            "THEN json_extract(upstream, '$.url') END"
        ).bindparams(owner_id=owner_id)
    )
    if incompatible:
        op.execute(
            sa.text(
                "UPDATE projects SET kind = 'project', remote_url = NULL, enabled = 0 "
                "WHERE name IN :names"
            ).bindparams(sa.bindparam("names", value=incompatible, expanding=True))
        )
        logger.warning(
            "Ignoring incompatible legacy sources for projects %s; "
            "keeping their rows as disabled local projects",
            incompatible,
        )
    with op.batch_alter_table(
        "projects",
        schema=None,
        naming_convention={"uq": "uq_%(table_name)s_%(column_0_name)s"},
    ) as batch_op:
        batch_op.alter_column("kind", existing_type=sa.VARCHAR(), nullable=False)
        batch_op.alter_column(
            "owner_id", existing_type=sa.CHAR(length=32), nullable=False
        )
        batch_op.drop_constraint(batch_op.f("uq_projects_name"), type_="unique")
        batch_op.create_index(
            batch_op.f("ix_projects_owner_id"), ["owner_id"], unique=False
        )
        batch_op.create_unique_constraint(
            "uq_projects_owner_name", ["owner_id", "name"]
        )
        batch_op.create_foreign_key(
            "fk_projects_owner_id_users",
            "users",
            ["owner_id"],
            ["id"],
            ondelete="RESTRICT",
        )
        batch_op.drop_column("upstream")


def downgrade() -> None:
    """Restore the prior source shape after checking global name uniqueness."""
    duplicates = (
        op.get_bind()
        .execute(sa.text("SELECT name FROM projects GROUP BY name HAVING count(*) > 1"))
        .scalars()
        .all()
    )
    if duplicates:
        raise RuntimeError(
            "Project names must be globally unique before downgrade. "
            f"Rename these projects with SQL first: {duplicates}"
        )
    with op.batch_alter_table("projects", schema=None) as batch_op:
        batch_op.add_column(sa.Column("upstream", sqlite.JSON(), nullable=True))

    op.execute(
        sa.text(
            "UPDATE projects SET upstream = CASE kind "
            "WHEN 'project' THEN json_object('kind', 'directory', 'path', root) "
            "WHEN 'github' THEN json_object('kind', 'remote', 'url', remote_url) END"
        )
    )
    with op.batch_alter_table(
        "projects",
        schema=None,
        naming_convention={"uq": "uq_%(table_name)s_%(column_0_name)s"},
    ) as batch_op:
        batch_op.alter_column("upstream", existing_type=sa.JSON(), nullable=False)
        batch_op.drop_constraint("fk_projects_owner_id_users", type_="foreignkey")
        batch_op.drop_constraint("uq_projects_owner_name", type_="unique")
        batch_op.drop_index(batch_op.f("ix_projects_owner_id"))
        batch_op.create_unique_constraint(batch_op.f("uq_projects_name"), ["name"])
        batch_op.drop_column("remote_url")
        batch_op.drop_column("kind")
        batch_op.drop_column("owner_id")
