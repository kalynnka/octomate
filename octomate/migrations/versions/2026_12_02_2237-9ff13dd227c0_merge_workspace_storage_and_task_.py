"""Join independently applied workspace storage and task ownership revisions.

Keep both histories intact so deployments already at either branch receive the
other branch's changes before reaching the common head.

Revision ID: 9ff13dd227c0
Revises: b3cf9e3be222, fbe6670fd7ad
Create Date: 2026-12-02 22:37:07.312620

"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "9ff13dd227c0"
down_revision: str | Sequence[str] | None = ("b3cf9e3be222", "fbe6670fd7ad")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Both parents already supply the complete schema."""


def downgrade() -> None:
    """Leave schema changes to each parent revision."""
