"""Regression coverage for local consolidation prompt budgeting."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hindsight_api.engine.consolidation import consolidator


@pytest.mark.parametrize(
    "message",
    [
        "context_length_exceeded",
        "maximum context length is 128000 tokens",
        "input token limit exceeded",
    ],
)
def test_context_limit_errors_fail_fast(message: str):
    """An unchanged oversized prompt must go straight to adaptive splitting."""
    failure_class = consolidator._classify_batch_failure(RuntimeError(message))

    assert failure_class is consolidator._BatchFailureClass.FAIL_FAST


@pytest.mark.asyncio
async def test_oversized_consolidation_prompt_is_split_before_llm_call(monkeypatch):
    """A local budget failure must avoid retrying an identical provider request."""
    monkeypatch.setattr(consolidator, "build_consolidation_system_prompt", lambda **_: "system")
    monkeypatch.setattr(consolidator, "build_consolidation_input", lambda **_: "x" * 1000)
    llm = SimpleNamespace(call=AsyncMock())
    config = SimpleNamespace(
        consolidation_max_context_tokens=10,
        llm_output_language=None,
        observations_mission=None,
        llm_supports_max_items=False,
        consolidation_max_attempts=3,
        consolidation_llm_max_retries=3,
        llm_strict_schema_consolidation=False,
        consolidation_max_completion_tokens=None,
    )

    result = await consolidator._consolidate_batch_with_llm(
        llm_config=llm,
        memories=[{"id": "memory-1", "text": "fact"}],
        union_observations=[],
        union_source_facts={},
        config=config,
    )

    assert result.failed is True
    llm.call.assert_not_awaited()


@pytest.mark.asyncio
async def test_oversized_source_evidence_is_trimmed_and_consolidates():
    """#7627: an observation citing thousands of sources must not push a 1-fact prompt over budget.

    The language-integrity directive used to list ``<uuid>=en`` for every source id behind the
    recalled observations (~25 tokens each: 2,890 ids made a ~78k-token prompt against the 60k
    limit), so the fact was skipped locally and a retry reproduced the skip. The directive now
    carries a bounded sample plus a count, and the call goes through.
    """
    from hindsight_api.engine.response_models import LLMCallResult, MemoryFact, TokenUsage
    from hindsight_api.engine.token_encoding import count_tokens

    source_text = (
        "The operations team completed the important review findings and the low-cost hardening work "
        "through regression tests, then ran the focused and canonical validation suites successfully."
    )
    source_ids = [f"00000000-0000-4000-8000-{i:012d}" for i in range(2890)]
    observation = MemoryFact(
        id="obs-1",
        text="The operations team hardens work through regression tests.",
        fact_type="observation",
        source_fact_ids=source_ids,
    )
    llm = SimpleNamespace(
        call=AsyncMock(
            return_value=LLMCallResult(
                content=consolidator._ConsolidationBatchResponse(),
                usage=TokenUsage(),
            )
        ),
        _provider_impl=None,
    )
    config = SimpleNamespace(
        consolidation_max_context_tokens=60_000,
        llm_output_language=None,
        llm_language_integrity="retry",
        observations_mission=None,
        default_timezone=None,
        llm_supports_max_items=False,
        consolidation_max_attempts=1,
        consolidation_llm_max_retries=None,
        llm_strict_schema_consolidation=False,
        llm_temperature_consolidation=0.0,
        consolidation_max_completion_tokens=None,
    )
    memories = [{"id": "fact-1", "text": source_text}]

    result = await consolidator._consolidate_batch_with_llm(
        llm_config=llm,
        memories=memories,
        union_observations=[observation],
        union_source_facts={},
        config=config,
        original_source_text_by_id={sid: source_text for sid in [*source_ids, "fact-1"]},
    )

    assert result.failed is False
    llm.call.assert_awaited_once()
    messages = llm.call.await_args.kwargs["messages"]
    prompt_tokens = sum(count_tokens(m["content"]) for m in messages)
    assert prompt_tokens < config.consolidation_max_context_tokens
    # The directive survives, trimmed to a sample with the remainder counted.
    assert "LANGUAGE INTEGRITY" in messages[1]["content"]
    assert "more sources in the same language" in messages[1]["content"]
