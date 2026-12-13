"""Releasing a memory's entity postings must not deadlock a concurrent co-occurrence flush (#6656).

Retain's post-commit flush upserts ``entity_cooccurrences`` rows. Each row's foreign keys
key-share lock both of its entities, and the rows go in pair order, so the flush takes entity
locks in an order that is not ascending overall. A delete or a delta retain releasing the
postings of the memories it retires debits ``mention_count`` on the same entities. It used to
lock them FOR UPDATE, which waits on a key-share lock: with the flush holding one entity and the
release holding another, Postgres logged the co-occurrence upsert deadlocking against the
release. The release only changes ``mention_count``, so it now takes FOR NO KEY UPDATE, which a
key-share lock does not wait on.

Real SQL on two connections through the real release.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import asyncpg
import pytest

from hindsight_api.engine.db.postgresql import PostgreSQLBackend

pytestmark = [pytest.mark.asyncio, pytest.mark.memory_backend_incompatible]

# Ascending, so the release locks LOW before HIGH. Each test run makes its own bank, and the
# ids are only unique within one run's rows.
_PREFIX = uuid.uuid4().hex[:8]
LOW = uuid.UUID(f"{_PREFIX}-0000-4000-8000-000000000001")
HIGH = uuid.UUID(f"{_PREFIX}-0000-4000-8000-000000000002")
OTHER = uuid.UUID(f"{_PREFIX}-ffff-4fff-8fff-ffffffffffff")

_WAITING = "SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid=$1"


async def _cooccur(conn: asyncpg.Connection, a: uuid.UUID, b: uuid.UUID) -> None:
    """One row of the flush's co-occurrence upsert."""
    await conn.execute(
        """
        INSERT INTO entity_cooccurrences (entity_id_1, entity_id_2, cooccurrence_count, last_cooccurred)
        VALUES ($1, $2, 1, $3)
        ON CONFLICT (entity_id_1, entity_id_2)
        DO UPDATE SET cooccurrence_count = entity_cooccurrences.cooccurrence_count + 1
        """,
        min(a, b),
        max(a, b),
        datetime.now(UTC),
    )


@asynccontextmanager
async def _memory_naming_two_entities(db_url: str) -> AsyncIterator[tuple[str, uuid.UUID, asyncpg.Connection]]:
    setup = await asyncpg.connect(db_url)
    bank = f"deadlock-6656-release-{uuid.uuid4().hex}"
    unit = uuid.uuid4()
    await setup.execute("INSERT INTO banks(bank_id) VALUES($1)", bank)
    try:
        for entity_id, name in ((LOW, "low"), (HIGH, "high"), (OTHER, "other")):
            await setup.execute(
                "INSERT INTO entities (id, bank_id, canonical_name, first_seen, last_seen, mention_count) "
                "VALUES ($1, $2, $3, NOW(), NOW(), 1)",
                entity_id,
                bank,
                name,
            )
        await setup.execute(
            "INSERT INTO memory_units (id, bank_id, text, fact_type) VALUES ($1, $2, 'fact', 'world')", unit, bank
        )
        for entity_id in (LOW, HIGH):
            await setup.execute("INSERT INTO unit_entities (unit_id, entity_id) VALUES ($1, $2)", unit, entity_id)
        yield bank, unit, setup
    finally:
        ids = [LOW, HIGH, OTHER]
        await setup.execute(
            "DELETE FROM entity_cooccurrences WHERE entity_id_1 = ANY($1::uuid[]) OR entity_id_2 = ANY($1::uuid[])",
            ids,
        )
        await setup.execute("DELETE FROM unit_entities WHERE unit_id = $1", unit)
        await setup.execute("DELETE FROM entity_maintenance_queue WHERE bank_id = $1", bank)
        await setup.execute("DELETE FROM memory_units WHERE bank_id = $1", bank)
        await setup.execute("DELETE FROM entities WHERE bank_id = $1", bank)
        await setup.execute("DELETE FROM banks WHERE bank_id = $1", bank)
        await setup.close()


async def test_release_does_not_wait_on_cooccurrence_key_share(pg0_db_url):
    async with _memory_naming_two_entities(pg0_db_url) as (bank, unit, setup):
        backend = PostgreSQLBackend()
        await backend.initialize(pg0_db_url, min_size=1, max_size=1, command_timeout=15)
        flush = await asyncpg.connect(pg0_db_url)
        try:
            release_pid: list[int] = []

            async def release() -> int:
                async with backend.acquire() as conn, conn.transaction():
                    release_pid.append(await conn.fetchval("SELECT pg_backend_pid()"))
                    return await backend.ops.release_entity_postings(
                        conn,
                        "entity_maintenance_queue",
                        "entities",
                        "unit_entities",
                        "memory_units",
                        bank,
                        [unit],
                    )

            async with flush.transaction():
                # The flush's first pair key-shares HIGH.
                await _cooccur(flush, HIGH, OTHER)
                released = asyncio.create_task(release())
                # The release locks LOW, then reaches HIGH: it either finishes or waits on the flush.
                for _ in range(300):
                    if released.done() or (release_pid and await setup.fetchval(_WAITING, release_pid[0])):
                        break
                    await asyncio.sleep(0.01)
                # The flush's next pair key-shares LOW. Under FOR UPDATE this closed the cycle.
                await _cooccur(flush, LOW, OTHER)
            assert await asyncio.wait_for(released, 10) == 2
        finally:
            await flush.close()
            await backend.shutdown()

        counts = await setup.fetch("SELECT id, mention_count FROM entities WHERE bank_id = $1 ORDER BY id", bank)
        assert {r["id"]: r["mention_count"] for r in counts} == {LOW: 0, HIGH: 0, OTHER: 1}
        assert await setup.fetchval("SELECT COUNT(*) FROM entity_cooccurrences WHERE entity_id_2 = $1", OTHER) == 2


async def test_release_still_excludes_an_entity_prune(pg0_db_url):
    """The weaker lock must still fence the orphan prune's FOR UPDATE on the same entity."""
    async with _memory_naming_two_entities(pg0_db_url) as (bank, unit, setup):
        backend = PostgreSQLBackend()
        await backend.initialize(pg0_db_url, min_size=1, max_size=1, command_timeout=15)
        other = await asyncpg.connect(pg0_db_url)
        try:
            other_pid = await other.fetchval("SELECT pg_backend_pid()")
            async with backend.acquire() as conn, conn.transaction():
                await backend.ops.release_entity_postings(
                    conn,
                    "entity_maintenance_queue",
                    "entities",
                    "unit_entities",
                    "memory_units",
                    bank,
                    [unit],
                )
                # Observe the lock between the deferred write and COMMIT.
                await conn._run_before_commit()
                prune = asyncio.create_task(other.fetch("SELECT id FROM entities WHERE id = $1 FOR UPDATE", LOW))
                for _ in range(200):
                    if await setup.fetchval(_WAITING, other_pid):
                        break
                    await asyncio.sleep(0.01)
                assert await setup.fetchval(_WAITING, other_pid)
                assert not prune.done()
            await asyncio.wait_for(prune, 5)
        finally:
            await other.close()
            await backend.shutdown()


async def test_prune_committing_before_the_release_flush_does_not_break_it(pg0_db_url):
    """An orphan prune may now win the race the entity lock used to fence (#6656).

    The release's queue upsert and mention_count debit run at commit, so they no
    longer hold the entity row for the whole transaction. A prune that deletes
    the entity before that commit must leave the flush harmless: no error, no
    resurrected entity, and at most a queue row the drain re-checks and drops.
    """
    async with _memory_naming_two_entities(pg0_db_url) as (bank, unit, setup):
        backend = PostgreSQLBackend()
        await backend.initialize(pg0_db_url, min_size=1, max_size=1, command_timeout=15)
        other = await asyncpg.connect(pg0_db_url)
        try:
            async with backend.acquire() as conn, conn.transaction():
                await backend.ops.release_entity_postings(
                    conn,
                    "entity_maintenance_queue",
                    "entities",
                    "unit_entities",
                    "memory_units",
                    bank,
                    [unit],
                )
                # The prune no longer waits on the release's entity row.
                await other.fetch("SELECT id FROM entities WHERE id = $1 FOR UPDATE", LOW)
                await other.execute("DELETE FROM unit_entities WHERE entity_id = $1", LOW)
                await other.execute("DELETE FROM entities WHERE id = $1", LOW)
            # Committing the release after the prune must not raise or recreate LOW.
            assert await setup.fetchval("SELECT COUNT(*) FROM entities WHERE id = $1", LOW) == 0
            assert await setup.fetchval("SELECT mention_count FROM entities WHERE id = $1", HIGH) == 0
        finally:
            await other.close()
            await backend.shutdown()
