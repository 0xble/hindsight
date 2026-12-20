"""Private reads retain the public result without retaining read diagnostics.

Drive the generated APIs shipped in the published Python client over real HTTP.
Public reflect calls on both sides prove diagnostics remain enabled and give
asynchronous writers an observable opportunity to finish. No engine access,
SQL, raw HTTP, disabled workers, or plausible-default LLM responses are used.
"""

from __future__ import annotations

import asyncio
import json
from time import monotonic

import pytest
from hindsight_client_api import ApiClient, Configuration
from hindsight_client_api.api.audit_api import AuditApi
from hindsight_client_api.api.documents_api import DocumentsApi
from hindsight_client_api.api.llm_traces_api import LLMTracesApi
from hindsight_client_api.api.memory_api import MemoryApi
from hindsight_client_api.api.monitoring_api import MonitoringApi
from hindsight_client_api.models.llm_request_entry import LLMRequestEntry
from hindsight_client_api.models.llm_request_list_response import LLMRequestListResponse
from hindsight_client_api.models.recall_request import RecallRequest
from hindsight_client_api.models.reflect_request import ReflectRequest
from hindsight_client_api.models.update_document_request import UpdateDocumentRequest

from hindsight_system_tests import reflect_loop
from hindsight_system_tests.payloads import consolidation, extracted, fact

pytestmark = pytest.mark.asyncio

FACT = "The fixture musician plays the bassoon."
ANSWER = "The fixture musician plays the bassoon."
RECALL_QUERY = "Which instrument does the fixture musician play?"
PRIVATE_QUERY = "private-read-story: which instrument does the fixture musician play?"
BEFORE_QUERY = "before-private-story: which instrument does the fixture musician play?"
AFTER_QUERY = "after-private-story: which instrument does the fixture musician play?"


async def _full_entries(api: LLMTracesApi, bank_id: str, traces: LLMRequestListResponse) -> list[LLMRequestEntry]:
    """Read every listed call in full: the list carries only a 2000-byte preview (#7563)."""
    return [await api.get_llm_request(bank_id, entry.id) for entry in traces.items]


async def _assert_no_private_query(api: LLMTracesApi, bank_id: str, traces: LLMRequestListResponse) -> None:
    for entry in await _full_entries(api, bank_id, traces):
        assert PRIVATE_QUERY not in entry.model_dump_json()


async def _stable_public_traces(
    api: LLMTracesApi, bank_id: str, query: str, expected_calls: int
) -> LLMRequestListResponse:
    """Wait until every public provider call and its released child spans have landed."""
    assert expected_calls > 0, "the provider must have received the public control"
    deadline = monotonic() + 20
    previous_total = None
    last_page = "no trace response"
    while monotonic() < deadline:
        traces = await api.list_llm_requests(bank_id=bank_id, operation="reflect", limit=500)
        last_page = traces.model_dump_json()
        assert traces.total == len(traces.items), "the isolated story must inspect every trace"
        full = await _full_entries(api, bank_id, traces)
        control = [entry for entry in full if query in json.dumps(entry.input)]
        assert len(control) <= expected_calls, "public tracing duplicated provider calls"
        assert all(entry.status == "success" for entry in control)
        # v1.2.0 tool turns are structured calls. Their completed `done` schema,
        # not removed provider-native tool_calls metadata, identifies the answer.
        finished = any(
            (entry.llm_info or {}).get("request", {}).get("response_schema") == "done"
            and json.loads(entry.output or "{}").get("answer") == ANSWER
            for entry in control
        )
        persisted_fact = any(FACT in json.dumps(entry.input) for entry in control)
        stable = previous_total == traces.total
        previous_total = traces.total
        if stable and len(control) == expected_calls and finished and persisted_fact:
            return traces
        await asyncio.sleep(0.05)
    pytest.fail(f"Public tracing did not persist all {expected_calls} provider calls. Last page: {last_page}")


async def test_private_reads_leave_no_read_history_and_public_writes_resume(
    client, llm, bank_id, settled, hindsight_server
):
    llm.on_step("extract_facts").returns(extracted(fact(FACT, who="fixture musician")))
    llm.on_step("consolidate").returns(consolidation())
    reflect_loop(llm, answer=ANSWER, query="fixture musician bassoon")
    await client.aretain(bank_id=bank_id, content=FACT)
    await settled(bank_id)
    await client.aupdate_bank_config(bank_id=bank_id, audit_log_enabled=True)

    async with ApiClient(Configuration(host=hindsight_server.url)) as transport:
        memory = MemoryApi(transport)
        audit = AuditApi(transport)
        traces_api = LLMTracesApi(transport)
        version = await MonitoringApi(transport).get_version()
        assert version.features.private_reads is True
        assert version.features.llm_trace is True

        public_recall = await client.arecall(bank_id=bank_id, query=RECALL_QUERY)
        assert [result.text for result in public_recall.results] == [FACT + " | Involving: fixture musician"]
        first = await client.areflect(bank_id=bank_id, query=BEFORE_QUERY)
        assert first.text == ANSWER
        await settled(bank_id)
        before_calls = sum(BEFORE_QUERY in call.all_text for call in llm.calls)
        before_traces = await _stable_public_traces(traces_api, bank_id, BEFORE_QUERY, before_calls)

        recalled = await memory.private_recall_memories_with_http_info(
            bank_id=bank_id, recall_request=RecallRequest(query=RECALL_QUERY)
        )
        assert recalled.status_code == 200
        recall_headers = {name.lower(): value for name, value in recalled.headers.items()}
        assert recall_headers["x-hindsight-private-read"] == "1"
        assert recall_headers["cache-control"] == "no-store"
        assert recalled.data is not None
        assert recalled.data.model_dump(exclude={"results"}) == public_recall.model_dump(exclude={"results"})
        assert len(recalled.data.results) == len(public_recall.results)
        for private, public in zip(recalled.data.results, public_recall.results, strict=True):
            assert private.model_dump(exclude={"scores": {"final"}}) == public.model_dump(exclude={"scores": {"final"}})
            assert private.scores.final == pytest.approx(public.scores.final, abs=1e-6)

        reflected = await memory.private_reflect_with_http_info(
            bank_id=bank_id, reflect_request=ReflectRequest(query=PRIVATE_QUERY)
        )
        assert reflected.status_code == 200
        reflect_headers = {name.lower(): value for name, value in reflected.headers.items()}
        assert reflect_headers["x-hindsight-private-read"] == "1"
        assert reflect_headers["cache-control"] == "no-store"
        assert reflected.data is not None
        assert reflected.data.model_dump() == first.model_dump()
        await settled(bank_id)
        during_private = await traces_api.list_llm_requests(bank_id=bank_id, operation="reflect", limit=500)
        assert during_private.total == len(during_private.items) == before_traces.total
        await _assert_no_private_query(traces_api, bank_id, during_private)

        last = await client.areflect(bank_id=bank_id, query=AFTER_QUERY)
        assert last.model_dump() == first.model_dump()
        await settled(bank_id)
        after_calls = sum(AFTER_QUERY in call.all_text for call in llm.calls)
        after_traces = await _stable_public_traces(traces_api, bank_id, AFTER_QUERY, after_calls)
        assert after_traces.total > before_traces.total
        await _assert_no_private_query(traces_api, bank_id, after_traces)
        reflect_audit = await audit.list_audit_logs(bank_id=bank_id, action="reflect", limit=500)
        assert reflect_audit.total == len(reflect_audit.items) == 2
        recall_audit = await audit.list_audit_logs(bank_id=bank_id, action="recall", limit=500)
        assert recall_audit.total == len(recall_audit.items) == 1


@pytest.mark.parametrize(
    "document_id",
    [
        "evil/private/recall",
        "evil/private/reflect",
        "v1/default/banks/other/private/recall",
        "v1/default/banks/other/private/reflect",
    ],
)
async def test_public_document_private_suffix_keeps_mutations_audited(
    client, llm, bank_id, settled, hindsight_server, document_id: str
) -> None:
    llm.on_step("extract_facts").returns(extracted(fact(FACT, who="fixture musician")))
    llm.on_step("consolidate").returns(consolidation())
    await client.aupdate_bank_config(bank_id=bank_id, audit_log_enabled=True)
    await client.aretain(bank_id=bank_id, content=FACT, document_id=document_id)
    await settled(bank_id)

    async with ApiClient(Configuration(host=hindsight_server.url)) as transport:
        documents = DocumentsApi(transport)
        audit = AuditApi(transport)
        updated = await documents.update_document_with_http_info(
            bank_id=bank_id,
            document_id=document_id,
            update_document_request=UpdateDocumentRequest(tags=["public-document"]),
        )
        assert updated.status_code == 200
        assert updated.data is not None and updated.data.success is True
        assert updated.headers is not None
        update_headers = {name.lower(): value for name, value in updated.headers.items()}
        assert "x-hindsight-private-read" not in update_headers
        assert update_headers.get("cache-control") != "no-store"

        deleted = await documents.delete_document_with_http_info(bank_id=bank_id, document_id=document_id)
        assert deleted.status_code == 200
        assert deleted.data is not None and deleted.data.success is True
        assert deleted.data.document_id == document_id
        assert deleted.data.memory_units_deleted == 1
        assert deleted.headers is not None
        delete_headers = {name.lower(): value for name, value in deleted.headers.items()}
        assert "x-hindsight-private-read" not in delete_headers
        assert delete_headers.get("cache-control") != "no-store"
        remaining = await documents.list_documents(bank_id=bank_id)
        assert remaining.total == len(remaining.items) == 0

        # Audit writes are asynchronous. Observe both through the published API,
        # not SQL, engine internals or a fixed delay that could miss a late write.
        deadline = monotonic() + 20
        while True:
            updates = await audit.list_audit_logs(bank_id=bank_id, action="update_document", limit=500)
            deletes = await audit.list_audit_logs(bank_id=bank_id, action="delete_document", limit=500)
            if updates.total and deletes.total:
                break
            assert monotonic() < deadline, "Public document mutations did not retain their audit records"
            await asyncio.sleep(0.05)
        assert updates.total == len(updates.items) == 1
        assert deletes.total == len(deletes.items) == 1
