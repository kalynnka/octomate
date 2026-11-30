"""Assign legacy projects to the selected test account and scope names by owner.

The existing user named test owns every legacy project. An empty project registry
needs no legacy owner. Project identities, roots, upstream payloads and referencing
rows stay intact. The owner assignment uses only stored database records.

Revision ID: 3b056ca1c824
Revises: 14cf9e689624
Create Date: 2026-11-30 13:30:17.223172

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3b056ca1c824"
down_revision: str | Sequence[str] | None = "14cf9e689624"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Assign the selected legacy owner before enforcing ownership constraints."""
    missing_owner = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT 1 FROM projects WHERE NOT EXISTS "
                "(SELECT 1 FROM users WHERE username = 'test') LIMIT 1"
            )
        )
        .scalar()
    )
    if missing_owner is not None:
        raise RuntimeError("Legacy projects require an existing user named 'test'")
    with op.batch_alter_table("projects", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "owner_id",
                sa.Uuid(),
                nullable=True,
                comment="The registered user who owns this project.",
            )
        )

    op.execute(
        sa.text(
            "UPDATE projects SET owner_id = "
            "(SELECT id FROM users WHERE username = 'test')"
        )
    )
    with op.batch_alter_table(
        "projects",
        schema=None,
        naming_convention={"uq": "uq_%(table_name)s_%(column_0_name)s"},
    ) as batch_op:
        batch_op.alter_column(
            "owner_id", existing_type=sa.CHAR(length=32), nullable=False
        )
        batch_op.drop_constraint("uq_projects_name", type_="unique")
        batch_op.create_unique_constraint(
            "uq_projects_owner_name", ["owner_id", "name"]
        )
        batch_op.create_index(
            batch_op.f("ix_projects_owner_id"), ["owner_id"], unique=False
        )
        batch_op.create_foreign_key(
            "fk_projects_owner_id_users",
            "users",
            ["owner_id"],
            ["id"],
            ondelete="RESTRICT",
        )


def downgrade() -> None:
    """Refuse to discard owner scoping while names collide across owners."""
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
    with op.batch_alter_table(
        "projects",
        schema=None,
        naming_convention={"uq": "uq_%(table_name)s_%(column_0_name)s"},
    ) as batch_op:
        batch_op.drop_constraint("uq_projects_owner_name", type_="unique")
        batch_op.create_unique_constraint("uq_projects_name", ["name"])
        batch_op.drop_constraint("fk_projects_owner_id_users", type_="foreignkey")
        batch_op.drop_index(batch_op.f("ix_projects_owner_id"))
        batch_op.drop_column("owner_id")
