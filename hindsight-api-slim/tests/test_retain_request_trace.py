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
    t = timing.RetainTiming(bank_id="b", request_id="op-1")
    t.add("embed", 0.1)
    with caplog.at_level(logging.INFO, logger="hindsight_api.engine.retain.timing"):
        timing._emit(t)
    line = next(r for r in caplog.records if "[retain-timing]" in r.getMessage())
    assert "id=op-1" in line.getMessage()
    assert "bank=b" in line.getMessage()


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
