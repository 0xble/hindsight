"""Two delta retains relabelling different documents must not deadlock on their links (#6656).

A delta retain relabels its document's surviving facts, then inserts semantic links from its
new facts to similar facts anywhere in the bank, all in one transaction. The link insert
key-share locks both ends. When the relabel locked its rows FOR UPDATE, two retains whose new
facts were similar to each other's documents each waited on the other's relabel lock: Postgres
logged the semantic-link insert deadlocking against itself. The relabel only changes labels, so
it now takes FOR NO KEY UPDATE, which a key-share lock does not wait on.

Real SQL on two connections through the real relabel and link insert.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import asyncpg
import pytest

from hindsight_api.engine.db.postgresql import PostgreSQLBackend
from hindsight_api.engine.memories.pg.links import _bulk_insert_links
from hindsight_api.engine.retain.fact_storage import update_memory_units_metadata_and_tags

pytestmark = [pytest.mark.asyncio, pytest.mark.memory_backend_incompatible]

_WAITING = "SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid=$1"


@asynccontextmanager
async def _two_documents(db_url: str) -> AsyncIterator[tuple[str, dict[str, uuid.UUID], asyncpg.Connection]]:
    setup = await asyncpg.connect(db_url)
    bank = f"deadlock-6656-{uuid.uuid4().hex}"
    units = {doc: uuid.uuid4() for doc in ("doc-a", "doc-b")}
    await setup.execute("INSERT INTO banks(bank_id) VALUES($1)", bank)
    try:
        for doc, unit in units.items():
            await setup.execute("INSERT INTO documents(id, bank_id) VALUES($1, $2)", doc, bank)
            await setup.execute(
                "INSERT INTO memory_units(id, bank_id, document_id, text, fact_type) VALUES($1,$2,$3,'fact','world')",
                unit,
                bank,
                doc,
            )
        yield bank, units, setup
    finally:
        await setup.execute("DELETE FROM memory_links WHERE bank_id=$1", bank)
        await setup.execute("DELETE FROM memory_units WHERE bank_id=$1", bank)
        await setup.execute("DELETE FROM documents WHERE bank_id=$1", bank)
        await setup.execute("DELETE FROM banks WHERE bank_id=$1", bank)
        await setup.close()


async def test_relabels_do_not_block_cross_document_links(pg0_db_url):
    async with _two_documents(pg0_db_url) as (bank, units, setup):
        backends = []
        for _ in range(2):
            b = PostgreSQLBackend()
            await b.initialize(pg0_db_url, min_size=1, max_size=1, command_timeout=15)
            backends.append(b)
        try:
            both_relabelled = asyncio.Barrier(2)

            async def delta_retain(backend: PostgreSQLBackend, own: str, other: str) -> None:
                async with backend.acquire() as conn, conn.transaction():
                    await update_memory_units_metadata_and_tags(
                        conn, bank, own, ["session:2"], {"turns": 2}, ops=backend.ops
                    )
                    await both_relabelled.wait()
                    # A semantic link from this document's fact to the other document's.
                    await _bulk_insert_links(
                        conn,
                        [(units[own], units[other], "semantic", 0.9, None)],
                        bank_id=bank,
                        ops=backend.ops,
                    )

            results = await asyncio.wait_for(
                asyncio.gather(
                    delta_retain(backends[0], "doc-a", "doc-b"),
                    delta_retain(backends[1], "doc-b", "doc-a"),
                    return_exceptions=True,
                ),
                timeout=20,
            )
            assert [r for r in results if isinstance(r, BaseException)] == []
            assert await setup.fetchval("SELECT COUNT(*) FROM memory_links WHERE bank_id=$1", bank) == 2
            tags = await setup.fetch("SELECT tags FROM memory_units WHERE bank_id=$1", bank)
            assert [list(r["tags"]) for r in tags] == [["session:2"], ["session:2"]]
        finally:
            for b in backends:
                await b.shutdown()


async def test_relabel_still_excludes_consolidation_source_locks(pg0_db_url):
    """The weaker lock must still fence consolidation's FOR SHARE source check (#5433)."""
    async with _two_documents(pg0_db_url) as (bank, units, setup):
        backend = PostgreSQLBackend()
        await backend.initialize(pg0_db_url, min_size=1, max_size=1, command_timeout=15)
        other = await asyncpg.connect(pg0_db_url)
        try:
            other_pid = await other.fetchval("SELECT pg_backend_pid()")
            async with backend.acquire() as conn, conn.transaction():
                await update_memory_units_metadata_and_tags(
                    conn, bank, "doc-a", ["session:2"], {"turns": 2}, ops=backend.ops
                )
                share = asyncio.create_task(
                    other.fetch(
                        "SELECT id FROM memory_units WHERE id = ANY($1::uuid[]) ORDER BY id FOR SHARE",
                        [units["doc-a"]],
                    )
                )
                for _ in range(200):
                    if await setup.fetchval(_WAITING, other_pid):
                        break
                    await asyncio.sleep(0.01)
                assert await setup.fetchval(_WAITING, other_pid)
                assert not share.done()
            await asyncio.wait_for(share, 5)
        finally:
            await other.close()
            await backend.shutdown()
