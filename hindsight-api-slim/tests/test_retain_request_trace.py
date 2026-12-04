"""One opaque id joins a retain from dispatch to its terminal outcome.

A cut-off save is the case this exists for: the client times out, the server
keeps running, and the only way to say whether the save landed is a string both
sides logged. The id is the async operation id the client already supplies.
"""

import logging
from datetime import UTC, datetime, timedelta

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
async def test_poller_logs_a_retain_outcome_once(caplog):
    from hindsight_api.worker.poller import WorkerPoller

    class _Task:
        operation_id = "op-9"
        task_dict = {"operation_type": "retain", "bank_id": "brianle"}

    with caplog.at_level(logging.INFO, logger="hindsight_api.worker.poller"):
        WorkerPoller._log_retain_outcome(WorkerPoller, _Task(), "failed")
        WorkerPoller._log_retain_outcome(
            WorkerPoller,
            type("T", (), {"operation_id": "x", "task_dict": {"operation_type": "consolidation"}})(),
            "failed",
        )
    lines = [r.getMessage() for r in caplog.records if "[retain-outcome]" in r.getMessage()]
    assert lines == ["[retain-outcome] id=op-9 bank=brianle result=failed"]
