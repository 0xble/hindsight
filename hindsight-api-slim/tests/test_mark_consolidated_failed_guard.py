"""A failed stamp must never land on a fact that is already consolidated.

The consolidator stamps ``consolidation_failed_at`` for a job's failed ids after its sub-batch
loop. Another job can consolidate the same fact in the meantime, and the code's invariant is that
a failed fact never also carries ``consolidated_at``. Without the guard the fact is healthy yet
counted as failed.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from hindsight_api import RequestContext
from hindsight_api.engine.memories import get_memories
from hindsight_api.engine.memory_engine import MemoryEngine
from hindsight_api.engine.schema import fq_table

from .test_memory_units_updated_at import _bank, _seed_memory

# Asserts the `memory_units` columns directly, so it only applies to the Postgres store.
pytestmark = pytest.mark.memory_backend_incompatible


async def _stamps(conn, memory_id: uuid.UUID):
    row = await conn.fetchrow(
        "SELECT consolidated_at, consolidation_failed_at FROM memory_units WHERE id = $1", memory_id
    )
    return row["consolidated_at"], row["consolidation_failed_at"]


@pytest.mark.asyncio
async def test_failed_stamp_is_a_noop_on_a_consolidated_fact(memory: MemoryEngine, request_context: RequestContext):
    async with _bank(memory, "failed-guard", request_context) as bank_id:
        pool = await memory._get_pool()
        async with pool.acquire() as conn:
            store = get_memories()
            consolidated = await _seed_memory(memory, conn, bank_id, "Alice loves hiking.")
            pending = await _seed_memory(memory, conn, bank_id, "Bob loves climbing.")
            done_at = datetime.now(timezone.utc) - timedelta(minutes=5)
            await store.mark_consolidated(
                conn=conn, fq_table=fq_table, bank_id=bank_id, unit_ids=[str(consolidated)], when=done_at
            )

            await store.mark_consolidated(
                conn=conn,
                fq_table=fq_table,
                bank_id=bank_id,
                unit_ids=[str(consolidated), str(pending)],
                when=datetime.now(timezone.utc),
                failed=True,
            )

            assert await _stamps(conn, consolidated) == (done_at, None)
            pending_consolidated_at, pending_failed_at = await _stamps(conn, pending)
            assert pending_consolidated_at is None
            assert pending_failed_at is not None


@pytest.mark.asyncio
async def test_consolidated_stamp_still_lands_on_a_failed_fact(memory: MemoryEngine, request_context: RequestContext):
    """The reverse order is a legitimate retry success, so it must not be blocked."""
    async with _bank(memory, "failed-then-ok", request_context) as bank_id:
        pool = await memory._get_pool()
        async with pool.acquire() as conn:
            store = get_memories()
            fact = await _seed_memory(memory, conn, bank_id, "Alice loves hiking.")
            now = datetime.now(timezone.utc)
            await store.mark_consolidated(
                conn=conn, fq_table=fq_table, bank_id=bank_id, unit_ids=[str(fact)], when=now, failed=True
            )
            await store.mark_consolidated(conn=conn, fq_table=fq_table, bank_id=bank_id, unit_ids=[str(fact)], when=now)

            consolidated_at, _ = await _stamps(conn, fact)
            assert consolidated_at == now
