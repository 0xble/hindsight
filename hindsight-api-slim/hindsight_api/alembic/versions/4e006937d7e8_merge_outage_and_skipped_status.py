"""Join the released consolidation outage and fork skipped-status revisions.

Revision ID: 4e006937d7e8
Revises: d4f8b2e6a1c9, zz7y8x9w0v1u
"""

from collections.abc import Sequence

from hindsight_api.alembic._dialect import run_for_dialect

revision: str = "4e006937d7e8"
down_revision: str | Sequence[str] | None = ("d4f8b2e6a1c9", "zz7y8x9w0v1u")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _pg_upgrade() -> None:
    pass


def _pg_downgrade() -> None:
    pass


def upgrade() -> None:
    run_for_dialect(pg=_pg_upgrade)


def downgrade() -> None:
    run_for_dialect(pg=_pg_downgrade)
