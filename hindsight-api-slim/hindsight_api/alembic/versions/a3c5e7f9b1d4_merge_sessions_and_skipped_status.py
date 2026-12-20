"""Join the released sessions lineage and the fork skipped-status join.

Revision ID: a3c5e7f9b1d4
Revises: 987888d4c7fa, 4e006937d7e8
"""

from collections.abc import Sequence

from hindsight_api.alembic._dialect import run_for_dialect

revision: str = "a3c5e7f9b1d4"
down_revision: str | Sequence[str] | None = ("987888d4c7fa", "4e006937d7e8")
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
