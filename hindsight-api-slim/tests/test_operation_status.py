"""
Tests that async operation statuses (pending, processing, completed, failed, cancelled)
are correctly exposed through list and get API endpoints.

Regression tests:
- Previously the API collapsed 'processing' into 'pending', hiding the real status.
- Cancel used to delete the operation row; now it sets status to 'cancelled'.
- Retry now accepts both 'failed' and 'cancelled' operations.
"""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from pydantic import ValidationError

from hindsight_api.api import create_app
from hindsight_api.api.http import OperationResponse, OperationStatusResponse
from hindsight_api.engine.memory_engine import _file_convert_failure_metadata, _operation_details
from hindsight_api.engine.parsers.ocr_quality import LowQualityOcrError, evaluate_ocr_quality


@pytest.mark.parametrize("operation_type", ["retain", "consolidation", "file_convert_retain", "refresh_mental_model"])
@pytest.mark.parametrize(
    "metadata",
    [{}, {"details": {}}, {"details": ""}, {"outcome": ""}, {"failure_class": "", "failure_reason": ""}],
)
def test_unreported_or_malformed_operation_details_are_null(operation_type: str, metadata: dict[str, object]) -> None:
    # Both list/get project typed details here rather than echoing raw metadata.
    assert _operation_details(operation_type, metadata) is None


@pytest.mark.parametrize("model", [OperationResponse, OperationStatusResponse])
@pytest.mark.parametrize("details", [{}, ""])
def test_server_operation_models_reject_empty_nontyped_details(
    model: type[OperationResponse] | type[OperationStatusResponse], details: dict[str, object] | str
) -> None:
    payload = {
        "id": "op",
        "operation_id": "op",
        "task_type": "retain",
        "items_count": 1,
        "created_at": "2026-10-01T00:00:00Z",
        "status": "completed",
        "error_message": None,
        "details": details,
    }
    assert model.model_validate({**payload, "details": None}).details is None
    with pytest.raises(ValidationError) as caught:
        model.model_validate(payload)
    assert all(error["loc"][0] == "details" for error in caught.value.errors())


@pytest_asyncio.fixture
async def api_client(memory):
    app = create_app(memory, initialize_memory=False)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.fixture
def test_bank_id():
    return f"op_status_test_{datetime.now().timestamp()}"


async def _ensure_bank(pool, bank_id: str) -> None:
    """Create a bank row if it doesn't already exist."""
    await pool.execute(
        """
        INSERT INTO banks (bank_id) VALUES ($1)
        ON CONFLICT (bank_id) DO NOTHING
        """,
        bank_id,
    )


async def _insert_operation(pool, bank_id: str, status: str) -> str:
    """Insert a test operation with the given status and return its ID."""
    op_id = uuid.uuid4()
    await pool.execute(
        """
        INSERT INTO async_operations (operation_id, bank_id, operation_type, status, task_payload)
        VALUES ($1, $2, 'retain', $3, '{"test": true}'::jsonb)
        """,
        op_id,
        bank_id,
        status,
    )
    return str(op_id)


@pytest.mark.asyncio
async def test_low_quality_ocr_failure_exposes_stable_terminal_details(api_client, memory, test_bank_id):
    """Callers can settle deterministic OCR rejection without parsing error prose."""
    pool = memory._pool
    await _ensure_bank(pool, test_bank_id)
    op_id = uuid.uuid4()
    await pool.execute(
        """
        INSERT INTO async_operations (operation_id, bank_id, operation_type, status, task_payload)
        VALUES ($1, $2, 'file_convert_retain', 'processing', '{"test": true}'::jsonb)
        """,
        op_id,
        test_bank_id,
    )

    rejection = evaluate_ocr_quality("I am unable to read the image")
    low_quality = LowQualityOcrError("iris", "photo.heic", rejection)
    wrapped = RuntimeError("Failed to parse file")
    wrapped.__cause__ = low_quality

    await memory._mark_operation_failed(
        str(op_id),
        "Failed to parse file",
        "traceback",
        result_metadata=_file_convert_failure_metadata(wrapped),
    )

    response = await api_client.get(f"/v1/default/banks/{test_bank_id}/operations/{op_id}")
    assert response.status_code == 200
    operation = response.json()
    assert operation["status"] == "failed"
    assert operation["completed_at"] is not None
    assert operation["details"] == {
        "operation_type": "file_convert_retain",
        "failure_class": "low_quality_ocr",
        "failure_reason": "refusal_or_no_text_response",
        "parsers": None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "content_type", "error_kind", "expected", "reason"),
    [
        ("photo.jpg", "image/jpeg", "empty", "skipped", "empty_content"),
        ("photo.png", "image/png", "ocr", "skipped", "no_meaningful_text"),
        ("refused.jpg", "image/jpeg", "refusal", "failed", "refusal_or_no_text_response"),
        ("scan.pdf", "application/pdf", "empty", "failed", "empty_content"),
        ("corrupt.jpg", "image/jpeg", "corrupt", "failed", None),
    ],
)
async def test_file_task_records_terminal_outcome(
    api_client, memory, test_bank_id, monkeypatch, caplog, filename, content_type, error_kind, expected, reason
):
    from hindsight_api.engine.parsers import NoExtractableContentError

    pool = memory._pool
    await _ensure_bank(pool, test_bank_id)
    op_id = uuid.uuid4()
    await pool.execute(
        "INSERT INTO async_operations (operation_id, bank_id, operation_type, status, task_payload) "
        "VALUES ($1, $2, 'file_convert_retain', 'processing', '{}'::jsonb)",
        op_id,
        test_bank_id,
    )

    async def convert(_task):
        if error_kind == "empty":
            raise NoExtractableContentError("no text", parsers=["markitdown"])
        if error_kind in {"ocr", "refusal"}:
            response = "---" if error_kind == "ocr" else "I am unable to read the image"
            raise LowQualityOcrError("iris", filename, evaluate_ocr_quality(response))
        raise ValueError("corrupt input")

    monkeypatch.setattr(memory, "_handle_file_convert_retain", convert)
    await memory.execute_task(
        {
            "type": "file_convert_retain",
            "bank_id": test_bank_id,
            "operation_id": str(op_id),
            "original_filename": filename,
            "content_type": content_type,
        }
    )
    path = f"/v1/default/banks/{test_bank_id}/operations"
    response = await api_client.get(f"{path}/{op_id}")
    assert response.status_code == 200, response.text
    operation = response.json()
    assert operation["status"] == expected
    assert operation["completed_at"] is not None
    assert (operation["error_message"] is None) == (expected == "skipped")
    if reason:
        assert operation["details"]["failure_reason"] == reason
    else:
        assert operation["details"] is None
    if expected == "skipped":
        assert operation["details"]["failure_class"] == "no_text_image"
        assert "Task execution failed: file_convert_retain" not in caplog.text
        await memory._mark_operation_failed(str(op_id), "late error", "traceback")
        await memory._mark_operation_completed(str(op_id))
        retry = await api_client.post(f"{path}/{op_id}/retry")
        assert retry.status_code == 409
    listing = await api_client.get(path, params={"status": expected})
    assert listing.status_code == 200
    assert [(row["id"], row["status"]) for row in listing.json()["operations"]] == [(str(op_id), expected)]


@pytest.mark.asyncio
async def test_retry_clears_stale_file_conversion_failure_details(api_client, memory, test_bank_id):
    """A retry must not keep reporting the deterministic failure from its previous attempt."""
    pool = memory._pool
    await _ensure_bank(pool, test_bank_id)

    op_id = uuid.uuid4()
    await pool.execute(
        """
        INSERT INTO async_operations (
            operation_id, bank_id, operation_type, status, task_payload, result_metadata
        )
        VALUES (
            $1, $2, 'file_convert_retain', 'failed', '{"test": true}'::jsonb,
            '{"source":"fixture","failure_class":"low_quality_ocr",'
            '"failure_reason":"refusal_or_no_text_response"}'::jsonb
        )
        """,
        op_id,
        test_bank_id,
    )

    response = await api_client.post(f"/v1/default/banks/{test_bank_id}/operations/{op_id}/retry")
    assert response.status_code == 200

    response = await api_client.get(f"/v1/default/banks/{test_bank_id}/operations/{op_id}")
    operation = response.json()
    assert operation["status"] == "pending"
    assert operation.get("details") is None

    raw = await pool.fetchrow(
        "SELECT result_metadata FROM async_operations WHERE operation_id = $1",
        op_id,
    )
    assert json.loads(raw["result_metadata"])["source"] == "fixture"

    await memory._mark_operation_failed(str(op_id), "parser crashed", "traceback")

    response = await api_client.get(f"/v1/default/banks/{test_bank_id}/operations/{op_id}")
    operation = response.json()
    assert operation["status"] == "failed"
    assert operation.get("details") is None


def test_unclassified_file_failure_has_no_structured_metadata():
    assert _file_convert_failure_metadata(RuntimeError("parser crashed")) == {}


@pytest.mark.asyncio
async def test_list_operations_returns_processing_status(api_client, memory, test_bank_id):
    """GET /operations should return 'processing' status, not collapse it to 'pending'."""
    pool = memory._pool
    await _ensure_bank(pool, test_bank_id)

    pending_id = await _insert_operation(pool, test_bank_id, "pending")
    processing_id = await _insert_operation(pool, test_bank_id, "processing")

    response = await api_client.get(f"/v1/default/banks/{test_bank_id}/operations")
    assert response.status_code == 200
    ops = response.json()["operations"]

    statuses_by_id = {op["id"]: op["status"] for op in ops}
    assert statuses_by_id[pending_id] == "pending"
    assert statuses_by_id[processing_id] == "processing"


@pytest.mark.asyncio
async def test_list_operations_filter_by_processing(api_client, memory, test_bank_id):
    """Filtering by status=processing should only return processing operations."""
    pool = memory._pool
    await _ensure_bank(pool, test_bank_id)

    await _insert_operation(pool, test_bank_id, "pending")
    processing_id = await _insert_operation(pool, test_bank_id, "processing")

    response = await api_client.get(
        f"/v1/default/banks/{test_bank_id}/operations",
        params={"status": "processing"},
    )
    assert response.status_code == 200
    ops = response.json()["operations"]

    assert len(ops) == 1
    assert ops[0]["id"] == processing_id
    assert ops[0]["status"] == "processing"


@pytest.mark.asyncio
async def test_list_operations_filter_by_pending_excludes_processing(api_client, memory, test_bank_id):
    """Filtering by status=pending should NOT include processing operations."""
    pool = memory._pool
    await _ensure_bank(pool, test_bank_id)

    pending_id = await _insert_operation(pool, test_bank_id, "pending")
    await _insert_operation(pool, test_bank_id, "processing")

    response = await api_client.get(
        f"/v1/default/banks/{test_bank_id}/operations",
        params={"status": "pending"},
    )
    assert response.status_code == 200
    ops = response.json()["operations"]

    assert len(ops) == 1
    assert ops[0]["id"] == pending_id
    assert ops[0]["status"] == "pending"


@pytest.mark.asyncio
async def test_get_operation_returns_processing_status(api_client, memory, test_bank_id):
    """GET /operations/{id} should return 'processing' status."""
    pool = memory._pool
    await _ensure_bank(pool, test_bank_id)

    processing_id = await _insert_operation(pool, test_bank_id, "processing")

    response = await api_client.get(f"/v1/default/banks/{test_bank_id}/operations/{processing_id}")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "processing"
    assert data["operation_id"] == processing_id


@pytest.mark.asyncio
async def test_all_statuses_returned_correctly(api_client, memory, test_bank_id):
    """All four DB statuses should be returned as-is through both list and get endpoints."""
    pool = memory._pool
    await _ensure_bank(pool, test_bank_id)

    ids = {}
    for status in ("pending", "processing", "completed", "failed", "cancelled"):
        ids[status] = await _insert_operation(pool, test_bank_id, status)

    # Verify list endpoint
    response = await api_client.get(f"/v1/default/banks/{test_bank_id}/operations")
    assert response.status_code == 200
    ops = response.json()["operations"]
    statuses_by_id = {op["id"]: op["status"] for op in ops}

    for status, op_id in ids.items():
        assert statuses_by_id[op_id] == status, f"List: expected {status} for {op_id}, got {statuses_by_id[op_id]}"

    # Verify get endpoint for each
    for status, op_id in ids.items():
        response = await api_client.get(f"/v1/default/banks/{test_bank_id}/operations/{op_id}")
        assert response.status_code == 200
        assert response.json()["status"] == status, f"Get: expected {status} for {op_id}"


@pytest.mark.asyncio
async def test_cancel_sets_cancelled_status(api_client, memory, test_bank_id):
    """DELETE /operations/{id} should set status to 'cancelled', not delete the row."""
    pool = memory._pool
    await _ensure_bank(pool, test_bank_id)

    op_id = await _insert_operation(pool, test_bank_id, "pending")

    # Cancel the operation
    response = await api_client.delete(f"/v1/default/banks/{test_bank_id}/operations/{op_id}")
    assert response.status_code == 200
    assert response.json()["success"] is True

    # Verify the operation still exists with 'cancelled' status
    response = await api_client.get(f"/v1/default/banks/{test_bank_id}/operations/{op_id}")
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"

    # Verify it shows up in list with cancelled filter
    response = await api_client.get(
        f"/v1/default/banks/{test_bank_id}/operations",
        params={"status": "cancelled"},
    )
    assert response.status_code == 200
    ops = response.json()["operations"]
    assert len(ops) == 1
    assert ops[0]["id"] == op_id


@pytest.mark.asyncio
async def test_retry_cancelled_operation(api_client, memory, test_bank_id):
    """POST /operations/{id}/retry should accept cancelled operations."""
    pool = memory._pool
    await _ensure_bank(pool, test_bank_id)

    op_id = await _insert_operation(pool, test_bank_id, "cancelled")

    # Retry the cancelled operation
    response = await api_client.post(f"/v1/default/banks/{test_bank_id}/operations/{op_id}/retry")
    assert response.status_code == 200
    assert response.json()["success"] is True

    # Verify the operation is now pending
    response = await api_client.get(f"/v1/default/banks/{test_bank_id}/operations/{op_id}")
    assert response.status_code == 200
    assert response.json()["status"] == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", ["failed", "cancelled"])
async def test_fresh_terminal_operation_keeps_payload_and_remains_retryable(
    api_client, memory, test_bank_id, terminal_status
):
    """Retry depends on the original task payload remaining present throughout retention."""
    pool = memory._pool
    await _ensure_bank(pool, test_bank_id)
    op_id = await _insert_operation(pool, test_bank_id, terminal_status)

    raw_before = await pool.fetchrow(
        "SELECT status, task_payload FROM async_operations WHERE operation_id = $1",
        uuid.UUID(op_id),
    )
    assert raw_before["status"] == terminal_status
    assert raw_before["task_payload"] is not None

    response = await api_client.post(f"/v1/default/banks/{test_bank_id}/operations/{op_id}/retry")
    assert response.status_code == 200

    raw_after = await pool.fetchrow(
        "SELECT status, task_payload FROM async_operations WHERE operation_id = $1",
        uuid.UUID(op_id),
    )
    assert raw_after["status"] == "pending"
    assert raw_after["task_payload"] is not None


@pytest.mark.asyncio
async def test_retry_does_not_acknowledge_operation_deleted_by_cleanup(api_client, memory, test_bank_id):
    """A pruning winner must turn a concurrent retry into 404, never false 200."""
    pool = memory._pool
    await _ensure_bank(pool, test_bank_id)
    op_id = await _insert_operation(pool, test_bank_id, "failed")
    op_uuid = uuid.UUID(op_id)

    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.fetchrow(
                "SELECT operation_id FROM async_operations WHERE operation_id = $1 FOR UPDATE",
                op_uuid,
            )
            retry_task = asyncio.create_task(
                api_client.post(f"/v1/default/banks/{test_bank_id}/operations/{op_id}/retry")
            )
            await asyncio.sleep(0)
            await conn.execute("DELETE FROM async_operations WHERE operation_id = $1", op_uuid)

    response = await retry_task
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_retry_rejects_non_retriable_statuses(api_client, memory, test_bank_id):
    """POST /operations/{id}/retry should reject pending, processing, and completed operations."""
    pool = memory._pool
    await _ensure_bank(pool, test_bank_id)

    for status in ("pending", "processing", "completed"):
        op_id = await _insert_operation(pool, test_bank_id, status)
        response = await api_client.post(f"/v1/default/banks/{test_bank_id}/operations/{op_id}/retry")
        assert response.status_code == 409, f"Expected 409 for {status}, got {response.status_code}"


@pytest.mark.asyncio
async def test_retry_rejects_batch_retain_parent(api_client, memory, test_bank_id):
    """A failed batch_retain parent with no retryable work must not be revived into a re-stranded state.

    The parent is a payload-less status aggregator, so retrying it only makes sense
    when it still has failed/cancelled children to re-run (see the retry tests in
    test_async_batch_retain.py). This parent has no children at all, so there is
    nothing to re-queue — reviving it would strand it 'pending' forever (issue #2985).
    The 409 should point the caller at resubmit + delete instead.
    """
    pool = memory._pool
    await _ensure_bank(pool, test_bank_id)

    op_id = uuid.uuid4()
    await pool.execute(
        """
        INSERT INTO async_operations (operation_id, bank_id, operation_type, status, task_payload)
        VALUES ($1, $2, 'batch_retain', 'failed', NULL)
        """,
        op_id,
        test_bank_id,
    )

    response = await api_client.post(f"/v1/default/banks/{test_bank_id}/operations/{op_id}/retry")
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert "batch_retain parent" in detail
    assert "delete" in detail.lower()

    # Guard must not have mutated the row.
    row = await pool.fetchrow(
        "SELECT status FROM async_operations WHERE operation_id = $1",
        op_id,
    )
    assert row["status"] == "failed"

    # But it remains deletable as the sanctioned cleanup path.
    response = await api_client.delete(f"/v1/default/banks/{test_bank_id}/operations/{op_id}/delete")
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_cancel_rejects_terminal_operations(api_client, memory, test_bank_id):
    """DELETE /operations/{id} should refuse operations that already finished."""
    pool = memory._pool
    await _ensure_bank(pool, test_bank_id)

    for status in ("completed", "failed", "cancelled"):
        op_id = await _insert_operation(pool, test_bank_id, status)
        response = await api_client.delete(f"/v1/default/banks/{test_bank_id}/operations/{op_id}")
        assert response.status_code == 409, f"Expected 409 for {status}, got {response.status_code}"


@pytest.mark.asyncio
async def test_cancel_processing_operation(api_client, memory, test_bank_id):
    """DELETE /operations/{id} should cancel an in-flight operation (issue #4131).

    This is the only way to clear a row stranded in 'processing' by a worker that
    was killed before it could write a terminal status.
    """
    pool = memory._pool
    await _ensure_bank(pool, test_bank_id)

    op_id = await _insert_operation(pool, test_bank_id, "processing")

    response = await api_client.delete(f"/v1/default/banks/{test_bank_id}/operations/{op_id}")
    assert response.status_code == 200
    assert response.json()["success"] is True

    response = await api_client.get(f"/v1/default/banks/{test_bank_id}/operations/{op_id}")
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"

    # And the stranded work can be re-queued once it is unwedged.
    response = await api_client.post(f"/v1/default/banks/{test_bank_id}/operations/{op_id}/retry")
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_cancelling_last_child_terminalises_parent(api_client, memory, test_bank_id):
    """A cancelled child must not strand its batch_retain parent in 'processing' (issue #4131).

    'cancelled' is a done state for the sibling rollup, and the cancel itself performs the
    rollup — otherwise nothing else ever writes the parent's terminal status and the batch
    sits in 'processing' forever, which is the exact wedge this endpoint clears.
    """
    pool = memory._pool
    await _ensure_bank(pool, test_bank_id)

    parent_id = uuid.uuid4()
    await pool.execute(
        """
        INSERT INTO async_operations (operation_id, bank_id, operation_type, status, result_metadata)
        VALUES ($1, $2, 'batch_retain', 'processing', '{"is_parent": true}'::jsonb)
        """,
        parent_id,
        test_bank_id,
    )

    child_ids = []
    for status in ("completed", "processing"):
        child_id = uuid.uuid4()
        await pool.execute(
            """
            INSERT INTO async_operations (operation_id, bank_id, operation_type, status, result_metadata)
            VALUES ($1, $2, 'retain', $3, $4::jsonb)
            """,
            child_id,
            test_bank_id,
            status,
            f'{{"parent_operation_id": "{parent_id}"}}',
        )
        child_ids.append(child_id)

    # Cancel the one child still in flight — it is the last outstanding sibling.
    response = await api_client.delete(f"/v1/default/banks/{test_bank_id}/operations/{child_ids[1]}")
    assert response.status_code == 200

    parent_status = await pool.fetchval("SELECT status FROM async_operations WHERE operation_id = $1", parent_id)
    assert parent_status == "cancelled", "parent must not be left in 'processing'"


@pytest.mark.asyncio
async def test_delete_removes_terminal_operation(api_client, memory, test_bank_id):
    """DELETE /operations/{id}/delete should remove a failed operation's row entirely."""
    pool = memory._pool
    await _ensure_bank(pool, test_bank_id)

    op_id = await _insert_operation(pool, test_bank_id, "failed")

    response = await api_client.delete(f"/v1/default/banks/{test_bank_id}/operations/{op_id}/delete")
    assert response.status_code == 200
    assert response.json()["success"] is True

    # get_operation_status returns a not_found dict (not HTTP 404)
    response = await api_client.get(f"/v1/default/banks/{test_bank_id}/operations/{op_id}")
    assert response.status_code == 200
    assert response.json()["status"] == "not_found"

    response = await api_client.get(
        f"/v1/default/banks/{test_bank_id}/operations",
        params={"status": "failed"},
    )
    assert response.status_code == 200
    assert response.json()["operations"] == []


@pytest.mark.asyncio
async def test_delete_rejects_non_terminal_statuses(api_client, memory, test_bank_id):
    """DELETE /operations/{id}/delete should reject pending and processing operations."""
    pool = memory._pool
    await _ensure_bank(pool, test_bank_id)

    for status in ("pending", "processing"):
        op_id = await _insert_operation(pool, test_bank_id, status)
        response = await api_client.delete(f"/v1/default/banks/{test_bank_id}/operations/{op_id}/delete")
        assert response.status_code == 409, f"Expected 409 for {status}, got {response.status_code}"


@pytest.mark.asyncio
async def test_delete_wrong_bank_returns_404(api_client, memory, test_bank_id):
    """DELETE under a different valid bank must 404 and leave the row intact."""
    pool = memory._pool
    bank_a = test_bank_id
    bank_b = f"{test_bank_id}_other"
    await _ensure_bank(pool, bank_a)
    await _ensure_bank(pool, bank_b)

    op_id = await _insert_operation(pool, bank_a, "failed")

    response = await api_client.delete(f"/v1/default/banks/{bank_b}/operations/{op_id}/delete")
    assert response.status_code == 404

    response = await api_client.get(f"/v1/default/banks/{bank_a}/operations/{op_id}")
    assert response.status_code == 200
    assert response.json()["status"] == "failed"


@pytest.mark.asyncio
async def test_operations_report_start_and_end(api_client, memory, test_bank_id):
    """Both reads say when a worker started an operation and when it ended (#6545).

    The start is the worker's claim time. A parent batch is never claimed itself, so the
    list leaves its start empty and the single read takes the earliest sub-batch start.
    """
    pool = memory._pool
    await _ensure_bank(pool, test_bank_id)
    claimed = datetime(2026, 1, 15, 10, 31, tzinfo=UTC)
    ended = datetime(2026, 1, 15, 10, 33, tzinfo=UTC)

    done_id = uuid.uuid4()
    await pool.execute(
        """
        INSERT INTO async_operations (operation_id, bank_id, operation_type, status, claimed_at, completed_at)
        VALUES ($1, $2, 'consolidation', 'completed', $3, $4)
        """,
        done_id,
        test_bank_id,
        claimed,
        ended,
    )
    queued_id = await _insert_operation(pool, test_bank_id, "pending")

    parent_id = uuid.uuid4()
    await pool.execute(
        """
        INSERT INTO async_operations (operation_id, bank_id, operation_type, status, result_metadata)
        VALUES ($1, $2, 'batch_retain', 'processing', '{"is_parent": true}'::jsonb)
        """,
        parent_id,
        test_bank_id,
    )
    for offset_min in (5, 2):
        await pool.execute(
            """
            INSERT INTO async_operations
                (operation_id, bank_id, operation_type, status, result_metadata, claimed_at)
            VALUES ($1, $2, 'retain', 'processing', $3::jsonb, $4)
            """,
            uuid.uuid4(),
            test_bank_id,
            f'{{"parent_operation_id": "{parent_id}"}}',
            claimed + timedelta(minutes=offset_min),
        )

    response = await api_client.get(f"/v1/default/banks/{test_bank_id}/operations")
    assert response.status_code == 200
    by_id = {op["id"]: op for op in response.json()["operations"]}
    assert datetime.fromisoformat(by_id[str(done_id)]["started_at"]) == claimed
    assert datetime.fromisoformat(by_id[str(done_id)]["completed_at"]) == ended
    assert by_id[queued_id]["started_at"] is None
    assert by_id[queued_id]["completed_at"] is None
    assert by_id[str(parent_id)]["started_at"] is None

    done = (await api_client.get(f"/v1/default/banks/{test_bank_id}/operations/{done_id}")).json()
    assert datetime.fromisoformat(done["started_at"]) == claimed
    assert datetime.fromisoformat(done["completed_at"]) == ended

    parent = (await api_client.get(f"/v1/default/banks/{test_bank_id}/operations/{parent_id}")).json()
    assert datetime.fromisoformat(parent["started_at"]) == claimed + timedelta(minutes=2)


@pytest.mark.asyncio
async def test_parent_requires_complete_child_set(memory, test_bank_id, request_context):
    pool = memory._pool
    await _ensure_bank(pool, test_bank_id)
    parent = uuid.uuid4()
    insert = "INSERT INTO async_operations (operation_id,bank_id,operation_type,status,result_metadata) VALUES ($1,$2,'knowledge_ingest',$3,$4::jsonb)"
    await pool.execute(insert, parent, test_bank_id, "pending", json.dumps({"is_parent": True, "num_sub_batches": 2}))
    for count in range(3):
        result = await memory.get_operation_status(test_bank_id, parent.hex.upper(), request_context=request_context)
        assert result["status"] == ("completed" if count == 2 else "pending")
        assert (result["completed_at"] is not None) == (count == 2)
        assert len(result["child_operations"]) == count
        if count < 2:
            await pool.execute(
                insert,
                uuid.uuid4(),
                test_bank_id,
                "completed",
                json.dumps({"parent_operation_id": str(parent), "sub_batch_index": count}),
            )
