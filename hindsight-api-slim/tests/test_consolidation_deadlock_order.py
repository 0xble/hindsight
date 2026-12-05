"""Consolidation's deadlock backstop and ordered row-lock contract."""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import asyncpg
import pytest

from hindsight_api.engine.consolidation import consolidator
from hindsight_api.engine.db.oracle import _rewrite_pg_to_oracle
from hindsight_api.engine.llm_trace import (
    LLMTraceContext,
    record_created_memory_ids,
    reset_trace_context,
    set_trace_context,
)
from hindsight_api.engine.retain import fact_storage


async def test_apply_retry_restarts_entire_transaction(monkeypatch):
    monkeypatch.setattr(consolidator.asyncio, "sleep", AsyncMock())
    attempts = []
    committed = []
    counters = []
    trace = LLMTraceContext(created_memory_ids=["prior"])
    token = set_trace_context(trace)

    @asynccontextmanager
    async def transaction():
        pending = []
        try:
            yield pending
        except BaseException:
            pending.clear()  # database rollback
            raise
        else:
            committed.extend(pending)

    async def apply():
        counters.clear()  # per-attempt in-memory result accounting
        async with transaction() as pending:
            attempts.append(1)
            pending.append("delete")
            counters.append("delete")
            record_created_memory_ids([f"attempt-{len(attempts)}"])
            if len(attempts) == 1:
                raise asyncpg.DeadlockDetectedError("deadlock detected")
            pending.append("create")
            counters.append("create")

    try:
        await consolidator._retry_deadlocked_apply(apply)
        assert trace.created_memory_ids == ["prior", "attempt-2"]
    finally:
        reset_trace_context(token)
    assert len(attempts) == 2
    assert committed == ["delete", "create"]
    assert counters == ["delete", "create"]


@pytest.mark.parametrize("first_error", [asyncpg.DeadlockDetectedError, ValueError, asyncio.CancelledError])
async def test_apply_retry_history_excludes_rolled_back_attempts(monkeypatch, first_error):
    from hindsight_api.engine.document_history import (
        note_observation_written,
        note_observations_removed,
        track_observation_changes,
    )

    monkeypatch.setattr(consolidator.asyncio, "sleep", AsyncMock())
    attempts = 0

    async def apply():
        nonlocal attempts
        attempts += 1
        note_observation_written(f"created-{attempts}", ["source"], created=True)
        note_observation_written(f"updated-{attempts}", ["source"], created=False)
        note_observations_removed({f"removed-{attempts}": ["source"]}, [f"swept-{attempts}"])
        if attempts == 1:
            raise first_error()

    with track_observation_changes() as changes:
        note_observation_written("prior-commit", ["earlier-source"], created=True)
        if first_error is asyncpg.DeadlockDetectedError:
            await consolidator._retry_deadlocked_apply(apply)
            assert changes.created == {"prior-commit": ["earlier-source"], "created-2": ["source"]}
            assert changes.updated == {"updated-2": ["source"]}
            assert changes.removed == {"removed-2": ["source"]}
            assert changes.swept_facts == {"swept-2"}
            assert attempts == 2
        else:
            with pytest.raises(first_error):
                await consolidator._retry_deadlocked_apply(apply)
            assert changes.created == {"prior-commit": ["earlier-source"]}
            assert not changes.updated and not changes.removed and not changes.swept_facts
            assert attempts == 1


async def test_apply_retry_is_bounded_and_does_not_retry_other_errors(monkeypatch):
    monkeypatch.setattr(consolidator.asyncio, "sleep", AsyncMock())
    apply = AsyncMock(side_effect=asyncpg.DeadlockDetectedError("deadlock"))
    with pytest.raises(asyncpg.DeadlockDetectedError):
        await consolidator._retry_deadlocked_apply(apply)
    assert apply.await_count == consolidator.DEFAULT_MAX_RETRIES + 1

    apply = AsyncMock(side_effect=ValueError("invalid"))
    with pytest.raises(ValueError):
        await consolidator._retry_deadlocked_apply(apply)
    apply.assert_awaited_once()


async def test_source_liveness_acquires_locks_in_id_order(monkeypatch):
    store = MagicMock()
    store.store_owned_for.return_value = False
    monkeypatch.setattr(consolidator, "get_memories", lambda: store)
    conn = MagicMock()
    first, second = uuid4(), uuid4()
    conn.fetch = AsyncMock(return_value=[{"id": first}, {"id": second}])
    assert await consolidator._filter_live_source_memories(conn, "bank", [first, second]) == [first, second]
    sql = conn.fetch.await_args.args[0]
    assert "bank_id = $2 ORDER BY id FOR SHARE" in sql


def test_oracle_rewriter_preserves_ordered_lock():
    query = "SELECT id FROM memory_units WHERE bank_id = $1 ORDER BY id FOR SHARE"
    rewritten = _rewrite_pg_to_oracle(query)
    assert "ORDER BY id FOR UPDATE" in rewritten.query


@pytest.mark.parametrize("check", ["liveness", "source_drift"])
async def test_oracle_sql_store_preserves_source_fences(monkeypatch, check):
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from hindsight_api.engine.memories.postgres import PostgresMemories

    store = PostgresMemories(config={})
    monkeypatch.setattr(consolidator, "get_memories", lambda: store)
    monkeypatch.setattr(consolidator, "get_config", lambda: SimpleNamespace(database_backend="oracle"))
    assert not store.store_owned_for("bank")
    source, deleted = uuid4(), uuid4()
    read_at = datetime(2026, 10, 1, tzinfo=UTC)
    conn = MagicMock()
    conn.fetch = AsyncMock(return_value=[{"id": source, "updated_at": read_at + timedelta(seconds=1)}])
    store.get_memories = AsyncMock(return_value=[MagicMock(unit_id=str(source))])
    if check == "liveness":
        assert await consolidator._filter_live_source_memories(conn, "bank", [source, deleted, source]) == [
            source,
            source,
        ]
    else:
        changed = await consolidator._sources_changed_since_read(
            conn, "bank", [{"id": source, "updated_at": read_at}, {"id": deleted, "updated_at": read_at}]
        )
        assert changed == [str(source)]
    store.get_memories.assert_not_awaited()
    conn.fetch.assert_awaited_once()
    sql = conn.fetch.await_args.args[0]
    assert "bank_id = $2 ORDER BY id FOR SHARE" in sql
    rewritten = _rewrite_pg_to_oracle(sql)
    assert "ORDER BY id FOR UPDATE" in rewritten.query
    assert "FOR SHARE" not in rewritten.query
    assert conn.fetch.await_args.args[2] == "bank"


async def test_store_owned_source_liveness_uses_store_lock_boundary(monkeypatch):
    """An external store may override its lock helper with a native fence."""
    store = MagicMock()
    store.store_owned_for.return_value = True
    source, deleted = uuid4(), uuid4()
    store.lock_live_memory_ids = AsyncMock(return_value={str(source)})
    store.get_memories = AsyncMock(side_effect=AssertionError("unlocked read"))
    monkeypatch.setattr(consolidator, "get_memories", lambda: store)
    conn = MagicMock()
    assert await consolidator._filter_live_source_memories(conn, "bank", [source, deleted, source]) == [source, source]
    store.lock_live_memory_ids.assert_awaited_once_with(
        conn=conn, fq_table=consolidator.fq_table, bank_id="bank", unit_ids=[source, deleted, source]
    )
    store.get_memories.assert_not_awaited()
    conn.fetch.assert_not_called()


@pytest.mark.parametrize("dialect", ["oracle", "external"])
@pytest.mark.parametrize("tags", [["scope:a"], ["scope:a", "scope:b"], []])
async def test_store_observation_count_matches_sql_containment(monkeypatch, dialect, tags):
    from types import SimpleNamespace

    from hindsight_api.engine.search.tags import filter_results_by_tags

    rows = [
        SimpleNamespace(tags=[]),
        SimpleNamespace(tags=["scope:a"]),
        SimpleNamespace(tags=["scope:a", "scope:b"]),
        SimpleNamespace(tags=["scope:b"]),
        SimpleNamespace(tags=["scope:a", "scope:b", "extra"]),
    ]
    store = MagicMock()
    store.store_owned_for.return_value = dialect == "external"
    monkeypatch.setattr(consolidator, "get_memories", lambda: store)
    monkeypatch.setattr(consolidator, "get_config", lambda: SimpleNamespace(database_backend=dialect))

    async def scan(**kwargs):
        assert kwargs["conn"] is conn
        assert kwargs["bank_id"] == "bank"
        assert kwargs["fact_types"] == ["observation"]
        matched = filter_results_by_tags(rows, kwargs["tags"], kwargs["tags_match"])
        # Exercise pagination without relying on a SQL store's scan implementation.
        offset = int(kwargs["page_token"] or "0")
        return SimpleNamespace(
            memories=matched[offset : offset + 2],
            next_page_token=str(offset + 2) if offset + 2 < len(matched) else "",
        )

    store.scan_memories = AsyncMock(side_effect=scan)
    conn = MagicMock()
    expected = sum(set(tags) <= set(row.tags) for row in rows)
    assert await consolidator._count_observations_for_scope(conn, "bank", tags) == expected
    conn.fetchval.assert_not_called()


@pytest.mark.parametrize("dialect", ["oracle", "external"])
@pytest.mark.parametrize("total", [0, 500, 50_501])
async def test_store_observation_count_exhausts_opaque_pages(monkeypatch, dialect, total):
    from types import SimpleNamespace

    store = MagicMock()
    store.store_owned_for.return_value = dialect == "external"
    monkeypatch.setattr(consolidator, "get_memories", lambda: store)
    monkeypatch.setattr(consolidator, "get_config", lambda: SimpleNamespace(database_backend=dialect))
    tokens = []

    async def scan(**kwargs):
        token = kwargs["page_token"]
        tokens.append(token)
        offset = 0 if not token else int(token.removeprefix("opaque:"))
        size = min(500, total - offset)
        return SimpleNamespace(
            memories=[None] * size,
            next_page_token=f"opaque:{offset + size}" if offset + size < total else "",
        )

    store.scan_memories = AsyncMock(side_effect=scan)
    assert await consolidator._count_observations_for_scope(MagicMock(), "bank", ["scope:a"]) == total
    assert tokens[0] == ""
    assert len(tokens) == max(1, (total + 499) // 500)


@pytest.mark.parametrize("tokens", [["same", "same"], ["a", "b", "a"]])
async def test_store_observation_count_rejects_cursor_cycles(monkeypatch, tokens):
    from types import SimpleNamespace

    store = MagicMock()
    store.store_owned_for.return_value = True
    monkeypatch.setattr(consolidator, "get_memories", lambda: store)
    store.scan_memories = AsyncMock(
        side_effect=[SimpleNamespace(memories=[], next_page_token=token) for token in tokens]
    )
    with pytest.raises(RuntimeError, match="repeated.*page token"):
        await consolidator._count_observations_for_scope(MagicMock(), "bank", [])
    assert store.scan_memories.await_count == len(tokens)


async def test_store_observation_count_continues_after_empty_page(monkeypatch):
    from types import SimpleNamespace

    store = MagicMock()
    store.store_owned_for.return_value = True
    monkeypatch.setattr(consolidator, "get_memories", lambda: store)
    store.scan_memories = AsyncMock(
        side_effect=[
            SimpleNamespace(memories=[], next_page_token="opaque"),
            SimpleNamespace(memories=[None], next_page_token=""),
        ]
    )
    assert await consolidator._count_observations_for_scope(MagicMock(), "bank", []) == 1
    assert store.scan_memories.await_args.kwargs["page_token"] == "opaque"


def test_document_update_prelocks_in_same_order():
    # The same connection is passed by the caller inside its retain transaction.
    source = Path(fact_storage.__file__).read_text()
    assert "WHERE bank_id = $1 AND document_id = $2\n        ORDER BY id FOR NO KEY UPDATE" in source
