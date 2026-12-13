"""Retain published pack descriptions and qualify existing repository pack names.

Revision ID: a5eead0374db
Revises: 913c9a6f0c8f
Create Date: 2026-12-10 22:19:06.974167

"""

from collections.abc import Sequence
from pathlib import PurePosixPath
from urllib.parse import unquote

import sqlalchemy as sa
from alembic import op
from pydantic import TypeAdapter

from octomate.schemas.skills import GitHubSkillSource, SkillSource, VercelSkillSource

# revision identifiers, used by Alembic.
revision: str = "a5eead0374db"
down_revision: str | Sequence[str] | None = "913c9a6f0c8f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

source_adapter = TypeAdapter(SkillSource)


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("skill_packs", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "description",
                sa.String(),
                nullable=True,
                comment="Published description captured when this skill pack was installed.",
            )
        )

    connection = op.get_bind()
    metadata = sa.MetaData()
    packs = sa.Table("skill_packs", metadata, autoload_with=connection)
    skills = sa.Table("skills", metadata, autoload_with=connection)
    multiple = (
        sa.select(skills.c.pack_id)
        .group_by(skills.c.pack_id)
        .having(sa.func.count() > 1)
    )
    for pack in connection.execute(sa.select(packs).where(packs.c.id.in_(multiple))):
        if pack.source is None:
            continue
        source = source_adapter.validate_python(pack.source)
        if isinstance(source, VercelSkillSource):
            source, _ = source.resolve()
        if not isinstance(source, GitHubSkillSource):
            continue
        parts = (source.url.path or "").strip("/").split("/")
        repository = "/".join(parts[:2]).removesuffix(".git")
        directory = unquote("/".join(parts[4:]))
        if len(parts) >= 4 and parts[2] == "blob":
            directory = directory.removesuffix("SKILL.md").rstrip("/")
        if pack.name == PurePosixPath(directory or repository).name:
            connection.execute(
                packs.update()
                .where(packs.c.id == pack.id)
                .values(name=f"{repository}/{directory}".rstrip("/"))
            )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("skill_packs", schema=None) as batch_op:
        batch_op.drop_column("description")
