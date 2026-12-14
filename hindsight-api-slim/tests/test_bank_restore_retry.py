"""A retried whole-bank restore: what its crash-retry marker may delete, and when it stops retrying.

The two follow-ups #6408 left open:

- The crash-retry marker stored only the bank id. A restore that crashed, whose leftovers
  were then deleted and the id taken by another bank before the retry ran, deleted that
  other bank as its own half-restored one. The marker now also carries the bank row's
  ``internal_id``, and the retry deletes only a bank that still has it.
- A restore's refusals (the target exists, another restore created it first, the archive
  has no bank row) are the same on every run, but they were plain ``ValueError``s, which
  the worker retried before failing the operation. They now fail it at once.
"""

import asyncio
import json
import uuid
from dataclasses import dataclass
from typing import Any

import asyncpg
import pytest

from hindsight_api.engine.db_utils import acquire_with_retry
from hindsight_api.engine.memory_engine import _is_non_retryable_task_error
from hindsight_api.engine.retain import bank_utils
from hindsight_api.engine.schema import fq_table
from hindsight_api.engine.storage import bank_storage_prefix
from hindsight_api.engine.transfer import TransferScope, export_bank, importer
from hindsight_api.worker.exceptions import RetryTaskAt


def _bank(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


async def _documents(memory, bank_id: str, request_context) -> list[str]:
    docs = await memory.list_documents(bank_id, request_context=request_context)
    return sorted(d["id"] for d in docs["items"])


@dataclass
class _CrashedRestore:
    """A restore that crashed mid-import: its archive, and the task the worker would retry."""

    archive: bytes
    task: dict[str, Any]


async def _crash_a_restore(
    memory, monkeypatch, request_context, src: str, dst: str, *, bank_config: bool = True
) -> _CrashedRestore:
    """Run a restore of ``src`` into ``dst`` through the task layer and crash it after the
    first document batch committed."""
    await memory.retain_async(
        bank_id=src, content="Alice works at Google.", document_id="doc-1", request_context=request_context
    )
    await memory.retain_async(
        bank_id=src, content="Carol lives in Paris.", document_id="doc-2", request_context=request_context
    )
    async with acquire_with_retry(await memory._get_backend()) as conn:
        archive = await export_bank(conn, src)

    submitted: list[dict[str, Any]] = []
    real_submit = memory._task_backend.submit_task

    async def record_task(task_dict: dict[str, Any]) -> None:
        if task_dict.get("type") == "import_bank":
            submitted.append(dict(task_dict))
        await real_submit(task_dict)

    monkeypatch.setattr(memory._task_backend, "submit_task", record_task)
    monkeypatch.setattr(importer, "_DOCUMENT_BATCH_SIZE", 1)
    real_batch = importer._import_document_batch
    calls = 0

    async def crash_on_second_batch(**kwargs: Any) -> list[importer._ImportedFactBatch]:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("worker died")
        return await real_batch(**kwargs)

    monkeypatch.setattr(importer, "_import_document_batch", crash_on_second_batch)
    with pytest.raises(RetryTaskAt, match="worker died"):
        await memory.submit_bank_import_async(
            src, archive, request_context, target_bank_id=dst, scope=TransferScope(bank_config=bank_config)
        )
    monkeypatch.setattr(importer, "_import_document_batch", real_batch)
    [task] = submitted
    # The crash left a partial bank behind, marked as this operation's own.
    assert await _documents(memory, dst, request_context) == ["doc-1"]
    return _CrashedRestore(archive=archive, task=task)


@pytest.mark.asyncio
@pytest.mark.memory_backend_incompatible
@pytest.mark.parametrize("bank_config", [True, False], ids=["with-config", "without-config"])
@pytest.mark.parametrize("race", [False, True])
async def test_a_retry_leaves_alone_a_bank_that_took_the_id_after_the_crash(
    memory, request_context, monkeypatch, bank_config, race
):
    src = _bank("retry-src")
    dst = _bank("retry-dst")
    try:
        task = (await _crash_a_restore(memory, monkeypatch, request_context, src, dst, bank_config=bank_config)).task

        delete = memory.delete_bank

        async def replace():
            await delete(dst, request_context=request_context)
            await memory.retain_async(
                bank_id=dst, content="Dave lives in Rome.", document_id="dave", request_context=request_context
            )

        async def replace_before_lock(*args, **kwargs):
            monkeypatch.setattr(memory, "delete_bank", delete)
            await replace()
            return await delete(*args, **kwargs)

        if race:
            monkeypatch.setattr(memory, "delete_bank", replace_before_lock)
        else:
            await replace()

        # The retry, as the worker runs it. It must not delete the bank that is there now,
        # and since that refusal repeats on every run, it fails the operation instead of
        # scheduling another retry.
        await memory.execute_task({**task, "_retry_count": 1})

        assert await _documents(memory, dst, request_context) == ["dave"]
        status = await memory.get_operation_status(src, task["operation_id"], request_context=request_context)
        assert status["status"] == "failed"
        assert "already exists" in (status.get("error_message") or "")
    finally:
        await memory.delete_bank(src, request_context=request_context)
        await memory.delete_bank(dst, request_context=request_context)


@pytest.mark.asyncio
@pytest.mark.memory_backend_incompatible
async def test_restore_cleanup_rolls_back_and_retries_with_one_slot(memory, request_context, monkeypatch, pg0_db_url):
    src, dst = _bank("retry-src"), _bank("retry-dst")
    key = f"{bank_storage_prefix(dst)}files/partial.txt"
    try:
        crashed = await _crash_a_restore(memory, monkeypatch, request_context, src, dst)
        storage = memory._file_storage
        await storage.store(file_data=b"partial", key=key)
        sweep = storage.delete_prefix_in_transaction
        backend = await memory._get_backend()
        pool = await memory._get_pool()
        owner = await pool.fetchval("SELECT internal_id FROM banks WHERE bank_id=$1", dst)

        async def abort_after_sweep(*args, **kwargs):
            await sweep(*args, **kwargs)
            raise RuntimeError("abort after file sweep")

        with monkeypatch.context() as fault:
            fault.setattr(storage, "delete_prefix_in_transaction", abort_after_sweep)
            with pytest.raises(Exception, match="abort after file sweep"):
                await memory.delete_bank(dst, request_context=request_context, _expected_internal_id=str(owner))
        assert await _documents(memory, dst, request_context) == ["doc-1"]
        assert bytes(await storage.retrieve(key)) == b"partial"

        async with asyncpg.create_pool(pg0_db_url, min_size=1, max_size=1, init=pool._init) as single:
            with monkeypatch.context() as limits:
                limits.setattr(memory, "_pool", single)
                limits.setattr(backend, "_pool", single)
                await asyncio.wait_for(memory.execute_task({**crashed.task, "_retry_count": 1}), timeout=15)
        assert await _documents(memory, dst, request_context) == ["doc-1", "doc-2"]
        with pytest.raises(FileNotFoundError):
            await storage.retrieve(key)
    finally:
        await memory.delete_bank(src, request_context=request_context)
        await memory.delete_bank(dst, request_context=request_context)


@pytest.mark.asyncio
@pytest.mark.memory_backend_incompatible
async def test_retry_cleanup_leaves_replacement_files_after_the_delete_commit(memory, request_context, monkeypatch):
    src, dst = _bank("retry-src"), _bank("retry-dst")
    prefix = bank_storage_prefix(dst)
    old_key = f"{prefix}files/partial.txt"
    new_key = f"{prefix}files/replacement.txt"
    try:
        crashed = await _crash_a_restore(memory, monkeypatch, request_context, src, dst)
        await memory._file_storage.store(file_data=b"partial", key=old_key)
        real_drop = bank_utils.drop_bank_vector_indexes
        real_pool_getter = memory._file_storage._pool_getter
        delete_bank = memory.delete_bank

        def reject_second_file_connection():
            raise AssertionError("Restore cleanup must use its active transaction for file rows")

        async def create_replacement_after_commit(*args, **kwargs):
            patch.setattr(bank_utils, "drop_bank_vector_indexes", real_drop)
            memory._file_storage._pool_getter = real_pool_getter
            await memory.retain_async(
                bank_id=dst, content="Dave lives in Rome.", document_id="dave", request_context=request_context
            )
            await memory._file_storage.store(file_data=b"replacement", key=new_key)
            return await real_drop(*args, **kwargs)

        async def delete_without_nested_acquire(*args, **kwargs):
            if kwargs.get("_expected_internal_id") is None:
                return await delete_bank(*args, **kwargs)
            with monkeypatch.context() as patch:
                patch.setattr(memory._file_storage, "_pool_getter", reject_second_file_connection)
                return await delete_bank(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(bank_utils, "drop_bank_vector_indexes", create_replacement_after_commit)
            patch.setattr(memory, "delete_bank", delete_without_nested_acquire)
            await memory.execute_task({**crashed.task, "_retry_count": 1})
        assert await _documents(memory, dst, request_context) == ["dave"]
        assert bytes(await memory._file_storage.retrieve(new_key)) == b"replacement"
        with pytest.raises(FileNotFoundError):
            await memory._file_storage.retrieve(old_key)
    finally:
        await memory.delete_bank(src, request_context=request_context)
        await memory.delete_bank(dst, request_context=request_context)


@pytest.mark.asyncio
@pytest.mark.memory_backend_incompatible
async def test_a_marker_without_the_internal_id_cannot_authorize_deletion(memory, request_context, monkeypatch):
    """A public bank id alone does not prove ownership."""
    src = _bank("retry-src")
    dst = _bank("retry-dst")
    try:
        crashed = await _crash_a_restore(memory, monkeypatch, request_context, src, dst)
        archive, task = crashed.archive, crashed.task
        # Forge the marker an operation from before this change left behind: the API has no
        # way to write one, so it is set on the operation row directly.
        async with acquire_with_retry(await memory._get_backend()) as conn:
            await conn.execute(
                f"UPDATE {fq_table('async_operations')} SET result_metadata = $1::jsonb WHERE operation_id = $2",
                json.dumps({"restored_bank_id": dst}),
                uuid.UUID(task["operation_id"]),
            )

        with pytest.raises(ValueError, match="already exists"):
            await memory.import_bank_async(
                archive, request_context, target_bank_id=dst, operation_id=task["operation_id"]
            )
        assert await _documents(memory, dst, request_context) == ["doc-1"]
    finally:
        await memory.delete_bank(src, request_context=request_context)
        await memory.delete_bank(dst, request_context=request_context)


@pytest.mark.asyncio
async def test_restore_refusals_are_not_retried(memory, request_context):
    """A refusal reflects the target's state, which a rerun finds unchanged. The other two
    refusals are checked where their own tests raise them (test_bank_restore_race.py)."""
    src = _bank("refuse-src")
    try:
        await memory.retain_async(
            bank_id=src, content="Alice works at Google.", document_id="doc", request_context=request_context
        )
        async with acquire_with_retry(await memory._get_backend()) as conn:
            archive = await export_bank(conn, src)

        # The target exists (here: the source itself, restored under its own id).
        with pytest.raises(ValueError, match="already exists") as exists:
            await memory.import_bank_async(archive, request_context)
        assert _is_non_retryable_task_error(exists.value)

        # A transient failure is still retried.
        assert not _is_non_retryable_task_error(RuntimeError("worker died"))
    finally:
        await memory.delete_bank(src, request_context=request_context)
