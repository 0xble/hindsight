"""One opaque id joins a retain from dispatch to its terminal outcome.

A cut-off save is the case this exists for: the client times out, the server
keeps running, and the only way to say whether the save landed is a string both
sides logged. The id is the async operation id the client already supplies.
"""

import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hindsight_api.engine.db.ops import CLAIM_WAIT_LOG_THRESHOLD, DataAccessOps
from hindsight_api.engine.retain import timing


class _Row(dict):
    """asyncpg rows are mapping-like; a dict stands in for one here."""


def test_timing_line_carries_the_request_id(caplog):
    t = timing.RetainTiming(bank_id="b", request_id="parent-1", operation_id="child-1")
    t.add("embed", 0.1)
    with caplog.at_level(logging.INFO, logger="hindsight_api.engine.retain.timing"):
        timing._emit(t)
    line = next(r for r in caplog.records if "[retain-timing]" in r.getMessage())
    assert "id=parent-1 op=child-1" in line.getMessage()
    assert "bank=b" in line.getMessage()


@pytest.mark.asyncio
async def test_timed_retain_names_the_client_id_and_the_child(caplog):
    class Engine:
        @timing.timed_retain
        async def retain_batch_async(self, bank_id, contents, *, operation_id=None):
            timing.record("embed", 0.01)

    with caplog.at_level(logging.INFO, logger="hindsight_api.engine.retain.timing"):
        with timing.request_scope("parent-1"):
            await Engine().retain_batch_async("b", [{"content": "x"}], operation_id="child-1")
        await Engine().retain_batch_async("b", [{"content": "x"}], operation_id="child-2")
    lines = [r.getMessage() for r in caplog.records if "[retain-timing]" in r.getMessage()]
    assert "id=parent-1 op=child-1" in lines[0]
    # Outside a worker scope the operation id is all there is, and it stands in for the request id.
    assert "id=child-2 op=child-2" in lines[1]


def test_timing_line_marks_a_missing_id(caplog):
    t = timing.RetainTiming(bank_id="b")
    t.add("embed", 0.1)
    with caplog.at_level(logging.INFO, logger="hindsight_api.engine.retain.timing"):
        timing._emit(t)
    line = next(r for r in caplog.records if "[retain-timing]" in r.getMessage())
    assert "id=-" in line.getMessage()


def test_claim_wait_is_logged_only_past_the_threshold(caplog):
    now = datetime(2026, 12, 4, tzinfo=UTC)
    rows = [
        _Row(operation_id="fast", operation_type="retain", created_at=now - timedelta(seconds=5)),
        _Row(
            operation_id="slow",
            operation_type="consolidation",
            created_at=now - CLAIM_WAIT_LOG_THRESHOLD - timedelta(seconds=1),
        ),
    ]
    with caplog.at_level(logging.WARNING, logger="hindsight_api.engine.claim"):
        DataAccessOps.log_claim_waits(DataAccessOps, rows, claimed_at=now)
    lines = [r.getMessage() for r in caplog.records if "claim wait" in r.getMessage()]
    assert len(lines) == 1
    assert "slow" in lines[0]
    assert "fast" not in lines[0]


def test_claim_wait_logging_never_raises(caplog):
    DataAccessOps.log_claim_waits(DataAccessOps, [{"operation_id": "x"}], claimed_at=datetime.now(UTC))


@pytest.mark.asyncio
async def test_poller_logs_committed_retain_outcomes_with_request_ids(caplog):
    from hindsight_api.worker.poller import ClaimedTask, WorkerPoller

    rows = [
        dict(operation_id="primary", bank_id="brianle", status="failed", result_metadata={"parent_operation_id": "r1"}),
        dict(
            operation_id="peer",
            bank_id="brianle",
            status="completed",
            result_metadata={"parent_operation_id": "r2", "superseded_by": "other"},
        ),
    ]
    fetch = AsyncMock(return_value=rows)

    @asynccontextmanager
    async def acquire():
        yield SimpleNamespace(fetch=fetch, parse_json=lambda row: row)

    task = ClaimedTask("primary", {"operation_type": "retain"}, None, folded_operation_ids=["peer"])
    worker = WorkerPoller(Mock(acquire=acquire), "test-worker", AsyncMock())
    with caplog.at_level(logging.INFO, logger="hindsight_api.worker.poller"):
        await worker._log_retain_outcomes(task)
    fetch.assert_awaited_once()
    assert fetch.await_args_list[0].args[1:] == ("primary", "peer")
    assert [r.getMessage() for r in caplog.records if "[retain-outcome]" in r.getMessage()] == [
        "[retain-outcome] id=r1 op=primary bank=brianle result=failed",
        "[retain-outcome] id=r2 op=peer bank=brianle result=superseded",
    ]


@pytest.mark.asyncio
async def test_poller_traces_a_file_retain_under_the_upload_id(caplog):
    from hindsight_api.worker.poller import ClaimedTask, WorkerPoller

    rows = [
        dict(
            operation_id="retain-child",
            bank_id="brianle",
            status="completed",
            result_metadata={"document_id": "d", "file_operation_id": "upload-1"},
        )
    ]

    @asynccontextmanager
    async def acquire():
        yield SimpleNamespace(fetch=AsyncMock(return_value=rows), parse_json=lambda row: row)

    task = ClaimedTask("retain-child", {"operation_type": "retain"}, None)
    worker = WorkerPoller(Mock(acquire=acquire), "test-worker", AsyncMock())
    with caplog.at_level(logging.INFO, logger="hindsight_api.worker.poller"):
        await worker._log_retain_outcomes(task)
    assert [r.getMessage() for r in caplog.records if "[retain-outcome]" in r.getMessage()] == [
        "[retain-outcome] id=upload-1 op=retain-child bank=brianle result=completed"
    ]


@pytest.mark.asyncio
async def test_dispatch_line_names_the_client_id_and_the_child(caplog):
    from hindsight_api.engine.memory_engine import MemoryEngine

    seen = {}

    async def retain_batch_async(**kwargs):
        seen["request_id"] = timing._REQUEST_ID.get()
        seen["operation_id"] = kwargs["operation_id"]

    engine = MemoryEngine.__new__(MemoryEngine)
    engine.retain_batch_async = retain_batch_async
    engine._supersede_by_newer_retain_of_same_document = AsyncMock(return_value=None)
    engine._build_retain_outbox_callback_factory = Mock(return_value=None)
    # The parent-id lookup (#7447) reads async_operations; a child without a parent keeps its own id.
    engine._submitted_operation_ids = AsyncMock(side_effect=lambda ids: list(ids))
    task = {
        "bank_id": "brianle",
        "operation_id": "child-1",
        "_request_id": "parent-1",
        "contents": [{"content": "x", "update_mode": "append"}],
    }
    with caplog.at_level(logging.INFO, logger="hindsight_api.engine.memory_engine"):
        await engine._handle_batch_retain(task)
    assert seen == {"request_id": "parent-1", "operation_id": "child-1"}
    line = next(r.getMessage() for r in caplog.records if "[retain-dispatch]" in r.getMessage())
    assert line == "[retain-dispatch] id=parent-1 op=child-1 bank=brianle items=1"
