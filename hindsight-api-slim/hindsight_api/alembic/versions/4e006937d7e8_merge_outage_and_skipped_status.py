"""Join the released consolidation outage and fork skipped-status revisions.

Revision ID: 4e006937d7e8
Revises: d4f8b2e6a1c9, zz7y8x9w0v1u
"""

from collections.abc import Sequence

revision: str = "4e006937d7e8"
down_revision: str | Sequence[str] | None = ("d4f8b2e6a1c9", "zz7y8x9w0v1u")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
