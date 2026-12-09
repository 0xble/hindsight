"""Record deterministic image conversions with no readable text as skipped.

Revision ID: zz7y8x9w0v1u
Revises: c7e2f9a4d1b8
Create Date: 2026-12-04

Backport onto the 24d53a24 fork line: upstream #135 chains from kbtok1a2b3c4,
which this line does not carry, so it chains from c7e2f9a4d1b8. The designated
fork head f8e6c4b2a091 must stay a head (tests/test_alembic_dag.py).
"""

from collections.abc import Sequence

from alembic import context, op

from hindsight_api.alembic._dialect import run_for_dialect
from hindsight_api.alembic._owned import execute_unless_owned
from hindsight_api.config import get_config

revision: str = "zz7y8x9w0v1u"
down_revision: str | Sequence[str] | None = "c7e2f9a4d1b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _pg_schema_prefix() -> str:
    schema = context.config.get_main_option("target_schema")
    return f'"{schema}".' if schema else ""


def _is_install_run() -> bool:
    target = context.config.get_main_option("target_schema")
    configured = get_config().database_schema or "public"
    return not target or target == configured


def _refresh_operation_cleanup_routine(*, skipped: bool) -> None:
    """Keep cross-schema operation discovery aligned with terminal statuses."""
    if not _is_install_run():
        return
    schema = _pg_schema_prefix()
    skipped_sql = ", ''skipped''" if skipped else ""
    execute_unless_owned(
        "schemas_with_expired_operations",
        f"""
        CREATE OR REPLACE FUNCTION {schema}schemas_with_expired_operations(p_days int)
        RETURNS SETOF text
        LANGUAGE plpgsql STABLE
        AS $fn$
        DECLARE
            sch text;
            has_expired boolean;
            previous_lock_timeout text;
        BEGIN
            IF p_days IS NULL OR p_days <= 0 THEN
                RETURN;
            END IF;
            previous_lock_timeout := current_setting('lock_timeout');
            PERFORM set_config('lock_timeout', '250ms', true);
            FOR sch IN
                SELECT n.nspname
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relname = 'async_operations' AND c.relkind = 'r'
            LOOP
                BEGIN
                    EXECUTE format(
                        'SELECT EXISTS ('
                        '  SELECT 1 FROM %I.async_operations'
                        '  WHERE status IN (''completed'', ''failed'', ''cancelled''{skipped_sql})'
                        '    AND updated_at < NOW() - make_interval(days => $1)'
                        ')',
                        sch
                    ) INTO has_expired USING p_days;
                EXCEPTION
                    WHEN undefined_table OR invalid_schema_name OR undefined_column THEN
                        CONTINUE;
                    WHEN lock_not_available OR deadlock_detected THEN
                        CONTINUE;
                END;
                IF has_expired THEN
                    RETURN NEXT sch;
                END IF;
            END LOOP;
            PERFORM set_config('lock_timeout', previous_lock_timeout, true);
        END;
        $fn$;
        """,
    )


def _pg_set_status_constraint_and_cleanup(*, skipped: bool) -> None:
    schema = _pg_schema_prefix()
    extra = ", 'skipped'" if skipped else ""
    index = "idx_async_operations_terminal_cleanup"
    new_index = index + ("_v2" if skipped else "")
    old_index = index + ("" if skipped else "_v2")
    # Concurrent index work needs autocommit, which commits the surrounding
    # migration transaction. Do it first so the status check, the cleanup
    # routine and the alembic_version row still commit together afterwards:
    # an interrupted index build leaves this revision unapplied and every step
    # here is safe to rerun. Build the replacement before dropping the old one
    # so cleanup stays indexed throughout.
    with op.get_context().autocommit_block():
        # CONCURRENTLY can leave an invalid index after an interrupted build.
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {schema}{new_index}")
        op.execute(
            f"CREATE INDEX CONCURRENTLY {new_index} ON {schema}async_operations (updated_at, operation_id) "
            f"WHERE status IN ('completed', 'failed', 'cancelled'{extra})"
        )
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {schema}{old_index}")
    # Replace the check in one statement. A downgrade with skipped rows fails
    # rather than changing history.
    op.execute(
        f"ALTER TABLE {schema}async_operations DROP CONSTRAINT async_operations_status_check, "
        f"ADD CONSTRAINT async_operations_status_check "
        f"CHECK (status IN ('pending', 'processing', 'completed', 'failed', 'cancelled'{extra}))"
    )
    _refresh_operation_cleanup_routine(skipped=skipped)


def _pg_upgrade() -> None:
    _pg_set_status_constraint_and_cleanup(skipped=True)


def _pg_downgrade() -> None:
    _pg_set_status_constraint_and_cleanup(skipped=False)


# Oracle DDL commits implicitly, so a failure between two statements leaves the
# first applied while the revision stays unapplied. Each step therefore
# tolerates the state its own earlier run left behind, and a rerun finishes.
_ORA_NAME_IN_USE = -2264
_ORA_NO_SUCH_CONSTRAINT = -2443


def _oracle_ddl(sql: str, *, tolerate: int) -> None:
    block = (
        "BEGIN "
        "EXECUTE IMMEDIATE :stmt; "
        "EXCEPTION WHEN OTHERS THEN "
        f"IF SQLCODE = {tolerate} THEN NULL; ELSE RAISE; END IF; "
        "END;"
    )
    op.get_bind().exec_driver_sql(block, {"stmt": sql})


def _oracle_upgrade() -> None:
    _oracle_ddl(
        "ALTER TABLE async_operations ADD CONSTRAINT chk_ao_status_v2 "
        "CHECK (status IN ('pending', 'processing', 'completed', 'failed', 'cancelled', 'skipped'))",
        tolerate=_ORA_NAME_IN_USE,
    )
    _oracle_ddl("ALTER TABLE async_operations DROP CONSTRAINT chk_ao_status", tolerate=_ORA_NO_SUCH_CONSTRAINT)


def _oracle_downgrade() -> None:
    # Validate the narrower constraint before dropping the wider one so skipped
    # rows reject the downgrade without changing anything.
    _oracle_ddl(
        "ALTER TABLE async_operations ADD CONSTRAINT chk_ao_status "
        "CHECK (status IN ('pending', 'processing', 'completed', 'failed', 'cancelled'))",
        tolerate=_ORA_NAME_IN_USE,
    )
    _oracle_ddl("ALTER TABLE async_operations DROP CONSTRAINT chk_ao_status_v2", tolerate=_ORA_NO_SUCH_CONSTRAINT)


def upgrade() -> None:
    run_for_dialect(pg=_pg_upgrade, oracle=_oracle_upgrade)


def downgrade() -> None:
    run_for_dialect(pg=_pg_downgrade, oracle=_oracle_downgrade)
