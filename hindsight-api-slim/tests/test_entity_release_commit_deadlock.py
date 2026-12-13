"""Delta retains of different documents must not deadlock on the prune queue (#6656).

Live evidence, 2026-12-13 (postgresql-2026-12-13.log:760 and :825): two delta
retains of dotfiles-skill documents deadlocked inside
``release_entity_postings``, one against ``relabel_document_memories``' ordered
``FOR NO KEY UPDATE`` and one against the graph-maintenance queue upsert.

The cycle needs no exotic scheduling. Retain A's stale-observation sweep locks
and resets its outgoing facts plus the surviving co-sources of a shared
observation, and those co-sources live in OTHER documents. Retain B has already
upserted its ``entity_maintenance_queue`` rows in the same transaction, so A's
own upsert waits on B's uncommitted insert — while B's relabel of its document's
survivors waits on the row A just reset. The queue upsert and the mention_count
update are the only writes here that can move to the transaction's commit hook;
their reads must stay before the caller's delete.

Real SQL on two connections, through the real sweep, enqueue and relabel.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import asyncpg
import pytest

from hindsight_api.engine.db.postgresql import PostgreSQLBackend
from hindsight_api.engine.graph_maintenance import enqueue_entity_prune_candidates
from hindsight_api.engine.retain.fact_storage import (
    delete_stale_observations_for_memories,
    update_memory_units_metadata_and_tags,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.memory_backend_incompatible]


async def test_commit_counts_merge_by_summing_and_flush_before_graph_keys():
    """Two releases in one transaction debit each entity once, with the total."""
    from unittest.mock import MagicMock

    from hindsight_api.engine.db.postgresql import PostgresConnection

    raw = MagicMock()
    raw.is_in_transaction.return_value = True
    conn = PostgresConnection(raw)
    flushed: list[tuple[str, object]] = []

    async def entity_flush(c, counts):
        flushed.append(("entity", dict(counts)))

    async def graph_flush(c, ids):
        flushed.append(("graph", list(ids)))

    await conn.add_before_commit_counts("entity_maintenance:q:bank", {"e1": 2}, entity_flush)
    await conn.add_before_commit_counts("entity_maintenance:q:bank", {"e1": 3, "e2": 5}, entity_flush)
    await conn.add_before_commit("graph_maintenance:g:bank", ["u1"], graph_flush)
    await conn._run_before_commit()

    assert flushed == [("entity", {"e1": 5, "e2": 5}), ("graph", ["u1"])]
    # Rolled back work must not linger into the next transaction on this connection.
    assert not conn._before_commit and not conn._before_commit_counts


@asynccontextmanager
async def _seed(db_url: str) -> AsyncIterator[tuple[str, dict[str, uuid.UUID], asyncpg.Connection]]:
    setup = await asyncpg.connect(db_url)
    bank = f"deadlock-6656-queue-{uuid.uuid4().hex}"
    units = {name: uuid.uuid4() for name in ("a_out", "b_out", "b_surv")}
    entity = uuid.uuid4()
    await setup.execute("INSERT INTO banks(bank_id) VALUES($1)", bank)
    try:
        for doc, unit in (("doc-a", units["a_out"]), ("doc-b", units["b_out"]), ("doc-b", units["b_surv"])):
            await setup.execute("INSERT INTO documents(id, bank_id) VALUES($1, $2) ON CONFLICT DO NOTHING", doc, bank)
            await setup.execute(
                "INSERT INTO memory_units(id, bank_id, document_id, text, fact_type, consolidated_at)"
                " VALUES($1,$2,$3,'fact','world',NOW())",
                unit,
                bank,
                doc,
            )
        # Both outgoing units name one entity, so both retains upsert the same
        # entity_maintenance_queue row.
        await setup.execute(
            "INSERT INTO entities(id, bank_id, canonical_name, mention_count) VALUES($1,$2,'shared',2)",
            entity,
            bank,
        )
        await setup.execute(
            "INSERT INTO unit_entities(unit_id, entity_id) VALUES($1,$3),($2,$3)",
            units["a_out"],
            units["b_out"],
            entity,
        )
        # A's sweep retires a_out and resets b_surv, the surviving co-source in
        # B's document that B's own enqueue never touched.
        await setup.execute(
            "INSERT INTO memory_units(bank_id, text, fact_type, source_memory_ids, consolidated_at)"
            " VALUES($1,'shared observation','observation',$2,NOW())",
            bank,
            [units["a_out"], units["b_surv"]],
        )
        yield bank, {**units, "entity": entity}, setup
    finally:
        await setup.execute("DELETE FROM memory_links WHERE bank_id=$1", bank)
        await setup.execute("DELETE FROM entity_maintenance_queue WHERE bank_id=$1", bank)
        await setup.execute("DELETE FROM unit_entities WHERE entity_id=$1", entity)
        await setup.execute("DELETE FROM entities WHERE bank_id=$1", bank)
        await setup.execute("DELETE FROM memory_units WHERE bank_id=$1", bank)
        await setup.execute("DELETE FROM documents WHERE bank_id=$1", bank)
        await setup.execute("DELETE FROM banks WHERE bank_id=$1", bank)
        await setup.close()


async def test_prune_enqueue_does_not_cycle_against_the_other_documents_relabel(pg0_db_url):
    async with _seed(pg0_db_url) as (bank, ids, setup):
        backends = []
        for _ in range(2):
            backend = PostgreSQLBackend()
            await backend.initialize(pg0_db_url, min_size=1, max_size=1, command_timeout=15)
            backends.append(backend)
        try:
            both_ready = asyncio.Barrier(2)

            async def outgoing_sweep_then_enqueue() -> None:
                async with backends[0].acquire() as conn, conn.transaction():
                    await delete_stale_observations_for_memories(conn, bank, [ids["a_out"]], ops=backends[0].ops)
                    await both_ready.wait()
                    await enqueue_entity_prune_candidates(conn, bank, [str(ids["a_out"])])

            async def enqueue_then_relabel_survivors() -> None:
                async with backends[1].acquire() as conn, conn.transaction():
                    await enqueue_entity_prune_candidates(conn, bank, [str(ids["b_out"])])
                    await both_ready.wait()
                    await update_memory_units_metadata_and_tags(
                        conn, bank, "doc-b", ["session:2"], {"turns": 2}, ops=backends[1].ops
                    )

            results = await asyncio.wait_for(
                asyncio.gather(outgoing_sweep_then_enqueue(), enqueue_then_relabel_survivors(), return_exceptions=True),
                timeout=20,
            )
            assert [r for r in results if isinstance(r, BaseException)] == []

            # The deferred writes still landed: the shared entity lost both
            # postings and is queued for the prune, and the relabel survived.
            assert await setup.fetchval("SELECT mention_count FROM entities WHERE id=$1", ids["entity"]) == 0
            queued = await setup.fetchval(
                "SELECT COUNT(*) FROM entity_maintenance_queue WHERE bank_id=$1 AND entity_id=$2",
                bank,
                ids["entity"],
            )
            assert queued == 1
            tags = await setup.fetch("SELECT tags FROM memory_units WHERE bank_id=$1 ORDER BY document_id, id", bank)
            assert [list(r["tags"]) for r in tags] == [[], ["session:2"], ["session:2"]]
        finally:
            for backend in backends:
                await backend.shutdown()


async def test_savepoint_rollback_keeps_only_the_outer_debit(pg0_db_url):
    async with _seed(pg0_db_url) as (bank, ids, setup):
        backend = PostgreSQLBackend()
        await backend.initialize(pg0_db_url, min_size=1, max_size=1, command_timeout=15)
        try:
            async with backend.transaction() as conn:
                await enqueue_entity_prune_candidates(conn, bank, [str(ids["a_out"])])
                with pytest.raises(ValueError, match="cancel"):
                    async with conn.transaction():
                        await enqueue_entity_prune_candidates(conn, bank, [str(ids["b_out"])])
                        raise ValueError("cancel")
            assert await setup.fetchval("SELECT mention_count FROM entities WHERE id=$1", ids["entity"]) == 1
        finally:
            await backend.shutdown()
