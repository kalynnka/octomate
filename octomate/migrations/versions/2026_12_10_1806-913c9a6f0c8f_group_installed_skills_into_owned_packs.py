"""Group installed snapshots without changing existing skill or file identities.

Revision ID: 913c9a6f0c8f
Revises: cab6a4840057
Create Date: 2026-12-10 18:06:07.784360

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from octomate.models.base import UTCDateTime

# revision identifiers, used by Alembic.
revision: str = "913c9a6f0c8f"
down_revision: str | Sequence[str] | None = "cab6a4840057"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "skill_packs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "owner_id",
            sa.Uuid(),
            nullable=False,
            comment="Registered user who installed and may manage this pack.",
        ),
        sa.Column(
            "name",
            sa.String(),
            nullable=False,
            comment="Display name of this installed skill pack.",
        ),
        sa.Column(
            "source",
            sa.JSON(),
            nullable=True,
            comment="Typed installation source; unknown for installations predating packs.",
        ),
        sa.Column(
            "created_at",
            UTCDateTime(timezone=True),
            nullable=False,
            comment="When this skill pack was installed, in UTC.",
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "owner_id"),
    )
    with op.batch_alter_table("skill_packs", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_skill_packs_owner_id"), ["owner_id"], unique=False
        )

    with op.batch_alter_table("skills", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "pack_id",
                sa.Uuid(),
                nullable=True,
                comment="Installation pack containing this skill, with the same owner.",
            )
        )
        batch_op.create_index(
            batch_op.f("ix_skills_pack_id"), ["pack_id"], unique=False
        )
        batch_op.create_foreign_key(
            "fk_skills_pack_owner",
            "skill_packs",
            ["pack_id", "owner_id"],
            ["id", "owner_id"],
            ondelete="CASCADE",
        )

    connection = op.get_bind()
    metadata = sa.MetaData()
    skills = sa.Table("skills", metadata, autoload_with=connection)
    packs = sa.Table("skill_packs", metadata, autoload_with=connection)
    connection.execute(
        packs.insert().from_select(
            ["id", "owner_id", "name", "source", "created_at"],
            sa.select(
                skills.c.id,
                skills.c.owner_id,
                skills.c.manifest["frontmatter"]["name"].as_string(),
                sa.null(),
                skills.c.created_at,
            ),
        )
    )
    connection.execute(skills.update().values(pack_id=skills.c.id))

    with op.batch_alter_table("skills", schema=None) as batch_op:
        batch_op.alter_column(
            "pack_id", existing_type=sa.CHAR(length=32), nullable=False
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("skills", schema=None) as batch_op:
        batch_op.drop_constraint("fk_skills_pack_owner", type_="foreignkey")
        batch_op.drop_index(batch_op.f("ix_skills_pack_id"))
        batch_op.drop_column("pack_id")

    with op.batch_alter_table("skill_packs", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_skill_packs_owner_id"))

    op.drop_table("skill_packs")
