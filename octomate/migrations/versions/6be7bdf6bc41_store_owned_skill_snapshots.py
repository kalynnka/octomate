"""Keep skill discovery private to its installer and link snapshots to stored files.

Revision ID: 6be7bdf6bc41
Revises: eef203f241a4
Create Date: 2026-11-29 00:26:53.179517

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from octomate.models.base import UTCDateTime

# revision identifiers, used by Alembic.
revision: str = "6be7bdf6bc41"
down_revision: str | Sequence[str] | None = "eef203f241a4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "skills",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "owner_id",
            sa.Uuid(),
            nullable=False,
            comment="Registered user who installed and may read this skill.",
        ),
        sa.Column(
            "manifest",
            sa.JSON(),
            nullable=False,
            comment="Validated skill frontmatter and file digests and sizes at installation.",
        ),
        sa.Column(
            "created_at",
            UTCDateTime(timezone=True),
            nullable=False,
            comment="When this skill snapshot was installed, in UTC.",
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("skills", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_skills_owner_id"), ["owner_id"], unique=False
        )

    op.create_table(
        "skill_files",
        sa.Column("skill_id", sa.Uuid(), nullable=False),
        sa.Column(
            "path",
            sa.String(),
            nullable=False,
            comment="Validated relative path within the skill, including SKILL.md.",
        ),
        sa.Column(
            "file_id",
            sa.Uuid(),
            nullable=False,
            comment="Stored file created for this skill snapshot and its owner.",
        ),
        sa.ForeignKeyConstraint(["file_id"], ["files.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["skill_id"], ["skills.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("skill_id", "path"),
        sa.UniqueConstraint("file_id"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("skill_files")
    with op.batch_alter_table("skills", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_skills_owner_id"))

    op.drop_table("skills")
