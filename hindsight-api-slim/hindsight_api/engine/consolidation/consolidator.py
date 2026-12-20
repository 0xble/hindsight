"""Consolidation engine for automatic observation creation from memories.

The consolidation engine runs as a background job after retain operations complete.
It processes new memories and either:
- Creates new observations from novel facts
- Updates existing observations when new evidence supports/contradicts/refines them

Observations are stored in memory_units with fact_type='observation' and include:
- proof_count: Number of supporting memories
- source_memory_ids: Array of memory UUIDs that contribute to this observation
- history: JSONB tracking changes over time

NOTE: Observations are distinct from mental models (pinned reflections).
- Observations: auto-generated bottom-up by this engine from raw facts (memory_units table, fact_type='observation')
- Mental models: user-defined queries stored in the mental_models table, refreshed on demand via reflect
"""

import asyncio
import copy
import hashlib
import json
import logging
import math
import re
import time
import uuid
from collections import defaultdict, deque
from collections.abc import Callable, Iterable
from contextlib import AsyncExitStack
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone, tzinfo
from enum import StrEnum
from fnmatch import fnmatchcase
from itertools import combinations
from threading import Lock
from typing import TYPE_CHECKING, Annotated, Any, Awaitable, Callable, ClassVar, Literal, cast

import asyncpg
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, field_validator

from ...config import get_config
from ...extensions.operation_validator import (
    ConsolidationActionsContext,
    ReviewedConsolidationAction,
    resolve_reviews,
)
from ...metrics import get_metrics_collector
from ...operation_runs import timed_operation
from ...worker.stage import set_stage
from ..bank_life import assert_job_bank_alive
from ..chunk_ids import resolve_chunk_id_in
from ..db import DatabaseBackend
from ..db_utils import DEFAULT_BASE_DELAY, DEFAULT_MAX_DELAY, DEFAULT_MAX_RETRIES, _backoff_delay, acquire_with_retry
from ..document_history import (
    note_observation_written,
    note_observations_removed,
    observation_changes_tracked,
    record_consolidation_events,
    track_observation_changes,
)
from ..language_integrity import (
    GeneratedLanguageMismatch,
    GeneratedText,
    LanguageIntegrityError,
    LanguageIntegrityMode,
    build_retry_instruction,
    build_source_instruction,
    configured_mode,
    enforcement_failures,
    evaluate_language_integrity_safely,
    prepare_context_safely,
    record_outcome,
    should_check,
)
from ..llm_attempt_limit import CompletionAttemptLimitError, single_completion
from ..llm_interface import OutputTooLongError, PromptCachePrefix, ProviderRateLimitResetError
from ..llm_trace import (
    current_trace_context,
    record_created_memory_ids,
    record_source_memory_ids,
    reset_trace_context,
    set_trace_context,
    trace_context_of,
)
from ..llm_wrapper import sanitize_llm_output
from ..memories import FactRecord, StoredMemory, get_memories
from ..memories.base import MemoryTextSize

# Safe only while memory_engine imports consolidation inside functions, never at module level.
from ..memory_engine import _CONSOLIDATION_RETRY_BACKOFF_MAX_SECONDS
from ..remote_retry import is_transient_remote_error, status_code_of
from ..response_models import Budget
from ..retain import embedding_utils
from ..schema import fq_memory_store_table, fq_table
from ..stored_dates import bank_timezone, finite_utc
from ..structured_output import provider_json_schema, strict_json_schema
from ..token_encoding import count_tokens
from .detail_loss import Anchor, Evidence, dropped_merge_anchors, dropped_supported_anchors, without_temporal_suffix
from .prompts import (
    build_consolidation_input,
    build_consolidation_system_prompt,
)
from .triage import TriageResult, fact_sentence, triage_facts, triage_model

if TYPE_CHECKING:
    # The engine's connection abstraction, which is what every caller passes; the annotations
    # below named asyncpg's concrete type, which predates it.
    from ...extensions.operation_validator import OperationValidatorExtension
    from ...models import RequestContext
    from ..db.base import DatabaseConnection
    from ..memories.base import StoredMemory
    from ..memory_engine import MemoryEngine
    from ..response_models import ConsolidationStrategiesPreview, MemoryFact, RecallResult

logger = logging.getLogger(__name__)


async def _retry_deadlocked_apply(action: Callable[[], Awaitable[None]]) -> None:
    """Replay a complete consolidation apply transaction after a PG deadlock.

    The action owns its connection and transaction: a 40P01 rolls back before
    this function invokes it again. Do not retry arbitrary integrity failures.
    """
    for attempt in range(DEFAULT_MAX_RETRIES + 1):
        # DB writes can append trace IDs before commit. Isolate each attempt so a
        # rolled-back CREATE never appears as a produced memory in the operation trace.
        parent_trace = current_trace_context()
        attempt_trace = (
            replace(parent_trace, created_memory_ids=[], source_memory_ids=[]) if parent_trace is not None else None
        )
        token = set_trace_context(attempt_trace)
        try:
            # Publish history only after the complete apply transaction commits.
            with track_observation_changes(merge_on_success=True):
                await action()
            if parent_trace is not None and attempt_trace is not None:
                parent_trace.created_memory_ids.extend(attempt_trace.created_memory_ids)
                parent_trace.source_memory_ids.extend(attempt_trace.source_memory_ids)
            return
        except asyncpg.DeadlockDetectedError:
            if attempt == DEFAULT_MAX_RETRIES:
                raise
            delay = _backoff_delay(attempt, DEFAULT_BASE_DELAY, DEFAULT_MAX_DELAY)
            logger.warning("Consolidation apply deadlocked; retrying whole transaction in %.1fs", delay)
            await asyncio.sleep(delay)
        finally:
            reset_trace_context(token)


#: How many of one response's actions are prepared at once (see `_process_memory_batch`). Bounds the
#: embedder calls and, with semantic dedup on, the nearest-observation probes (each takes a pooled
#: connection) and their LLM verdicts one response puts in flight. The liveness preflight is one read
#: for the whole response, done before any action is prepared.
_PREPARE_CONCURRENCY = 8


async def _gather_or_cancel(coros: list[Any]) -> list[Any]:
    """``asyncio.gather`` that leaves no task running behind it.

    Plain ``asyncio.gather`` re-raises the first exception immediately but does
    NOT cancel its siblings — they keep running detached. In consolidation that
    is actively harmful: the failure propagates out of ``run_consolidation_job``
    to the worker, which marks the operation failed and re-queues it with a 5s
    base backoff, while the orphaned tag groups are still calling the LLM,
    stamping ``mark_consolidated`` and committing write-groups. The per-scope
    ``scope_locks`` are local to one dispatch, so nothing serialises an orphan
    against the retry, and the "batches within a group run serially" invariant
    that keeps two consolidators out of the same observation scope is broken
    exactly when it matters.

    So: cancel the outstanding tasks and await them before propagating. A
    cancelled batch's writes stay invisible (its witness row is never
    committed) and are resolved by the recovery sweep, which is the same state
    a crash would leave.

    Deliberately not ``asyncio.TaskGroup``: it wraps failures in an
    ``ExceptionGroup``, and the worker's ``_is_non_retryable_task_error`` does
    ``isinstance`` checks on the raised exception — a wrapped
    ``IntegrityConstraintViolationError`` would be misclassified as retryable
    and retried forever. This helper re-raises the original exception unchanged.
    """
    tasks = [asyncio.ensure_future(c) for c in coros]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for t in tasks:
            if not t.done():
                t.cancel()
        # Await the cancellations before propagating: returning while they are
        # still unwinding would reintroduce the very overlap this prevents.
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def _native_search_vector_update(config, param: str) -> str:
    """UPDATE fragment refreshing the backend's stored search vector, or ''.

    Native PostgreSQL uses ``tsvector`` and vchord uses ``bm25vector``; the
    direct-text backends need no inline assignment. ``to_tsvector`` and vchord's
    tokenizer are PostgreSQL-only. On Oracle ``search_vector``
    is a CLOB maintained by Oracle's own text index rather than an inline
    vector, so emit nothing there (mirrors the insert path, which gates
    ``search_vector`` on the PG-only ``pg_search_vector_expr``). Without this
    guard the PG expression reaches Oracle and fails with DPY-4010 (the
    ``::regconfig`` cast becomes an unbound ``:REGCONFIG`` placeholder).
    """
    from ..schema import _is_oracle  # noqa: PLC0415

    if _is_oracle():
        return ""
    if config.text_search_extension == "vchord":
        return f",\n            search_vector = tokenize(COALESCE({param}, ''), 'llmlingua2')::bm25_catalog.bm25vector"
    if config.text_search_extension != "native":
        return ""
    lang = config.text_search_extension_native_language
    return f",\n            search_vector = to_tsvector('{lang}'::regconfig, COALESCE({param}, ''))"


def _norm_obs_text(text: str) -> str:
    """Whitespace-normalised observation text for exact-duplicate matching.

    Collapses runs of whitespace only; case is preserved. The reconciliation guard
    drops a CREATE on the premise that an exact-text match loses no information — but
    case-folding would also drop a create differing only in case (e.g. "TLS" vs "tls"),
    which *does* lose information, so we match case-sensitively.
    """
    return " ".join((text or "").split()).strip()


# Python's str.split() treats Unicode whitespace (including C0 separators and
# NEL) as delimiters. PostgreSQL's \\s misses several of those. Enumerate the
# Python 3.11 whitespace set so the indexed SQL predicate has the same semantics.
_NORMALIZED_OBS_SQL = (
    "btrim(regexp_replace(text, "
    "E'[\\\\x09-\\\\x0d\\\\x1c-\\\\x20\\\\x85\\\\xa0\\\\x1680"
    "\\\\x2000-\\\\x200a\\\\x2028\\\\x2029\\\\x202f\\\\x205f\\\\x3000]+', ' ', 'g'))"
)


async def _fetch_exact_observation_candidates(
    conn: Any,
    bank_id: str,
    scope: tuple[str, ...],
    normalized_texts: list[str],
) -> list[Any]:
    """Fetch only in-scope observations matching prepared normalized CREATE texts.

    The SQL predicate indexes a fixed-size hash of the normalized text;
    fetched rows are confirmed against the original normalized values so even
    a hash collision cannot fold a different observation. Tags remains a
    separate GIN predicate to preserve the existing scope semantics.
    """
    if not normalized_texts:
        return []
    wanted = set(normalized_texts)
    hashes = list({hashlib.md5(value.encode("utf-8"), usedforsecurity=False).hexdigest() for value in wanted})
    rows = await conn.fetch(
        f"SELECT id, text FROM {_memory_table_for_dialect()('memory_units')} "
        "WHERE bank_id = $1 AND fact_type = 'observation' "
        "AND tags @> $2::varchar[] "
        f"AND md5({_NORMALIZED_OBS_SQL}) = ANY($3::text[])",
        bank_id,
        list(scope),
        hashes,
    )
    return [row for row in rows if _norm_obs_text(row["text"]) in wanted]


def _duplicate_create_target(
    create_text: str,
    shown_obs_by_text: "dict[str, MemoryFact]",
    update_texts: set[str],
) -> str | None:
    """Return a human label for what ``create_text`` duplicates, or None if novel.

    A CREATE is a duplicate when its normalised text matches an observation that was
    already shown to the LLM, or the text of an UPDATE issued in the same response
    (the model occasionally UPDATEs the twin to text X and also CREATEs X). Exact-text
    match permits folding the CREATE's sources into that target. Dropping only
    its row would lose any sources not already cited by the target.
    """
    norm = _norm_obs_text(create_text)
    matched = shown_obs_by_text.get(norm)
    if matched is not None:
        return f"shown observation {str(matched.id)[:8]}"
    if norm in update_texts:
        return "an UPDATE in this response"
    return None


# Top-K existing observations probed (by the new observation's own embedding) when
# semantic dedup is enabled. Small: we only need the nearest few candidates.
_DEDUP_TOP_K = 5


class _DedupDecision(BaseModel):
    """Focused 1-by-1 verdict for whether a new observation duplicates an existing one."""

    # Keys stay in alphabetical order, matching the prompt: Ollama's native path sorts schema
    # properties alphabetically (ollama/ollama#18717), and a prompt that shows another order
    # makes the model run on inside "text" (#6952).
    action: Literal["merge", "keep"] = "keep"
    reason: str = ""
    text: str = ""  # the synthesized merged observation (when action == "merge")

    @field_validator("action", mode="before")
    @classmethod
    def _normalize_action(cls, value: object) -> str:
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"merge", "keep"}:
                return normalized

        logger.warning("Invalid consolidation dedup action %r; defaulting to keep", value)
        return "keep"


def _dedup_decision_from_response(raw: Any) -> _DedupDecision:
    try:
        if isinstance(raw, _DedupDecision):
            return raw
        if isinstance(raw, str):
            return _DedupDecision.model_validate_json(raw)
        return _DedupDecision.model_validate(raw)
    except ValueError as exc:
        logger.warning("Invalid consolidation dedup response %r; defaulting to keep: %s", raw, exc)
        return _DedupDecision(action="keep", reason="invalid structured response")


_DEDUP_PROMPT = """You reconcile long-term memory observations. A NEW observation is about to be \
stored, and it is highly similar to an EXISTING one:

[NEW] {new}
[EXISTING] {existing}

Respond with ONLY one valid JSON object matching one of these shapes:

For duplicate facts:
{{"action": "merge", "reason": "...", "text": "..."}}

For distinct facts:
{{"action": "keep", "reason": "...", "text": ""}}

Do NOT use key=value lines, markdown fences, or any text outside the JSON object.

If they assert the SAME fact (wording aside), set "action" to "merge" and provide "text": a \
single observation that preserves EVERY detail from both. If they differ in ANY important detail \
— a number/quantity, a named entity or language, a negation, or a condition — set "action" to \
"keep" and "text" to an empty string."""


def _dedup_active(config: Any) -> bool:
    """Whether create/update semantic dedup runs for this consolidation.

    Enabled when the resolved threshold is < 1.0, EXCEPT on Oracle: the merge path uses
    Postgres-only SQL (``unnest``/``array_agg``, ``UPDATE ... FROM``), so on Oracle dedup is
    skipped — it behaves exactly as it did before this feature, regardless of the configured
    threshold. This is why the feature can ship enabled-by-default without breaking Oracle.
    """
    if config is None or config.consolidation_dedup_threshold >= 1.0:
        return False
    return get_config().database_backend != "oracle"


@dataclass(frozen=True)
class _TemporalBounds:
    """The temporal columns an observation inherits from the facts behind it.

    Merging two observations (or an observation and a fresh set of source facts) must widen
    these, never replace them: ``event_date``/``occurred_start`` keep the earliest known value
    and ``occurred_end``/``mentioned_at`` the latest, with a missing value on either side
    ignored. That is exactly the ``_aggregate_source_fields`` rule, and the Python mirror of the
    ``LEAST``/``GREATEST`` the SQL paths apply.

    The SQL spelling differs by reach, deliberately. The dedup folds only ever run on PostgreSQL
    (``_dedup_active`` disables dedup on Oracle) and use the plain
    ``LEAST(col, COALESCE(x, col))``, which is enough there because PostgreSQL ignores NULL
    arguments. ``_apply_update_action`` also runs on Oracle, where LEAST/GREATEST return NULL
    if any argument is NULL, so it wraps the whole expression in one more COALESCE — see the
    comment there.
    """

    event_date: "datetime | None" = None
    occurred_start: "datetime | None" = None
    occurred_end: "datetime | None" = None
    mentioned_at: "datetime | None" = None

    @classmethod
    def of(cls, row: "StoredMemory | _SourceAggregation") -> "_TemporalBounds":
        """The bounds carried by a stored memory or by an aggregation over source facts.

        Deliberately not a recall ``MemoryFact``: that model has no ``event_date`` at all and
        keeps the rest as ISO strings, so it has to be read field by field where it is used.
        """
        return cls(
            event_date=row.event_date,
            occurred_start=row.occurred_start,
            occurred_end=row.occurred_end,
            mentioned_at=row.mentioned_at,
        )

    def merged_with(self, other: "_TemporalBounds") -> "_TemporalBounds":
        return _TemporalBounds(
            event_date=_merge_min(self.event_date, other.event_date),
            occurred_start=_merge_min(self.occurred_start, other.occurred_start),
            occurred_end=_merge_max(self.occurred_end, other.occurred_end),
            mentioned_at=_merge_max(self.mentioned_at, other.mentioned_at),
        )


@dataclass
class _DedupOutcome:
    """Result of probing one observation against its in-scope neighbours.

    ``best_id`` is the nearest observation at/above the threshold (None if none),
    ``merged_text`` is the LLM-synthesized union text (set only when ``should_merge``).
    """

    best_id: str | None
    merged_text: str
    should_merge: bool
    # The twin's text at probe time. Guards the fold against a concurrent survivor
    # rewrite during the connection-free LLM window (set on the two non-None returns).
    best_text: str = ""


async def _dedup_probe(
    pool: DatabaseBackend,
    memory_engine: "MemoryEngine",
    bank_id: str,
    config: Any,
    anchor_text: str,
    anchor_emb_str: str | None,
    tags: list[str] | None,
    exclude_id: str | None,
) -> _DedupOutcome:
    """Find the current nearest in-scope observation without an LLM call."""
    from ..memories import get_memories

    threshold = config.consolidation_dedup_threshold
    if anchor_emb_str is None:
        embs = await embedding_utils.generate_embeddings_batch(memory_engine.embeddings, [anchor_text])
        if not embs:
            return _DedupOutcome(best_id=None, merged_text="", should_merge=False)
        anchor_emb_str = str(embs[0])
    if hasattr(pool, "acquire"):
        # Dedup reads only the dense arm over observations: no keyword, no graph, no temporal window.
        # The keyword arm would rank every matching observation just to be thrown away, which on
        # large banks costs seconds per probe (#7368).
        grouped = await get_memories().recall_unified(
            conn=pool,
            bank_id=bank_id,
            fact_types=["observation"],
            query_embedding=anchor_emb_str,
            query_text=anchor_text,
            limit=_DEDUP_TOP_K,
            tags=tags,
            # Exactly this scope, like _find_related_observations: another scope's near-twin is not this
            # one's to fold (#7546).
            tags_match="exact",
            enable_graph=False,
            temporal_window=None,
            enable_text_search=False,
        )
        candidates = grouped["observation"].semantic
    else:
        # Exact scope, as above: set equality, and the empty scope matches untagged rows only.
        tag_clause = (
            " AND tags @> $3::varchar[] AND tags <@ $3::varchar[]" if tags else " AND (tags IS NULL OR tags = '{}')"
        )
        params: list[Any] = [anchor_emb_str, bank_id]
        if tags:
            params.append(tags)
        candidates = await pool.fetch(
            f"""
            SELECT id, text, 1 - (embedding <=> $1::vector) AS similarity
            FROM {_memory_table_for_dialect()("memory_units")}
            WHERE bank_id = $2 AND fact_type = 'observation' AND embedding IS NOT NULL{tag_clause}
            ORDER BY embedding <=> $1::vector
            LIMIT {_DEDUP_TOP_K}
            """,
            *params,
        )
    best_id: str | None = None
    best_text = ""
    best_sim = threshold
    for result in candidates:
        result_id = str(result["id"] if isinstance(result, dict) or hasattr(result, "keys") else result.id)
        result_text = result["text"] if isinstance(result, dict) or hasattr(result, "keys") else result.text
        similarity = result["similarity"] if isinstance(result, dict) or hasattr(result, "keys") else result.similarity
        if exclude_id is not None and result_id == exclude_id:
            continue
        similarity = similarity or 0.0
        if similarity >= best_sim:
            best_id, best_text, best_sim = result_id, result_text, similarity
    if best_id is None:
        return _DedupOutcome(best_id=None, merged_text="", should_merge=False)
    return _DedupOutcome(best_id=best_id, merged_text=best_text, should_merge=True, best_text=best_text)


async def _dedup_adjudicate(
    pool: DatabaseBackend,
    memory_engine: "MemoryEngine",
    bank_id: str,
    config: Any,
    dedup_llm_config: Any,
    anchor_text: str,
    anchor_emb_str: str | None,
    tags: list[str] | None,
    exclude_id: str | None,
    *,
    anchor_source_ids: list[str] | None = None,
    detail_loss_budget: "_SchemaCorrectionBudget | None" = None,
) -> _DedupOutcome:
    """Probe one observation's embedding against in-scope observations and adjudicate a merge.

    Anchored on the observation text — the correct obs<->obs comparison, unlike consolidation
    recall which is anchored on the raw fact. Returns the nearest observation at/above
    ``consolidation_dedup_threshold`` and, when found, the LLM's focused 1-by-1 merge-or-keep
    verdict (scope ``consolidation_dedup``): the LLM reads both texts, so a word-level difference
    (number / negation / entity) is respected. ``exclude_id`` skips the anchor observation itself
    (used by the UPDATE path, where the anchor row already exists and would self-match at 1.0).
    ``anchor_emb_str`` reuses an already-computed embedding (the UPDATE path just embedded it);
    pass None to embed ``anchor_text`` here (the CREATE path).

    The embedder and the LLM both run with NO connection held; only the semantic+BM25 probe
    briefly borrows a short-lived connection.
    """
    probe = await _dedup_probe(
        pool,
        memory_engine,
        bank_id,
        config,
        anchor_text,
        anchor_emb_str,
        tags,
        exclude_id,
    )
    best_id = probe.best_id
    best_text = probe.best_text
    if best_id is None:
        return probe

    language_context = None
    language_mode = configured_mode(config)
    source_ids = set(anchor_source_ids or [])
    prompt = _DEDUP_PROMPT.format(new=anchor_text, existing=best_text)
    for attempt in range(2):
        dedup_call = await dedup_llm_config.call(
            messages=[{"role": "user", "content": prompt}],
            response_format=_DedupDecision,
            temperature=config.llm_temperature_consolidation,
            scope="consolidation_dedup",
            strict_schema=get_config().llm_strict_schema_consolidation,
        )
        decision = _dedup_decision_from_response(dedup_call.content)
        if decision.action != "merge":
            return _DedupOutcome(best_id=best_id, merged_text="", should_merge=False, best_text=best_text)
        merged_text = (sanitize_llm_output(decision.text) or "").strip() or best_text
        missing = dropped_merge_anchors(
            without_temporal_suffix(best_text), without_temporal_suffix(merged_text)
        ) + dropped_merge_anchors(without_temporal_suffix(anchor_text), without_temporal_suffix(merged_text))
        if missing:
            _record_detail_loss(detail_loss_budget, "dedup_blocked", len(missing), "dedup")
            return _DedupOutcome(best_id=best_id, merged_text="", should_merge=False, best_text=best_text)
        if language_context is None and should_check(config):
            # The nearest twin need not have appeared in the main consolidation recall.
            # Resolve its actual provenance (and the update anchor's prior provenance),
            # not either generated observation's language. Missing lineage stays unchecked.
            observation_ids = [best_id] + ([exclude_id] if exclude_id else [])
            async with acquire_with_retry(pool) as conn:
                observations = await get_memories().get_memories(
                    conn=conn, fq_table=fq_table, bank_id=bank_id, unit_ids=observation_ids
                )
            by_id = {observation.unit_id: observation for observation in observations}
            for observation_id in observation_ids:
                observation = by_id.get(observation_id)
                source_ids.update(
                    observation.source_memory_ids if observation and observation.source_memory_ids else [observation_id]
                )
            originals = await _resolve_original_source_texts(pool, bank_id, source_ids)
            if not anchor_source_ids:
                source_ids.add("missing-anchor-source")
            language_context = await prepare_context_safely(originals, stage="consolidation_dedup", mode=language_mode)
        if language_context is not None:
            evaluation = await evaluate_language_integrity_safely(
                language_context,
                [GeneratedText("dedup:text", merged_text, tuple(sorted(source_ids)))],
                stage="consolidation_dedup",
                mode=language_mode,
            )
            failures = enforcement_failures(evaluation, language_mode) if evaluation is not None else ()
            if failures:
                if language_mode is LanguageIntegrityMode.OBSERVE:
                    record_outcome(stage="consolidation_dedup", mode=language_mode, outcome="mismatch_observed")
                elif attempt == 0:
                    prompt += build_source_instruction(language_context, sorted(source_ids))
                    prompt += build_retry_instruction(failures)
                    record_outcome(stage="consolidation_dedup", mode=language_mode, outcome="mismatch_retry")
                    logger.warning(
                        "generated_language_mismatch stage=consolidation_dedup mode=%s retry=1 count=%s",
                        language_mode.value,
                        len(failures),
                    )
                    continue
                elif language_mode is LanguageIntegrityMode.REJECT:
                    record_outcome(stage="consolidation_dedup", mode=language_mode, outcome="mismatch_rejected")
                    raise GeneratedLanguageMismatch(failures)
                else:
                    record_outcome(stage="consolidation_dedup", mode=language_mode, outcome="mismatch_accepted")
        return _DedupOutcome(best_id=best_id, merged_text=merged_text, should_merge=True, best_text=best_text)
    raise AssertionError("dedup language retry exhausted without a decision")


async def _apply_dedup_create_fold(
    conn,
    memory_engine: "MemoryEngine",
    bank_id: str,
    config_or_outcome: Any,
    outcome_or_create_source_ids: _DedupOutcome | list[uuid.UUID],
    create_source_ids_or_bounds: list[uuid.UUID] | _TemporalBounds,
    source_bounds: _TemporalBounds | None = None,
) -> str | None:
    """Fold a CREATE the adjudicator called a duplicate into its existing twin.

    ``config`` was added after the helper's original test-facing signature. Accept both
    forms so older direct callers remain valid while production passes the text-search
    configuration needed by the native PostgreSQL fold.
    """
    if source_bounds is None:
        config = None
        outcome = config_or_outcome
        create_source_ids = outcome_or_create_source_ids
        source_bounds = create_source_ids_or_bounds
    else:
        config = config_or_outcome
        outcome = outcome_or_create_source_ids
        create_source_ids = create_source_ids_or_bounds

    assert isinstance(outcome, _DedupOutcome)
    assert isinstance(create_source_ids, list)
    assert isinstance(source_bounds, _TemporalBounds)

    if not outcome.should_merge or outcome.best_id is None:
        return None

    missing = dropped_merge_anchors(
        without_temporal_suffix(outcome.best_text), without_temporal_suffix(outcome.merged_text)
    )
    if missing:
        _record_detail_loss(None, "dedup_blocked", len(missing), "dedup_create_apply")
        return None

    # Fold the new source facts into the twin and persist the merged text. The SQL path keeps the
    # twin's existing embedding (the merged text is >= threshold similar, so it stays
    # representative and avoids a re-embed + a dialect-specific vector UPDATE).
    store = get_memories()
    # Re-check liveness inside the write transaction; CREATE performed the slow embed/LLM
    # work off-connection, so sources may have been deleted since the decision was made.
    live_source_ids = await _filter_live_source_memories(conn, bank_id, create_source_ids)
    if not live_source_ids:
        return None
    if not _memory_store_handles_tables(bank_id):
        # Older direct helper callers do not provide config; their fake store has no native
        # search-vector column, so the fold remains valid without an UPDATE clause.
        search_vector_clause = _native_search_vector_update(config, "$1") if config is not None else ""
        folded = await conn.fetchval(
            f"""
            UPDATE {_memory_table_for_dialect()("memory_units")}
            SET text = $1,
                source_memory_ids = (SELECT array_agg(DISTINCT e) FROM unnest(source_memory_ids || $2::uuid[]) e),
                proof_count = (SELECT count(DISTINCT e) FROM unnest(source_memory_ids || $2::uuid[]) e),
                event_date = LEAST(event_date, COALESCE($5, event_date)),
                occurred_start = LEAST(occurred_start, COALESCE($6, occurred_start)),
                occurred_end = GREATEST(occurred_end, COALESCE($7, occurred_end)),
                mentioned_at = GREATEST(mentioned_at, COALESCE($8, mentioned_at)),
                updated_at = now(){search_vector_clause}
            WHERE id = $3::uuid AND text = $4
            RETURNING id
            """,
            outcome.merged_text,
            live_source_ids,
            uuid.UUID(outcome.best_id),
            outcome.best_text,
            source_bounds.event_date,
            source_bounds.occurred_start,
            source_bounds.occurred_end,
            source_bounds.mentioned_at,
        )
        if folded is None:
            # The twin vanished (or was rewritten) during the connection-free LLM window.
            # Don't skip the CREATE: returning None lets the caller insert the observation
            # so nothing is lost.
            logger.debug(
                "[CONSOLIDATION] dedup-merge target %s vanished before fold; proceeding with CREATE",
                outcome.best_id[:8],
            )
            return None
    else:
        folded = await store.fold_sources_into_observation(
            conn=conn,
            fq_table=_memory_table_for_dialect(),
            bank_id=bank_id,
            observation_id=outcome.best_id,
            expected_text=outcome.best_text,
            merged_text=outcome.merged_text,
            source_memory_ids=live_source_ids,
            bounds=source_bounds,
            embeddings=memory_engine.embeddings,
        )
        if not folded:
            return None
    note_observation_written(outcome.best_id, [str(i) for i in live_source_ids], created=False)
    return outcome.best_id


async def _apply_dedup_update_fold(
    conn,
    memory_engine: "MemoryEngine",
    bank_id: str,
    config: Any,
    outcome: _DedupOutcome,
    updated_id: str,
    updated_text: str,
) -> bool:
    """Fold a just-rewritten observation into the twin the adjudicator matched it to.

    An UPDATE rewrites an observation's text and re-embeds it, so its vector can drift to
    within threshold of a DIFFERENT existing observation. The create-time guard never sees
    this (it only runs on CREATE), so without this the two persist as a near-duplicate pair —
    the measured residual-duplicate source. On "merge", fold the just-updated observation's
    sources into the twin, persist the merged text, and DELETE the updated row. Unlike the
    CREATE path the row already exists, so reconciliation is a fold-and-delete, not a skip.

    Like :func:`_apply_dedup_create_fold` this runs on the caller's connection inside the
    caller's transaction (#3876); ``outcome`` comes from the connection-free prepare phase.
    Returns True when the updated row was folded away.
    """
    if not outcome.should_merge or outcome.best_id is None:
        return False
    missing = dropped_merge_anchors(
        without_temporal_suffix(outcome.best_text), without_temporal_suffix(outcome.merged_text)
    ) + dropped_merge_anchors(without_temporal_suffix(updated_text), without_temporal_suffix(outcome.merged_text))
    if missing:
        _record_detail_loss(None, "dedup_blocked", len(missing), "dedup_update_apply")
        return False

    store = get_memories()
    if not _memory_store_handles_tables(bank_id):
        # Snapshot the updated row's sources with a PLAIN read (no FOR UPDATE). Lock order
        # must be sources-before-observation: _filter_live_source_memories below takes
        # FOR SHARE on the SOURCE rows first, then the fold UPDATE locks the observation
        # rows -- the same order as _apply_dedup_create_fold and the normal write paths
        # (_apply_create_observation / _apply_update_action). Locking the observation
        # here (FOR UPDATE) would invert that against the invalidation path and deadlock.
        updated_row = await conn.fetchrow(
            f"""
            SELECT source_memory_ids
            FROM {_memory_table_for_dialect()("memory_units")}
            WHERE id = $1::uuid AND text = $2
            """,
            uuid.UUID(updated_id),
            updated_text,
        )
        if updated_row is None:
            return False
        live_u_sources = await _filter_live_source_memories(conn, bank_id, list(updated_row["source_memory_ids"] or []))
        if not live_u_sources:
            return False
        # Oracle-safe search_vector clause (#3021): "" unless a native PG tsvector column.
        # RETURNING-gate on both rows' probe-time text so a survivor/updated rewrite during
        # the connection-free LLM window can't be clobbered or fold a stale row.
        search_vector_clause = _native_search_vector_update(config, "$1")
        folded = await conn.fetchval(
            f"""
            UPDATE {_memory_table_for_dialect()("memory_units")} t
            SET text = $1,
                source_memory_ids = (
                    SELECT array_agg(DISTINCT e) FROM unnest(t.source_memory_ids || $6::uuid[]) e
                ),
                proof_count = (
                    SELECT count(DISTINCT e) FROM unnest(t.source_memory_ids || $6::uuid[]) e
                ),
                event_date = LEAST(t.event_date, COALESCE(u.event_date, t.event_date)),
                occurred_start = LEAST(t.occurred_start, COALESCE(u.occurred_start, t.occurred_start)),
                occurred_end = GREATEST(t.occurred_end, COALESCE(u.occurred_end, t.occurred_end)),
                mentioned_at = GREATEST(t.mentioned_at, COALESCE(u.mentioned_at, t.mentioned_at)),
                updated_at = now(){search_vector_clause}
            FROM {_memory_table_for_dialect()("memory_units")} u
            WHERE t.id = $2::uuid AND u.id = $3::uuid AND t.text = $4 AND u.text = $5
            RETURNING t.id
            """,
            outcome.merged_text,
            uuid.UUID(outcome.best_id),
            uuid.UUID(updated_id),
            outcome.best_text,
            updated_text,
            live_u_sources,
        )
        if folded is None:
            # Twin or updated row vanished during the LLM window — keep the updated row
            # as a distinct observation instead of deleting it unfolded.
            return False
    else:
        folded = await store.fold_observation_into_twin(
            conn=conn,
            fq_table=_memory_table_for_dialect(),
            bank_id=bank_id,
            observation_id=updated_id,
            observation_text=updated_text,
            twin_id=outcome.best_id,
            twin_text=outcome.best_text,
            merged_text=outcome.merged_text,
            embeddings=memory_engine.embeddings,
        )
        if not folded:
            return False
    await _execute_delete_action(conn, bank_id, updated_id)
    logger.info(
        "[CONSOLIDATION] dedup-merged updated observation %s into %s (cosine>=%.2f)",
        updated_id[:8],
        outcome.best_id[:8],
        config.consolidation_dedup_threshold,
    )
    return True


@dataclass
class _BatchDeltas:
    """Per-LLM-batch deltas, merged into the job's running stats after dispatch.

    Returned by value rather than mutated into the outer ``stats`` /
    ``consolidated_tags`` so parallel batches cannot race on those shared
    structures (the merge happens once, serially, after dispatch completes).
    """

    stats: dict[str, int]
    tags: set[str]
    cancelled: bool
    pending_ids: set[str] = field(default_factory=set)


def _parse_observation_scopes(memory: dict[str, Any]) -> Any:
    """Parse the per-memory ``observation_scopes`` value.

    The value arrives already decoded when read through the memories store (its
    reader coerces the JSONB column) or as raw JSON text from a driver without a
    JSONB codec. A scalar mode such as ``"per_tag"`` decodes to a bare string that
    is not itself valid JSON, so a blind ``json.loads`` would raise on it — try to
    parse, but treat an unparseable string as an already-decoded scalar.
    """
    raw = memory.get("observation_scopes")
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return raw


def _expand_scope_globs(scopes: list[list[str]], tags: list[str]) -> list[list[str]]:
    """Resolve tag globs (``topic:*``) in an explicit scope list against a memory's tags (#5666).

    A glob is replaced by every tag of the memory it matches (``fnmatchcase``, the same
    matching consolidation strategies use for their ``company:*`` patterns), so
    ``[["topic:*", "user:*"]]`` scopes a memory by its own topic and user tags while
    ignoring the rest (``session:``, ``source:`` ...). That is what lets a client — or the
    bank's ``default_observation_scopes`` — name a scope whose values only the server
    knows, e.g. ``topic:`` tags added from entity labels during retain.

    Only ``*`` marks a glob: ``?`` and ``[`` are common enough in literal tags that
    treating them as metacharacters would silently change existing explicit scopes.

    A scope whose globs all matched nothing is dropped rather than kept empty — an
    empty scope is the untagged, bank-wide one, and a memory the pattern missed must
    not silently become visible to everyone. A scope written empty on purpose
    (``[[]]``) has no globs and is kept. When every scope drops, the result is ``[]``,
    which the callers treat as the combined pass over the memory's own tags.
    """
    resolved: list[list[str]] = []
    for scope in scopes:
        if not any("*" in entry for entry in scope):
            resolved.append(scope)
            continue
        expanded = sorted(
            {entry for entry in scope if "*" not in entry}
            | {t for entry in scope if "*" in entry for t in tags if fnmatchcase(t, entry)}
        )
        if expanded:
            resolved.append(expanded)
    return resolved


def _resolve_obs_tags_list(memory: dict[str, Any]) -> list[list[str]] | None:
    """Resolve a memory's ``observation_scopes`` spec into concrete scope tags.

    Returns ``None`` for the default ``combined``-mode single pass (caller uses
    the memory's own tags). Returns a list[list[str]] when the memory requested
    multi-pass scoping (``per_tag``, ``all_combinations``, ``shared``, or an
    explicit list).

    ``shared`` resolves to ``[[]]`` — a single pass over the empty (untagged)
    scope. The created observation carries no tags and recall/dedup match the
    untagged scope exactly, so every memory consolidates into one shared observation
    regardless of its own tags. Use it to deduplicate across volatile per-call
    provenance tags (e.g. per-session ids) without dropping those tags from the
    source facts.
    """
    parsed = _parse_observation_scopes(memory)
    tags = list(memory.get("tags") or [])

    if parsed == "per_tag":
        return [[t] for t in tags] if tags else None
    if parsed == "all_combinations":
        if not tags:
            return None
        return [list(c) for r in range(1, len(tags) + 1) for c in combinations(tags, r)]
    if parsed == "shared":
        return [[]]
    if parsed == "combined" or parsed is None:
        return None
    return _expand_scope_globs(parsed, tags)  # explicit list[list[str]]


def _resolve_write_scopes(memory: dict[str, Any]) -> list[frozenset[str]]:
    """Return the observation scopes a memory will write to, as frozensets.

    Used by the parallel dispatcher to acquire one lock per scope before
    processing a tag group, so that two groups whose write-scope sets overlap
    serialise on the overlapping scopes rather than racing on the same
    observation row. The mapping mirrors ``_resolve_obs_tags_list`` exactly:

    - ``combined`` / ``None``    -> ``[frozenset(memory.tags)]``
    - ``per_tag``                -> ``[frozenset({t}) for t in memory.tags]``
    - ``all_combinations``       -> one frozenset per nonempty subset of tags
    - ``shared``                 -> ``[frozenset()]`` (the single untagged scope)
    - explicit ``list[list[str]]`` -> one frozenset per declared scope

    Empty-tag memories collapse to a single ``frozenset()`` in all modes so they
    still take exactly one lock and serialise against other untagged work.
    """
    parsed = _parse_observation_scopes(memory)
    tags = list(memory.get("tags") or [])

    if parsed == "per_tag":
        return [frozenset([t]) for t in tags] if tags else [frozenset()]
    if parsed == "all_combinations":
        if not tags:
            return [frozenset()]
        return [frozenset(c) for r in range(1, len(tags) + 1) for c in combinations(tags, r)]
    if parsed == "shared":
        return [frozenset()]
    if parsed == "combined" or parsed is None:
        return [frozenset(tags)]
    # Explicit list[list[str]]. An *empty* list resolves to no passes at all, and
    # the pass loop (``if obs_tags_list:``) then falls back to the combined
    # single pass over the memory's own tags — so report that scope here too,
    # or the group takes no lock for the scope it actually writes. Globs resolve
    # the same way the pass loop resolves them, including scopes they drop.
    return [frozenset(s) for s in _expand_scope_globs(parsed, tags)] or [frozenset(tags)]


def write_scopes_changed(
    old_tags: list[str] | None, old_scopes: Any, new_tags: list[str] | None, new_scopes: Any
) -> bool:
    """Whether relabelling a memory moves it to a different set of observation scopes.

    Its observations need rebuilding only then: under ``shared`` or an explicit scope list
    the tags take no part in where observations go, so a tag change alone moves nothing
    (#5593). Compares the exact scopes :func:`_resolve_write_scopes` resolves before and
    after, so this and the consolidator can never disagree — a mode change that resolves to
    the same scopes (``combined`` over ``[a]`` -> ``[["a"]]``) rebuilds nothing either.
    """
    return set(_resolve_write_scopes({"tags": old_tags, "observation_scopes": old_scopes})) != set(
        _resolve_write_scopes({"tags": new_tags, "observation_scopes": new_scopes})
    )


def _batch_scope_signature(memory: dict[str, Any]) -> tuple[tuple[str, ...], ...]:
    """The exact set of observation scopes consolidating this memory will write.

    Derived from the pass loop rather than from the grouping key, so it can be
    used to *check* the key: a truthy ``_resolve_obs_tags_list`` yields one pass
    per resolved scope (each written with that ``obs_tags_override``), and a
    falsy one — ``None`` from ``combined``, or a degenerate empty explicit list —
    yields the single combined pass whose tags come from the memory's own tag set.

    Two memories may share an LLM call only if their signatures are equal, because
    the batch resolves its scope once from ``sub_batch[0]`` and applies it to all.
    """
    obs_tags_list = _resolve_obs_tags_list(memory)
    if not obs_tags_list:
        return (tuple(sorted(memory.get("tags") or [])),)
    return tuple(sorted(tuple(sorted(scope)) for scope in obs_tags_list))


def _consolidation_batch_key(memory: dict[str, Any]) -> tuple[str, ...]:
    """Return the key that decides which memories may share an LLM batch.

    The real security requirement is "memories targeting different observation
    scopes must never share an LLM call" — every branch below keys on the
    memory's *resolved* scope(s), never on raw tags, so two memories with the
    same native tags but different ``observation_scopes`` modes can never
    collide into the same group:

    - default ``combined`` (``resolved is None``), and the degenerate empty
      resolution (an explicit ``[]``, which the pass loop below treats as
      combined because ``if obs_tags_list:`` is falsy): the memory's target
      scope *is* its own tag set, so it keys on those tags.
    - a single alternate scope (``shared``, an explicit one-scope list, or
      ``per_tag`` with exactly one tag): keys on that resolved scope instead,
      so it batches with any other memory naming the identical scope
      regardless of native tags — that is the whole point of requesting it.
    - fan-out to *multiple* scopes (``per_tag`` with more than one tag,
      ``all_combinations``, or a multi-scope explicit list): writes several
      observations from one LLM call, so it keys on the full resolved
      scope-list, not native tags — two fan-out memories only share a batch
      when every one of their target scopes matches exactly. A distinct
      leading marker per branch keeps e.g. a ``combined`` memory tagged
      ``["a","b"]`` out of the same key as a ``per_tag`` memory tagged
      ``["a","b"]``, even though both would otherwise sort to ``("a","b")``.
    """
    resolved = _resolve_obs_tags_list(memory)
    if not resolved:
        # ``None`` (combined) and ``[]`` (an explicit empty scope list) both fall
        # through to the combined pass downstream — ``if obs_tags_list:`` is
        # falsy for each — so they must key the same way. Testing ``is None``
        # alone sent ``[]`` down the fan-out branch, where every such memory
        # keyed to the tag-free ``("fanout",)`` and pooled with memories of
        # unrelated tags; ``obs_tags_override`` then being ``None``, the whole
        # group took ``memories[0]``'s tags and leaked across scopes.
        return ("combined", *sorted(memory.get("tags") or []))
    if len(resolved) == 1:
        return ("scope", *sorted(resolved[0]))
    return ("fanout", *sorted("\x1f".join(sorted(scope)) for scope in resolved))


def _scope_sort_key(scope: frozenset[str]) -> tuple[str, ...]:
    """Total ordering on scope frozensets for deadlock-free lock acquisition."""
    return tuple(sorted(scope))


def _memory_table_for_dialect() -> Callable[[str], str]:
    """Return the memories store's table resolver for SQL-backed paths."""
    return fq_memory_store_table


def _memory_store_handles_tables(bank_id: str) -> bool:
    """Whether memory-table operations route through the store API.

    External stores own their rows; Oracle's SQL store owns its dialect-specific
    statements. This routing decision is not storage ownership: Oracle source
    liveness and drift checks still require locks on the caller's SQL connection.
    """
    return get_memories().store_owned_for(bank_id) or get_config().database_backend == "oracle"


async def _filter_live_source_memories(
    conn: "DatabaseConnection",
    bank_id: str,
    source_memory_ids: list[uuid.UUID],
) -> list[uuid.UUID]:
    """Return only the source memory ids that still exist in the bank.

    The SQL store takes a ``FOR SHARE`` lock on the surviving rows so a concurrent
    delete can't remove one between this check and the observation write that
    follows — without it, a source deleted in that window would leave an orphan
    observation until the next sweep, because the delete path's stale-observation
    sweep only catches observations that already exist when it runs. (Oracle has no
    ``FOR SHARE``; the SQL rewriter promotes it to ``FOR UPDATE`` — more
    conservative, still correct.) A store that keeps memories outside SQL has its
    own concurrency model, so it answers with an unlocked existence check.
    """
    if not source_memory_ids:
        return []
    store = get_memories()
    if not _memory_store_handles_tables(bank_id):
        rows = await conn.fetch(
            f"SELECT id FROM {_memory_table_for_dialect()('memory_units')} WHERE id = ANY($1::uuid[]) AND bank_id = $2 ORDER BY id FOR SHARE",
            source_memory_ids,
            bank_id,
        )
        live = {str(r["id"]) for r in rows}
    else:
        # Reuse each store's concurrency boundary on the apply connection:
        # Oracle takes SQL row locks; external stores own their implementation.
        live = await store.lock_live_memory_ids(
            conn=conn, fq_table=fq_table, bank_id=bank_id, unit_ids=source_memory_ids
        )
    return [mid for mid in source_memory_ids if str(mid) in live]


async def _sources_changed_since_read(
    conn: "DatabaseConnection",
    bank_id: str,
    memories: list[dict[str, Any]],
) -> list[str]:
    """Ids of the batch's source facts edited since the batch read them (#4831).

    The LLM decided on the facts as they were read; a fact edited meanwhile (a retag,
    a curation) was already requeued by that edit, and its observations dropped. Writing
    this response would rebuild them from the stale copy — under the old tags — and the
    ``consolidated_at`` stamp would then undo the requeue. ``updated_at`` is the signal:
    every edit stamps it and consolidation's own bookkeeping never does (META_UPDATED_AT).

    Takes ``FOR SHARE`` on the rows, so an edit cannot land between this check and the
    writes in the same transaction. A deleted fact is not "changed" — the per-action
    liveness checks handle that. A store that keeps memories outside SQL reports no
    ``updated_at`` on its reads, so it is not checked.
    """
    read_at: dict[str, datetime] = {str(m["id"]): m["updated_at"] for m in memories if m.get("updated_at") is not None}
    if not read_at or get_memories().store_owned_for(bank_id):
        return []
    if _memory_store_handles_tables(bank_id):
        # Dialect routing does not imply external storage ownership. SQL-owned
        # Oracle must compare and lock sources on this same apply connection.
        return await get_memories().memories_changed_since(
            conn=conn, fq_table=fq_table, bank_id=bank_id, read_at=read_at
        )
    rows = await conn.fetch(
        f"SELECT id, updated_at FROM {_memory_table_for_dialect()('memory_units')} "
        "WHERE id = ANY($1::uuid[]) AND bank_id = $2 ORDER BY id FOR SHARE",
        [uuid.UUID(mid) for mid in read_at],
        bank_id,
    )
    return [str(r["id"]) for r in rows if r["updated_at"] != read_at[str(r["id"])]]


async def _live_source_ids(pool: DatabaseBackend, bank_id: str, unit_ids: list[Any]) -> set[str]:
    """Which of ``unit_ids`` still exist, as strings — the preflight before embedding.

    One read for a whole set, so a response's actions are checked together rather than one read
    each. It only decides whether the (slow) embed is worth spending: the authoritative,
    FOR SHARE liveness check still runs inside the write transaction, after the write set is
    locked in order. So this reads without row locks: a multi-row ``FOR SHARE`` takes them one
    at a time, outside the #5433 lock order, and deadlocked against a retain relabelling the
    same document (#7018).
    """
    if not unit_ids:
        return set()
    async with acquire_with_retry(pool) as conn:
        # Lock-free read (#7018). The ordered, dialect-aware FOR SHARE check
        # (_filter_live_source_memories) still decides liveness inside the apply
        # transaction, so this preflight is advisory and cannot take locks out of order.
        live = await get_memories().live_memory_ids(conn=conn, fq_table=fq_table, bank_id=bank_id, unit_ids=unit_ids)
    return {str(u) for u in live}


async def _resolve_original_source_texts(
    pool: DatabaseBackend,
    bank_id: str,
    source_ids: set[str],
) -> dict[str, str]:
    """Read source chunks for language validation without treating extracted facts as originals.

    The addressed memory read is bank-scoped before its chunk reference is used. SQL
    chunks are globally keyed; store-owned chunks are reached through the store's
    bank-scoped interface. A missing memory, chunk, or chunk body deliberately stays
    absent: language integrity must abstain rather than infer authority from fact text.
    """
    if not source_ids:
        return {}

    store = get_memories()
    source_id_list = list(source_ids)
    if store.store_owned_for(bank_id):
        source_memories = await store.get_memories(
            conn=None,
            fq_table=fq_table,
            bank_id=bank_id,
            unit_ids=source_id_list,
        )
    else:
        async with acquire_with_retry(pool) as conn:
            source_memories = await store.get_memories(
                conn=conn,
                fq_table=fq_table,
                bank_id=bank_id,
                unit_ids=source_id_list,
            )

    refs_by_id: dict[str, tuple[str, int]] = {}
    for memory in source_memories:
        ref = resolve_chunk_id_in(memory.chunk_id or "", bank_id)
        if ref is not None:
            refs_by_id[memory.unit_id] = (ref.document_id, ref.chunk_index)
    if not refs_by_id:
        return {}

    ordered_ids = list(refs_by_id)
    refs = [refs_by_id[source_id] for source_id in ordered_ids]
    if store.store_owned_for(bank_id):
        try:
            chunk_texts = await store.get_chunk_texts(bank_id=bank_id, refs=refs)
        except NotImplementedError:
            # A store that cannot address its original chunk bodies cannot safely
            # substitute extracted fact text. Returning no authority lets the
            # language-integrity policy explicitly abstain or reject.
            logger.warning("Consolidation language validation abstained: store cannot read original chunks")
            return {}
    else:
        chunk_id_by_source_id = {
            memory.unit_id: memory.chunk_id
            for memory in source_memories
            if memory.unit_id in refs_by_id and memory.chunk_id
        }
        async with acquire_with_retry(pool) as conn:
            rows = await conn.fetch(
                f"SELECT chunk_id, chunk_text FROM {_memory_table_for_dialect()('chunks')} "
                "WHERE bank_id = $1 AND chunk_id = ANY($2::text[])",
                bank_id,
                list(chunk_id_by_source_id.values()),
            )
        text_by_chunk_id = {str(row["chunk_id"]): row["chunk_text"] for row in rows}
        chunk_texts = [text_by_chunk_id.get(chunk_id_by_source_id[source_id]) for source_id in ordered_ids]

    return {source_id: chunk_text for source_id, chunk_text in zip(ordered_ids, chunk_texts) if chunk_text is not None}


def _unique_source_ids(v: str | list[str]) -> list[str]:
    """Drop repeated ids, keeping order. A looping model can repeat one id thousands of
    times, and every copy would be stored and re-sent to the next prompt (#4799)."""
    if isinstance(v, str):
        return [v]
    return list(dict.fromkeys(v))


def _advertise_required(*fields: str) -> Callable[[dict[str, Any]], None]:
    """A ``json_schema_extra`` that lists ``fields`` as required while validation keeps their
    defaults. A grammar-constrained model skips optional fields: flash-lite left most update
    reasons empty (#5938). A provider that ignores the hint, or a response without them, still
    validates."""

    def extra(schema: dict[str, Any]) -> None:
        schema["required"] = list(dict.fromkeys([*schema.get("required", []), *fields]))

    return extra


class _CreateAction(BaseModel):
    # Internal fail-safe marker: not emitted in the model schema or accepted from it.
    _preserve_separate: bool = PrivateAttr(default=False)
    text: str
    source_fact_ids: list[str]  # memory UUIDs of the new facts behind it
    # What the entry said the fact is about. Diagnostic only — surfaced in the consolidation
    # trace to explain duplicate creates.
    reason: str = ""

    @field_validator("text", mode="before")
    @classmethod
    def sanitize_text(cls, v: str) -> str:
        return sanitize_llm_output(v) or ""

    @field_validator("source_fact_ids", mode="before")
    @classmethod
    def ensure_list(cls, v: str | list[str]) -> list[str]:
        return _unique_source_ids(v)


class _UpdateAction(BaseModel):
    """A rewrite of an existing observation, built by :meth:`_FactBatchResponse.to_actions`."""

    observation_id: str  # UUID of the existing observation to update
    reason: str = ""  # the verdict that produced it (diagnostic only)
    text: str
    source_fact_ids: list[str]  # memory UUIDs of the new facts behind it

    @field_validator("text", mode="before")
    @classmethod
    def sanitize_text(cls, v: str) -> str:
        return sanitize_llm_output(v) or ""

    @field_validator("source_fact_ids", mode="before")
    @classmethod
    def ensure_list(cls, v: str | list[str]) -> list[str]:
        return _unique_source_ids(v)


class _DeleteAction(BaseModel):
    """One DELETE from an LLM response.

    ``observation_id`` stays required — a delete naming no target has no defensible
    fallback, and guessing one would remove the wrong observation. But rejecting the
    entry rejects the ENTIRE ``_FactBatchResponse``, taking the batch's
    perfectly good creates and updates with it (#4152), so a near-miss is worth
    absorbing rather than paying a bisected re-run for: models that copy the
    observation's own field name emit ``id``, which is unambiguous here because a
    delete entry has exactly one identifier. ``populate_by_name`` keeps the
    canonical name working for in-process construction, and the generated JSON
    schema still advertises ``observation_id`` alone (pydantic emits the first
    of the ``AliasChoices``), so what a grammar-constrained provider is told to
    emit does not change — this only widens what a free-form one gets away with.
    """

    model_config = ConfigDict(populate_by_name=True)

    observation_id: str = Field(validation_alias=AliasChoices("observation_id", "id"))
    # The observation that now carries this one's content, when the delete merges it into
    # another: its evidence moves there. A delete without it retires a belief.
    merged_into: str | None = None
    reason: str = ""  # LLM's one-sentence justification (diagnostic only)


@dataclass
class _PreparedDelete:
    observation_id: str
    #: The delete is a merge: its evidence must move, not vanish.
    is_merge: bool
    #: Merge target, already checked against the recall pool. None for a plain delete, or for
    #: a merge whose target the model could not name (an observation it creates in the same
    #: response has no id yet): that evidence is re-queued instead.
    merged_into: str | None


@dataclass
class _MergedAway:
    gone: StoredMemory
    target_id: str | None


class _SkipAction(BaseModel):
    """A new fact the model judged chatter (``kind: "momentary"``).

    Naming it tells a judgement apart from an oversight: a fact the response neither cites nor
    skips was forgotten and is asked again, a skipped one is settled. Without it every
    unaddressed fact looked forgotten, and asking chatter again alone got it stored.
    """

    fact_id: str


class _ConsolidationBatchResponse(BaseModel):
    _detail_correction_used: bool = PrivateAttr(default=False)
    creates: list[_CreateAction] = []
    updates: list[_UpdateAction] = []
    deletes: list[_DeleteAction] = []
    skips: list[_SkipAction] = []


class _InvalidConsolidationReferences(ValueError):
    """The model named an action reference unavailable to this batch."""


class _StaleConsolidationReference(RuntimeError):
    """Prepared action state changed while a lane batch waited to apply."""


@dataclass
class _ReferenceFilterResult:
    """A response with every unpersistable action removed, plus what was removed."""

    response: _ConsolidationBatchResponse
    #: Rule name -> number of actions dropped for it.
    dropped: dict[str, int] = field(default_factory=dict)
    #: Facts with no valid CREATE/UPDATE after filtering. They remain pending
    #: rather than being stamped alongside the valid sibling actions.
    pending_fact_ids: set[str] = field(default_factory=set)
    #: A response that lost any action and still deletes something. A delete is
    #: often half of a replace (UPDATE or CREATE the merged text, DELETE the old),
    #: so keeping it after its partner was dropped could erase knowledge.
    unsafe_delete: bool = False
    #: A dropped action citing only invented IDs cannot be attributed to a batch
    #: fact, so we cannot prove which memory should remain pending. Sourceless
    #: actions are simply dropped as before; they cite no invented fact.
    unknown_only_sources: bool = False

    @property
    def must_reject(self) -> bool:
        # No durable action or genuine skip settled any fact: splitting is the
        # bounded path to a valid leaf reply or consolidation_failed_at.
        return (
            self.unsafe_delete
            or self.unknown_only_sources
            or (bool(self.dropped) and not (self.response.creates or self.response.updates or self.response.skips))
        )


def _update_recalled_for_sources(
    observation_id: str,
    source_ids: Iterable[object],
    topology: dict[str, set[str]],
) -> bool:
    """True when this observation was recalled for at least one cited source.

    Pooled sibling recall is not enough. The reference filter and write
    preparation both use this predicate so a merge cannot relax only one side.
    """
    return any(str(observation_id) in topology.get(str(source_id), set()) for source_id in source_ids)


def _filter_unpersistable_references(
    response: _ConsolidationBatchResponse,
    *,
    memories: list[dict[str, Any]],
    union_observations: list["MemoryFact"],
    per_fact_observation_ids: dict[str, set[str]] | None = None,
) -> _ReferenceFilterResult:
    """Drop whole actions whose references cannot be persisted as shown.

    CREATE/UPDATE source ids must be facts in this batch, and UPDATE/DELETE targets
    must be observations actually recalled for it. An UPDATE's target must be in
    the recall set for at least one fact it cites, exactly mirroring write
    preparation.

    An invalid action is removed as a unit, never trimmed to its valid citations:
    trimming would let language validation authorize text using evidence that never
    reaches the stored observation. Valid sibling actions are kept, because every
    source they cite is persisted exactly as validated. Batch facts that only
    dropped actions cited are retried by the caller's bounded sub-batch loop
    after valid siblings commit. Unknown-only citations, DELETE target failures, and
    filtered replies after a correction attempt still reject the whole response.
    """
    valid_fact_ids = {str(memory["id"]) for memory in memories}
    valid_observation_ids = {str(observation.id) for observation in union_observations}
    topology = per_fact_observation_ids or {fact_id: valid_observation_ids for fact_id in valid_fact_ids}
    dropped: dict[str, int] = {}
    kept_sources: set[str] = set()
    unknown_only_sources = False

    def _drop(rule: str, source_ids: list[str] | None) -> None:
        nonlocal unknown_only_sources
        dropped[rule] = dropped.get(rule, 0) + 1
        known_sources = {str(fid) for fid in (source_ids or []) if str(fid) in valid_fact_ids}
        if source_ids and not known_sources:
            unknown_only_sources = True

    creates = []
    for action in response.creates:
        if not action.source_fact_ids:
            _drop("create_without_sources", action.source_fact_ids)
        elif not set(action.source_fact_ids).issubset(valid_fact_ids):
            _drop("create_cites_fact_outside_batch", action.source_fact_ids)
        else:
            creates.append(action)
            kept_sources.update(str(fid) for fid in action.source_fact_ids)

    updates = []
    for action in response.updates:
        if action.observation_id not in valid_observation_ids:
            _drop("update_target_not_recalled_for_batch", action.source_fact_ids)
        elif not action.source_fact_ids:
            _drop("update_without_sources", action.source_fact_ids)
        elif not set(action.source_fact_ids).issubset(valid_fact_ids):
            _drop("update_cites_fact_outside_batch", action.source_fact_ids)
        elif not _update_recalled_for_sources(action.observation_id, action.source_fact_ids, topology):
            _drop("update_target_not_recalled_for_sources", action.source_fact_ids)
        else:
            updates.append(action)
            kept_sources.update(str(fid) for fid in action.source_fact_ids)

    deletes = []
    for action in response.deletes:
        if action.observation_id in valid_observation_ids:
            deletes.append(action)
        else:
            raise _InvalidConsolidationReferences("delete target not recalled for this batch")

    # Only a genuinely uncited skip settles a fact. A contradictory skip must
    # not hide an invalid action citing the same fact.
    cited_sources = {str(fid) for action in [*response.creates, *response.updates] for fid in action.source_fact_ids}
    skips = [skip for skip in response.skips if skip.fact_id in valid_fact_ids - cited_sources]
    kept_sources.update(skip.fact_id for skip in skips)
    return _ReferenceFilterResult(
        response=_ConsolidationBatchResponse.model_construct(
            creates=creates, updates=updates, deletes=deletes, skips=skips
        ),
        dropped=dropped,
        pending_fact_ids=(valid_fact_ids - kept_sources) if dropped else set(),
        unsafe_delete=bool(dropped) and bool(deletes),
        unknown_only_sources=unknown_only_sources,
    )


def _validate_items(v: Any, handler: Any) -> Any:
    # Validate the complete list. Dropping a malformed sibling would bypass the
    # bounded whole-response correction and source-lineage admission boundary.
    return handler(v)


class _ObservationChange(BaseModel):
    """One existing observation a fact's answer entry judges."""

    model_config = ConfigDict(json_schema_extra=_advertise_required("observation_about", "effect"))

    observation_id: str
    #: Copied next to the fact's ``about`` before judging, so a lookalike name is seen: gemma-4
    #: judging by id alone named the fact's subject as the observation's and changed a lookalike's port.
    observation_about: str = ""
    #: The model's own verdict: "unrelated" leaves the observation alone, "repeats" attaches the
    #: fact as evidence, "changes"/"ends" rewrite it. Asked only for the fact's closest observations
    #: and the ones it touches: judging every observation about the subject, 99% were "unrelated".
    effect: str = ""
    #: The observation's text, copied for a touched one only — on every closest one it doubled a
    #: large model's output. Matches a "repeats" of this answer's own create (``to_actions``).
    observation_text: str = ""
    text: str = ""

    @field_validator("text", mode="before")
    @classmethod
    def sanitize_text(cls, v: str) -> str:
        return sanitize_llm_output(v) or ""


# The same entry with one shape per verdict, for strict schema only (#7125). Strict mode requires
# every field, so the flat shape made the model write both texts, empty, on every "unrelated" entry
# — 9 in 10 of them; here a verdict carries only the fields it uses. Not used without strict
# schema: there the schema goes into the prompt as text, where three shapes cost more input
# tokens than the optional fields they replace, and the model already leaves those out (a provider
# that refuses strict schema, like DeepSeek, also falls back to the prompt and pays for the three).
# No docstrings: a docstring becomes the schema's description.
class _UnrelatedChange(BaseModel):
    model_config = ConfigDict(json_schema_extra=_advertise_required("observation_about", "effect"))

    observation_id: str
    observation_about: str = ""
    effect: Literal["unrelated"]

    @property
    def observation_text(self) -> str:
        return ""

    @property
    def text(self) -> str:
        return ""


class _RepeatChange(BaseModel):
    model_config = ConfigDict(json_schema_extra=_advertise_required("observation_about", "effect", "observation_text"))

    observation_id: str
    observation_about: str = ""
    effect: Literal["repeats"]
    observation_text: str = ""

    @property
    def text(self) -> str:
        return ""


class _RewriteChange(_ObservationChange):
    model_config = ConfigDict(
        json_schema_extra=_advertise_required("observation_about", "effect", "observation_text", "text")
    )

    effect: Literal["changes", "ends"]  # type: ignore[assignment]


class _FactDecision(BaseModel):
    """One answer entry: everything one new fact does."""

    model_config = ConfigDict(
        json_schema_extra=_advertise_required("fact_id", "about", "kind", "existing", "adds", "new")
    )

    #: Empty when the model left it out: :meth:`_FactBatchResponse.to_actions` then takes it by position.
    fact_id: str = ""
    about: str = ""
    #: "momentary" records nothing, whatever else the entry says.
    kind: str = ""
    existing: list[_ObservationChange] = []
    #: "no": the fact only repeats or changes observations, and ``new`` is ignored.
    adds: str = ""
    new: list[str] = []
    same_as_fact: str | None = None

    @field_validator("new", mode="before")
    @classmethod
    def sanitize_new(cls, v: Any) -> Any:
        if not isinstance(v, list):
            return v
        # Sanitize strings only; leave malformed siblings for complete-response
        # validation. Falsy non-strings must not silently become empty strings.
        sanitized = [sanitize_llm_output(x) or "" if isinstance(x, str) else x for x in v]
        return [x for x in sanitized if not isinstance(x, str) or x.strip()]

    @field_validator("existing", mode="before")
    @classmethod
    def _skip_targetless_changes(cls, v: Any) -> Any:
        # A missing target cannot authorize a write. This is the one released
        # per-item skip we retain; every other malformed sibling rejects the
        # complete response and uses the bounded correction path.
        if isinstance(v, list):
            return [item for item in v if not (isinstance(item, dict) and item.get("observation_id") in (None, ""))]
        return v


class _FactBatchResponse(BaseModel):
    """The consolidation answer: one entry per new fact, turned into actions by :meth:`to_actions`."""

    # Complete stringified containers can be normalized, but discarding trailing
    # content would let a partial verdict authorize writes.
    require_complete_json_containers: ClassVar[bool] = True

    facts: list[_FactDecision] = []
    deletes: list[_DeleteAction] = []

    @field_validator("facts", mode="wrap")
    @classmethod
    def _drop_invalid(cls, v: Any, handler: Any) -> Any:
        return _validate_items(v, handler)

    def with_real_ids(self, real_id: dict[str, str]) -> "_FactBatchResponse":
        """The prompt's short ids (``F1``, ``O1``) back to the real ones; any other id is kept."""

        def real(x: str) -> str:
            return real_id.get(x.strip(), x)

        for f in self.facts:
            f.fact_id = real(f.fact_id)
            f.same_as_fact = real(f.same_as_fact) if f.same_as_fact else f.same_as_fact
            for change in f.existing:
                change.observation_id = real(change.observation_id)
        for d in self.deletes:
            d.observation_id = real(d.observation_id)
            d.merged_into = real(d.merged_into) if d.merged_into else d.merged_into
        return self

    def to_actions(
        self,
        pool_text: dict[str, str],
        earlier_states: dict[str, str],
        stated_after: Callable[[str, str], bool],
        *,
        update_proposals: list[_UpdateAction] | None = None,
        per_fact_observation_ids: dict[str, set[str]] | None = None,
        earlier_state_notes: bool = True,
    ) -> _ConsolidationBatchResponse:
        """The writes this answer stands for.

        The model judges what a fact says against an observation; the code judges when.
        ``stated_after(fact_id, observation_id)``: the observation was stated after the fact — the
        code compares the times, gemma-4 got them wrong both ways. The prompt does not tell the
        model: told, gemma-4 filed an older fact that said the same as a later observation as its
        earlier state (#7302). A change or end of an observation stated after the fact adds the
        fact to the observation as its earlier state, in brackets after the current text, most
        recent first and at most :data:`_MAX_EARLIER_STATES` of them, and the fact creates
        nothing — its ``new`` would restate that earlier state as current. The code writes that
        note, not the model: asked for it, gemini-3.1-flash-lite wrote an older rule as the removal
        of the newer one ("until it was removed"), or repeated the whole observation.
        ``earlier_states`` holds the batch's facts as such notes (their date and sentence, no words
        of ours: the observation keeps its own language), in the order they were listed. Without
        ``earlier_state_notes`` (the scope has a mission, #7379) such a change writes no note: the
        note is the fact's own sentence, never written under the mission, so it would carry what
        the mission leaves out — into a shared scope, when facts are projected there. The
        observation keeps its text and cites the fact, which still creates nothing.
        """
        notes: dict[str, list[str]] = {}
        # The text the notes follow: an undated fact sorts first and may change it before them.
        heads: dict[str, str] = {}
        # Source references must come from the validated response. Never infer
        # them by position when a provider omits a required fact id.
        creates: dict[str, _CreateAction] = {}
        all_creates: list[_CreateAction] = []
        # One update per observation, carrying every fact that touched it: a repeat after a change
        # is more evidence for the change, not a second write of the old text. A newer change after
        # an older fact's earlier-state note replaces the note — the newer value wins, and the
        # older fact stays cited.
        updates: dict[str, _UpdateAction] = {}
        skips: list[_SkipAction] = []
        invalid_updates: list[_UpdateAction] = []

        def cite(action: _CreateAction | _UpdateAction, fact_id: str) -> None:
            if fact_id not in action.source_fact_ids:
                action.source_fact_ids.append(fact_id)

        for f in self.facts:
            if not f.fact_id:
                continue
            if f.kind == "momentary":
                skips.append(_SkipAction(fact_id=f.fact_id))
                continue
            history = False
            for change in f.existing:
                oid = change.observation_id
                current = pool_text.get(oid)
                if change.effect not in ("repeats", "changes", "ends"):
                    continue
                if current is None:
                    # gemma-4 names an observation an earlier fact of this answer creates as "existing",
                    # with an invented id: its own copy of that observation's text says which one.
                    copied = {change.observation_text.strip(), change.text.strip()} - {""}
                    twin = next((c for c in all_creates if c.text.strip() in copied), None)
                    if twin is not None and change.effect == "repeats":
                        cite(twin, f.fact_id)
                    else:
                        # Preserve the invalid reference until the common filter
                        # can reject it or leave its source pending. Silently
                        # deleting it here would stamp unsupported coverage.
                        invalid = _UpdateAction(observation_id=oid, text=change.text, source_fact_ids=[f.fact_id])
                        if update_proposals is not None:
                            update_proposals.append(invalid)
                        else:
                            updates[oid] = invalid
                    continue
                if per_fact_observation_ids is not None and oid not in per_fact_observation_ids.get(f.fact_id, set()):
                    # Keep invalid proposals for the common reference filter, but
                    # never let their text, history notes or citations become the
                    # base of a later, independently authorized source's update.
                    invalid = _UpdateAction(observation_id=oid, text=change.text, source_fact_ids=[f.fact_id])
                    if update_proposals is not None:
                        update_proposals.append(invalid)
                    else:
                        invalid_updates.append(invalid)
                    continue
                earlier = updates.get(oid)
                base = earlier.text if earlier is not None else current
                later = stated_after(f.fact_id, oid)
                if change.effect == "repeats":
                    text = base
                elif later:
                    history = True
                    if not earlier_state_notes:
                        text = base
                    else:
                        notes.setdefault(oid, []).append(f"({earlier_states[f.fact_id]})")
                        head = heads.setdefault(oid, base)
                        text = _with_earlier_states(head, notes[oid])
                elif not change.text.strip():
                    # A newer fact's change with no new text (#6957): writing the old text would
                    # count the fact consolidated with the observation still stale. The caller
                    # re-asks for it first (``blank_corrections``); this only keeps it unwritten.
                    continue
                else:
                    text = change.text
                if update_proposals is not None:
                    update_proposals.append(
                        _UpdateAction(
                            observation_id=oid,
                            text=text,
                            source_fact_ids=list(
                                dict.fromkeys([*(earlier.source_fact_ids if earlier else []), f.fact_id])
                            ),
                            reason=f"{change.effect}: {f.about!r} / {change.observation_about!r}, later: {later}",
                        )
                    )
                if earlier is not None:
                    cite(earlier, f.fact_id)
                    earlier.text = text
                    continue
                updates[oid] = _UpdateAction(
                    observation_id=oid,
                    text=text,
                    source_fact_ids=[f.fact_id],
                    reason=f"{change.effect}: {f.about!r} / {change.observation_about!r}, later: {later}",
                )
            own = [] if history or f.adds == "no" else f.new
            for text in own:
                create = _CreateAction(text=text, source_fact_ids=[f.fact_id], reason=f"about {f.about!r}")
                creates.setdefault(f.fact_id, create)
                all_creates.append(create)
            # small models fill ``new`` with the repeated sentence too, and say so with "adds": "no".
            if not own and f.same_as_fact and (twin := creates.get(f.same_as_fact)) is not None:
                cite(twin, f.fact_id)
        return _ConsolidationBatchResponse(
            creates=all_creates,
            updates=[*invalid_updates, *updates.values()] if update_proposals is None else update_proposals,
            deletes=self.deletes,
            skips=skips,
        )


def _dedupe_updates(updates: list[_UpdateAction], *, batch_label: str) -> list[_UpdateAction]:
    """Keep the final admitted proposal and union its surviving source coverage."""
    by_id: dict[str, _UpdateAction] = {}
    for update in updates:
        previous = by_id.get(update.observation_id)
        sources = list(dict.fromkeys([*(previous.source_fact_ids if previous else []), *update.source_fact_ids]))
        by_id[update.observation_id] = update.model_copy(update={"source_fact_ids": sources})
    if len(by_id) < len(updates):
        logger.warning("[CONSOLIDATION] %s: deduplicated %d admitted updates", batch_label, len(updates) - len(by_id))
    return list(by_id.values())


@dataclass
class _PreparedUpdate:
    """One UPDATE from an LLM response, with every slow step already done.

    Consolidation applies all of a response's writes in a single transaction (#3876), and a
    transaction must never be held open across an embedder or LLM call. So each action is
    first *prepared* connection-free — the source facts resolved and security-checked, the
    new text embedded, the semantic-dedup verdict adjudicated — and the resulting value
    object carries everything the write needs.
    """

    update: _UpdateAction
    #: Pre-update snapshot of the observation, from the batch's recall.
    model: "MemoryFact"
    source_mems: list[dict[str, Any]]
    source_memory_ids: list[uuid.UUID]
    source_fact_tags: list[str]
    source_bounds: _TemporalBounds
    embedding_str: str | None
    #: Fold target for the rewritten observation, when create/update dedup is enabled and
    #: the re-embed drifted it into a near-twin.
    dedup: _DedupOutcome | None = None


@dataclass
class _PreparedCreate:
    """One CREATE from an LLM response, with every slow step already done.

    See :class:`_PreparedUpdate`. ``dedup`` here is a fold into an existing near-twin,
    which replaces the insert rather than following it.
    """

    text: str
    source_mems: list[dict[str, Any]]
    source_memory_ids: list[uuid.UUID]
    source_fact_tags: list[str]
    agg: "_SourceAggregation"
    embedding_str: str | None
    dedup: _DedupOutcome | None = None
    # Exact shown/reply twins attach sources without synthesizing their text.
    # Follow same-transaction UPDATE survivors only for these source-only folds.
    source_only_fold: bool = False
    # Guard fallbacks must insert their own lineage, even beside an exact twin.
    preserve_separate: bool = False


@dataclass
class _BatchLLMResult:
    creates: list[_CreateAction] = field(default_factory=list)
    updates: list[_UpdateAction] = field(default_factory=list)
    deletes: list[_DeleteAction] = field(default_factory=list)
    #: Facts the model chose not to record as a create or update.
    skips: list[_SkipAction] = field(default_factory=list)
    obs_count: int = 0
    prompt_chars: int = 0
    failed: bool = False
    #: Only set on a filtered reply: facts with no valid action must be retried.
    pending_fact_ids: set[str] = field(default_factory=set)
    filtered_references: bool = False
    #: How many attempts inside this batch call raised. Non-zero even when a later
    #: attempt succeeded, so the run summary can report calls that were retried out
    #: of existence — `failed` alone hides them (#4151).
    failed_attempts: int = 0
    #: Set when a single fact failed on a provider outage (5xx, timeout, 429 without a reset
    #: hint, 402): the caller retries the operation later instead of marking the fact failed.
    outage: Exception | None = None


@dataclass
class _SourceAggregation:
    """Fields inherited by an observation from its source memories."""

    event_date: datetime | None
    occurred_start: datetime | None
    occurred_end: datetime | None
    mentioned_at: datetime | None
    tags: list[str]


def _aggregate_source_fields(source_mems: list[dict[str, Any]], tags: list[str] | None = None) -> _SourceAggregation:
    """Compute the observation fields inherited from a set of source memories.

    Temporal aggregation rules:
    - ``event_date``    — earliest across sources (min)
    - ``occurred_start`` — earliest across sources (min)
    - ``occurred_end``   — latest across sources (max)
    - ``mentioned_at``   — latest across sources (max)

    Fields remain ``None`` when no source memory carries that information, so
    observations are never stamped with an artificial timestamp.

    ``tags`` defaults to those of the first source memory when not explicitly
    provided (all memories in a consolidation batch share the same tag set).
    """
    effective_tags = tags if tags is not None else (source_mems[0].get("tags") or [] if source_mems else [])
    return _SourceAggregation(
        event_date=_min_date(m.get("event_date") for m in source_mems),
        occurred_start=_min_date(m.get("occurred_start") for m in source_mems),
        occurred_end=_max_date(m.get("occurred_end") for m in source_mems),
        mentioned_at=_max_date(m.get("mentioned_at") for m in source_mems),
        tags=effective_tags,
    )


async def _count_observations_for_scope(
    conn: "DatabaseConnection",
    bank_id: str,
    tags: list[str],
) -> int:
    """Count existing observations matching the given tag scope.

    Returns the count of observations whose tags contain all specified tags.
    Observations with no tags are not counted (the limit does not apply to them).
    """
    store = get_memories()
    if not _memory_store_handles_tables(bank_id):
        return await conn.fetchval(
            f"SELECT COUNT(*) FROM {_memory_table_for_dialect()('memory_units')} "
            f"WHERE bank_id = $1 AND fact_type = 'observation' AND tags @> $2::varchar[]",
            bank_id,
            tags,
        )
    # A store that keeps observations outside Postgres: count them through it (tag containment).
    total = 0
    page_token = ""
    seen_tokens: set[str] = set()
    while True:
        page = await store.scan_memories(
            conn=conn,
            fq_table=fq_table,
            bank_id=bank_id,
            fact_types=["observation"],
            tags=tags or None,
            tags_match="all_strict",
            limit=500,
            page_token=page_token,
        )
        total += len(page.memories)
        page_token = page.next_page_token
        if not page_token:
            break
        if page_token in seen_tokens:
            raise RuntimeError("Observation scope scan returned a repeated page token")
        seen_tokens.add(page_token)
    return total


@dataclass(frozen=True)
class _ScopeLimitRule:
    """One ``observation_scope_limits`` rule: a scope pattern -> an observation cap.

    DEPRECATED — superseded by :class:`_ConsolidationStrategy`, which carries the
    mission too. Still honoured, but consulted only after the strategies.

    ``globs`` is a tuple of fnmatch tag-globs describing one consolidation scope.
    A concrete scope (the set of ``fact_tags`` for a consolidation pass) matches
    under *exact cover*: every tag is matched by some glob AND every glob matches
    some tag. So ``["shared"]`` matches the scope ``{shared}`` but not
    ``{run_1, shared}``, and ``["run_*", "shared"]`` matches ``{run_1, shared}``
    but not ``{shared}``.

    ``limit`` is the cap applied to matching scopes (-1 = unlimited, 0 = no new
    observations, >0 = hard cap), mirroring ``max_observations_per_scope``.
    """

    globs: tuple[str, ...]
    limit: int


def _parse_scope_limit_rules(raw: Any) -> list[_ScopeLimitRule]:
    """Parse the raw ``observation_scope_limits`` config into ordered rules.

    The config round-trips as JSON through env and the bank-config API, so this
    is defensive: malformed entries are skipped rather than raising, and list
    order is preserved (first match wins in :func:`_effective_scope_limit`).
    """
    if not isinstance(raw, list):
        return []
    rules: list[_ScopeLimitRule] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        scope = entry.get("scope")
        limit = entry.get("limit")
        if not isinstance(scope, list) or not scope:
            continue
        if not all(isinstance(g, str) and g for g in scope):
            continue
        # bool is an int subclass — reject True/False masquerading as a limit.
        if not isinstance(limit, int) or isinstance(limit, bool):
            continue
        rules.append(_ScopeLimitRule(globs=tuple(scope), limit=limit))
    return rules


def _scope_matches_globs(globs: tuple[str, ...], tags: list[str]) -> bool:
    """Exact-cover match between a scope pattern and a concrete tag set.

    True iff every tag is covered by at least one glob AND every glob covers at
    least one tag (no uncovered tags, no vacuous globs). Untagged scopes never
    match, so a scope limit never applies to untagged observations (consistent
    with the ``and fact_tags`` guard at the call site). Matching is
    case-sensitive (``fnmatchcase``) for deterministic cross-platform behaviour.
    """
    tagset = set(tags)
    if not tagset:
        return False
    if not all(any(fnmatchcase(t, g) for g in globs) for t in tagset):
        return False
    if not all(any(fnmatchcase(t, g) for t in tagset) for g in globs):
        return False
    return True


# Settings a consolidation strategy may override, in addition to the scopes it
# claims. Kept to what actually varies per audience: the brief, how many
# observations the scope may hold, and how much source evidence each consolidation
# call is shown. Everything else stays bank-wide.
_STRATEGY_INT_SETTINGS = (
    "max_observations_per_scope",
    "consolidation_source_facts_max_tokens",
    "consolidation_source_facts_max_tokens_per_observation",
)


def _scope_contains_globs(globs: tuple[str, ...], tags: list[str]) -> bool:
    """Containment match: every glob matches some tag; extra tags are allowed.

    ``("company:*", "team:*")`` matches ``{company:acme, team:exec}`` and
    ``{user:dana, team:exec, company:acme}``, but not ``{company:acme}``. The
    untagged scope never matches, as with :func:`_scope_matches_globs`.
    """
    return bool(tags) and all(any(fnmatchcase(t, g) for t in tags) for g in globs)


# How one scope pattern of a strategy matches a consolidation scope. Named after
# the `tags_match` values recall already uses, so the vocabulary is the same:
#   "all"   — the scope has all of the pattern's tags; other tags are allowed.
#   "exact" — the scope has exactly the pattern's tags and nothing else.
# "any" is deliberately absent: a strategy's patterns are already alternatives
# (any one matching claims the scope), so "any of these tags" is written as one
# pattern per tag.
_STRATEGY_TAGS_MATCH = {"all": _scope_contains_globs, "exact": _scope_matches_globs}
_DEFAULT_STRATEGY_TAGS_MATCH = "all"


@dataclass(frozen=True)
class _ScopePattern:
    """One alternative in a strategy's ``scopes``: tag-globs plus how they match.

    The mode is per pattern, not per strategy, so one strategy can mix them —
    "exactly ``company:*``" OR "``team:*``, other tags allowed". A first version
    had a single ``tags_match`` for the whole strategy, which forced a second
    strategy (with duplicated settings) to express that.

    ``"all"`` is the default because the common case is a scope retained with all
    of a memory's tags together (``observation_scopes`` default ``combined``) —
    ``{user:dana, team:exec, company:acme}`` — which a "company and team" pattern
    should claim. The deprecated ``observation_scope_limits`` stays exact-only.
    """

    tags: tuple[str, ...]
    tags_match: str = _DEFAULT_STRATEGY_TAGS_MATCH

    def matches(self, fact_tags: list[str]) -> bool:
        return _STRATEGY_TAGS_MATCH[self.tags_match](self.tags, fact_tags)


def _parse_scope_pattern(raw: Any) -> _ScopePattern | None:
    """``{"tags": [...], "tags_match": "all" | "exact"}`` -> pattern, or None.

    Malformed patterns are dropped (see :func:`_parse_consolidation_strategies`).
    An unknown mode falls back to the default rather than dropping the pattern —
    same "never take consolidation down" rule as the rest.
    """
    if not isinstance(raw, dict):
        return None
    tags = raw.get("tags")
    if not isinstance(tags, list) or not tags or not all(isinstance(g, str) and g for g in tags):
        return None
    tags_match = raw.get("tags_match")
    if tags_match not in _STRATEGY_TAGS_MATCH:
        tags_match = _DEFAULT_STRATEGY_TAGS_MATCH
    return _ScopePattern(tags=tuple(tags), tags_match=tags_match)


@dataclass(frozen=True)
class _ConsolidationStrategy:
    """One ``consolidation_strategies`` entry: the scopes it claims -> settings.

    ``scopes`` are alternatives: a concrete scope (the ``fact_tags`` of one
    consolidation pass) is claimed when *any* pattern matches it, each under its
    own ``tags_match`` (see :class:`_ScopePattern`). Listing several is what lets
    one strategy serve several scopes without being written out per scope.

    Each setting is optional; ``None`` means "this strategy does not override
    it" and the bank-wide value (the "Default" strategy in the control plane)
    applies.
    """

    scopes: tuple[_ScopePattern, ...]
    observations_mission: str | None = None
    max_observations_per_scope: int | None = None
    consolidation_source_facts_max_tokens: int | None = None
    consolidation_source_facts_max_tokens_per_observation: int | None = None

    def claims(self, fact_tags: list[str]) -> bool:
        return any(pattern.matches(fact_tags) for pattern in self.scopes)


def _parse_consolidation_strategies(raw: Any) -> list[_ConsolidationStrategy]:
    """Parse the raw ``consolidation_strategies`` config into ordered strategies.

    Defensive for the same reason as :func:`_parse_scope_limit_rules`: the config
    round-trips as JSON through env and the bank-config API, so a malformed entry
    (or a malformed setting or pattern within an otherwise valid entry) is dropped
    rather than raised. An entry naming no usable scope, or ending up overriding
    nothing, is dropped entirely. List order is preserved: it is the priority
    order — see :func:`_strategy_for_scope`.
    """
    if not isinstance(raw, list):
        return []
    strategies: list[_ConsolidationStrategy] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        raw_scopes = entry.get("scopes")
        if not isinstance(raw_scopes, list):
            continue
        scopes = tuple(p for p in (_parse_scope_pattern(scope) for scope in raw_scopes) if p is not None)
        if not scopes:
            continue
        mission = entry.get("observations_mission")
        if not isinstance(mission, str) or not mission.strip():
            mission = None
        ints: dict[str, int] = {}
        for name in _STRATEGY_INT_SETTINGS:
            value = entry.get(name)
            # bool is an int subclass — reject True/False masquerading as a number.
            if isinstance(value, int) and not isinstance(value, bool):
                ints[name] = value
        if mission is None and not ints:
            continue
        strategies.append(_ConsolidationStrategy(scopes=scopes, observations_mission=mission, **ints))
    return strategies


def _strategies_for(config: Any) -> list[_ConsolidationStrategy]:
    return _parse_consolidation_strategies(getattr(config, "consolidation_strategies", None))


def _strategy_for_scope(config: Any, fact_tags: list[str]) -> _ConsolidationStrategy | None:
    """The one consolidation strategy that applies to a scope, if any.

    **The first strategy in list order that claims the scope wins, whole.** When
    two strategies both claim a scope (``["company:*"]`` and
    ``["company:acme"]``, say), only the earlier one applies — its settings, and
    for anything it leaves unset, the bank-wide value. A later strategy never
    fills in the earlier one's gaps.

    That is a deliberate change from the first version, which resolved each
    setting separately (mission from the first strategy that set one, cap from
    the first that set one). That let two strategies silently blend on one scope,
    so nobody could tell which strategy a scope was actually using; with one
    winner, the control plane can show it.

    A strategy that sets nothing is dropped at parse time, so it never claims a
    scope and never hides a later one.
    """
    return next((s for s in _strategies_for(config) if s.claims(fact_tags)), None)


def _effective_scope_limit(config: Any, fact_tags: list[str]) -> int:
    """Resolve the observation cap for one concrete consolidation scope.

    The winning strategy's cap (see :func:`_strategy_for_scope`) if it sets one;
    otherwise the deprecated ``observation_scope_limits``, same matching; otherwise
    the bank-wide ``max_observations_per_scope``. Wildcards live only here,
    matched against the already-resolved concrete tags — the SQL count stays
    exact and indexed.
    """
    if config is None:
        return -1
    strategy = _strategy_for_scope(config, fact_tags)
    if strategy is not None and strategy.max_observations_per_scope is not None:
        return strategy.max_observations_per_scope
    for limit_rule in _parse_scope_limit_rules(config.observation_scope_limits):
        if _scope_matches_globs(limit_rule.globs, fact_tags):
            return limit_rule.limit
    return config.max_observations_per_scope


def _config_for_scope(config: Any, fact_tags: list[str]) -> Any:
    """The bank config as one consolidation scope sees it.

    The winning strategy's settings (see :func:`_strategy_for_scope` — first
    claiming strategy wins, whole) over the bank-wide ones. The cap also honours
    the deprecated ``observation_scope_limits`` (see :func:`_effective_scope_limit`).

    Returning a whole config — rather than one resolver per setting, as the first
    version did for the mission and cap — is what lets every downstream reader
    (the related-observation recall that applies the source-facts token limits,
    the prompt that carries the mission) pick up the scope's values without being
    told about strategies. Same idea as ``apply_strategy`` for retain strategies.
    Shallow copy + setattr rather than ``dataclasses.replace`` so it also works on
    the lightweight config stand-ins tests pass in.

    Safe because each resolved scope gets its own LLM call — see the pass loop's
    ``obs_tags_override`` — so one scope's settings never reach another's call.
    """
    if config is None:
        return None
    scoped = copy.copy(config)
    strategy = _strategy_for_scope(config, fact_tags)
    if strategy is not None:
        for name in (
            "observations_mission",
            "consolidation_source_facts_max_tokens",
            "consolidation_source_facts_max_tokens_per_observation",
        ):
            value = getattr(strategy, name)
            if value is not None:
                setattr(scoped, name, value)
    # The cap resolves separately: it also has to consult the deprecated
    # observation_scope_limits.
    scoped.max_observations_per_scope = _effective_scope_limit(config, fact_tags)
    return scoped


def _end_sentence(text: str) -> str:
    """``text`` ending in a full stop, so a note added after it reads apart from it."""
    text = text.strip()
    return text if text[-1:] in ".!?)。！？）" else f"{text}."


#: Earlier-state notes an observation keeps. Unbounded, a topic that keeps coming up piles up
#: near-identical notes, and small models copying them loop until the output cap (#6264).
_MAX_EARLIER_STATES = 3
_EARLIER_STATE_START = re.compile(r"\s+(?=\(\d{4}-\d{2}-\d{2} \d{2}:\d{2}: )")


def _with_earlier_states(text: str, new_notes: list[str]) -> str:
    """``text`` with ``new_notes`` added to the notes it already has: newest first, duplicates and
    all but the newest :data:`_MAX_EARLIER_STATES` dropped. Each note starts with its date, so a
    plain sort orders them; the dropped facts stay cited by the observation.

    ponytail: notes are dated in the bank's zone (#6978; UTC before), so the string sort is off
    when notes written before #6978 (UTC) mix with local ones, or across a DST fall-back hour.
    Parse the dates and compare real times if that ordering ever matters."""
    head, *old = _EARLIER_STATE_START.split(text.strip())
    kept = sorted({*old, *new_notes}, reverse=True)[:_MAX_EARLIER_STATES]
    return " ".join([_end_sentence(head), *kept])


def _build_fact_response_model(
    fact_ids: list[str], remaining_observation_slots: int | None = None, *, strict_schema: bool = False
) -> type[_FactBatchResponse]:
    """:class:`_FactBatchResponse` with this batch's fact ids and the verdicts pinned to enums;
    with ``strict_schema``, one entry shape per verdict (see :class:`_UnrelatedChange`).

    ``observation_id`` is left free on purpose: gemma-4 names an observation this same answer
    creates with an id of its own, which :meth:`_FactBatchResponse.to_actions` matches by its
    copied text — pinned to the pool's ids, a schema-enforcing model would have to pick a real,
    wrong observation instead."""

    class _Change(_ObservationChange):
        effect: str = Field(json_schema_extra={"enum": ["unrelated", "repeats", "changes", "ends"]})

    per_verdict = Annotated[_UnrelatedChange | _RepeatChange | _RewriteChange, Field(discriminator="effect")]
    change_list = list[per_verdict] if strict_schema else list[_Change]  # type: ignore[valid-type]

    class _Fact(_FactDecision):
        fact_id: str = Field(json_schema_extra={"enum": list(fact_ids)})
        adds: str = Field(json_schema_extra={"enum": ["yes", "no"]})
        kind: str = Field(json_schema_extra={"enum": ["lasting", "momentary"]})
        existing: change_list  # type: ignore[valid-type]
        new: list[str] = Field(
            json_schema_extra={"maxItems": remaining_observation_slots}
            if remaining_observation_slots is not None and remaining_observation_slots >= 0
            else None
        )

    class _Constrained(_FactBatchResponse):
        facts: list[_Fact]

    return _Constrained


class ConsolidationPerfLog:
    """Performance logging for consolidation operations."""

    def __init__(self, bank_id: str):
        self.bank_id = bank_id
        self.start_time = time.perf_counter()
        self.lines: list[str] = []
        self.timings: dict[str, float] = {}
        self.timing_counts: dict[str, int] = {}
        self.llm_calls: int = 0
        self.total_obs_in_context: int = 0
        self.total_prompt_chars: int = 0
        self.llm_batch_failures: int = 0
        self.unresolved_actions: int = 0

    def log(self, message: str) -> None:
        """Add a log line."""
        self.lines.append(message)

    def record_timing(self, key: str, duration: float) -> None:
        """Record a timing measurement.

        Tracks both total seconds and call count so the summary can
        distinguish one slow call from many fast calls in aggregate.
        """
        self.timings[key] = self.timings.get(key, 0.0) + duration
        self.timing_counts[key] = self.timing_counts.get(key, 0) + 1

    def record_llm_call(self, obs_count: int, prompt_chars: int) -> None:
        """Record stats for a single LLM call."""
        self.llm_calls += 1
        self.total_obs_in_context += obs_count
        self.total_prompt_chars += prompt_chars

    def record_llm_batch_failures(self, count: int) -> None:
        """Record LLM batch attempts that raised, whether or not a retry rescued them."""
        self.llm_batch_failures += count

    def merge_from(self, other: "ConsolidationPerfLog") -> None:
        """Merge a per-batch perf log into this (job-level) one.

        Used by the parallel dispatcher: each in-flight batch records into its
        own ``ConsolidationPerfLog`` so the per-batch log line shows only that
        batch's timings (no cross-batch interleaving). After the batch finishes
        we fold the local counters into the job-level perf, which then drives
        the final ``flush()`` summary.

        ``lines`` is intentionally NOT merged — log lines are emitted directly
        in ``logger.info`` calls by the dispatcher; the perf object's ``lines``
        buffer is only used by the top-level job summary.
        """
        for key, value in other.timings.items():
            self.timings[key] = self.timings.get(key, 0.0) + value
        for key, count in other.timing_counts.items():
            self.timing_counts[key] = self.timing_counts.get(key, 0) + count
        self.llm_calls += other.llm_calls
        self.total_obs_in_context += other.total_obs_in_context
        self.total_prompt_chars += other.total_prompt_chars
        self.llm_batch_failures += other.llm_batch_failures
        self.unresolved_actions += other.unresolved_actions

    def flush(self) -> None:
        """Flush all log lines to the logger."""
        total_time = time.perf_counter() - self.start_time
        header = f"\n{'=' * 60}\nCONSOLIDATION for bank {self.bank_id}"
        footer = f"{'=' * 60}\nCONSOLIDATION COMPLETE: {total_time:.3f}s total\n{'=' * 60}"

        log_output = header + "\n" + "\n".join(self.lines) + "\n" + footer
        logger.info(log_output)


def _log_unresolved_action(kind: str, source_fact_ids: list[str], text: str, perf: ConsolidationPerfLog | None) -> None:
    """Report a create/update the model wrote but whose ``source_fact_ids`` match no batch fact.

    The action cannot be applied — there is no fact to attach it to — but it is not the
    model declining the facts either, so it must not vanish into ``no_durable_knowledge``
    (#5273). The schema's ``enum`` prevents this on grammar-constrained providers; this is
    what is left for the ones that ignore it.
    """
    logger.warning(
        "[CONSOLIDATION] discarded observation %s: none of its source_fact_ids %s is a fact in this batch; text=%r",
        kind.upper(),
        source_fact_ids,
        text[:200],
    )
    if perf:
        perf.unresolved_actions += 1


def _as_dt(v: "datetime | str | None") -> "datetime | None":
    """Coerce an ISO string to an aware UTC datetime. Recall results can carry timestamps as strings
    while the store's addressed reads hand back datetimes, so normalise before comparing. A stored
    year-1/9999 placeholder comes back naive and would break the comparison, so it reads as unknown."""
    return finite_utc(datetime.fromisoformat(v) if isinstance(v, str) else v)


def _prompt_time(v: "datetime | str | None", tz: tzinfo = timezone.utc) -> str | None:
    """Every time the consolidation prompt shows, in ONE format (``2026-10-21T09:48Z``).

    The model decides recency by comparing a fact's ``mentioned_at`` with an observation's, and the
    two used to reach it in different shapes: ``2026-10-21 09:48:00.010000+00:00`` for a fact,
    ``2026-10-21T10:48:00+00:00`` for an observation. gemini-3.1-flash-lite then read 09:48 as LATER
    than 10:48 on half the calls and let the older rule overwrite its amendment (#5938); one format
    took that call from 5/10 to 10/10. Minute precision: seconds and the sub-second offsets retain
    adds to order one document's facts carry nothing the model needs.

    Shown in the bank's zone with its offset (``2026-11-08T14:35+08:00``): the model copies the
    wall clock into the observation text, and a UTC wall clock read as local time (#6441). Every
    time in one prompt uses the same zone, so the single-format rule above still holds.
    """
    dt = _as_dt(v)
    if dt is None:
        return None
    return dt.astimezone(tz).isoformat(timespec="minutes").replace("+00:00", "Z")


def _stated_at(mentioned_at: "datetime | str | None") -> "datetime | None":
    """When something was said, for the prompt's "stated after" marks: ``mentioned_at``, to the minute.

    Not ``occurred_*``: that is when the event happens, and for a plan, an appointment or a
    deadline it lies after the day it was said, so a checkup booked on 11-02 for 12-08 outranked
    news from 11-13 that moved it (#7343). Minutes, because the prompt shows minutes: retain
    spaces one call's facts 10 ms apart, and a mark between two lines showing the same time reads
    as a contradiction.

    This replaced the latest of ``mentioned_at`` and ``occurred_*`` (#5966), which stood in for a
    message whose session was retained under its start time: its own, later time lived only in
    ``occurred_*`` (#2550). That is a retain problem, ``mentioned_at`` not being the message's time
    (#5210), and borrowing the event date for it is what let plans outrank news.
    """
    t = _as_dt(mentioned_at)
    return t.replace(second=0, microsecond=0) if t else None


def _merge_min(a: "datetime | str | None", b: "datetime | str | None") -> "datetime | None":
    """SQL ``LEAST(a, COALESCE(b, a))`` in Python: the earlier of two times, ignoring None."""
    a, b = _as_dt(a), _as_dt(b)
    return a if b is None else b if a is None else min(a, b)


def _merge_max(a: "datetime | str | None", b: "datetime | str | None") -> "datetime | None":
    """SQL ``GREATEST(a, COALESCE(b, a))`` in Python: the later of two times, ignoring None."""
    a, b = _as_dt(a), _as_dt(b)
    return a if b is None else b if a is None else max(a, b)


#: How many rounds' worth of candidates the fair fetch looks at before choosing one round.
#: Whatever the window misses, the next round sees, so this trades a bigger read for fairness
#: rather than for correctness.
#: ponytail: fixed factor, make it configurable if a bank's groups are wider than 5 rounds.
_FAIR_FETCH_OVERFETCH = 5


def _fair_group_slice(memories: list[StoredMemory], limit: int, quota: int) -> list[StoredMemory]:
    """Oldest-first, but at most ``quota`` facts per consolidation group.

    ``memories`` must already be sorted oldest-first: groups are then visited in the order
    of their oldest fact, and the round fills from the front. Keying is
    ``_consolidation_batch_key``, the same key the dispatcher groups by, so a round that
    holds N keys gives the dispatcher N groups to run in parallel.

    When too few groups are waiting to fill the round under the quota, the rest is topped
    up from the facts the quota skipped, one per group in turn, so the extra work spreads
    over every group that has more rather than piling onto one (a group runs its batches
    serially). A short round would make the caller ask again for only what is left, with a
    quota shrunk to match — a tail of ever-smaller one-group rounds, each one LLM call at a
    time (#7164).
    """
    taken: list[StoredMemory] = []
    skipped: defaultdict[tuple[str, ...], deque[StoredMemory]] = defaultdict(deque)
    seen: defaultdict[tuple[str, ...], int] = defaultdict(int)
    for m in memories:
        key = _consolidation_batch_key({"tags": list(m.tags or []), "observation_scopes": m.observation_scopes})
        if seen[key] >= quota:
            skipped[key].append(m)
            continue
        seen[key] += 1
        taken.append(m)
        if len(taken) >= limit:
            return taken
    while skipped and len(taken) < limit:
        for key in list(skipped):
            taken.append(skipped[key].popleft())
            if not skipped[key]:
                del skipped[key]
            if len(taken) >= limit:
                break
    return taken


async def _fetch_unconsolidated_rows(
    conn,
    bank_id: str,
    fact_types: list[str],
    limit: int,
    observation_scopes: list[list[str]] | None,
    exclude_ids: set[str] | None = None,
    llm_parallelism: int = 1,
) -> list[dict[str, Any]]:
    """Unconsolidated candidate facts, read through the memories store.

    The store owns the memories, so this must ask it rather than query ``memory_units``
    directly — otherwise a store that keeps its rows elsewhere yields nothing and
    consolidation silently produces no observations. Returns the same row-dict shape the
    consolidation loop consumes. Mirrors the job's scope filter: with scopes, OR each
    "tags ⊇ scope" and merge oldest-first; without, one unscoped read.

    With ``llm_parallelism > 1`` the round is picked *fairly* across consolidation groups
    instead of strictly oldest-first. A strict oldest-first round holds only the group that
    owns the oldest facts, and the dispatcher parallelises across groups — one group in the
    round means one LLM call at a time, whatever the parallelism, and a big group's backlog
    starves every other group until it drains (#4823). So read a window of
    ``_FAIR_FETCH_OVERFETCH`` rounds and take at most ``ceil(limit / llm_parallelism)`` facts
    per group, leaving enough distinct groups in the round to fill the parallel slots; when
    the window holds too few groups for that, the round is topped up past the quota rather
    than returned short (see ``_fair_group_slice``). Facts are still consumed oldest-first
    *within* a group, which is the ordering consolidation actually depends on.
    """
    store = get_memories()
    scopes: list[list[str] | None] = list(observation_scopes) if observation_scopes else [None]
    fair = llm_parallelism > 1
    read_limit = limit * _FAIR_FETCH_OVERFETCH if fair else limit
    by_id: dict[str, Any] = {}
    for scope in scopes:
        for m in await store.find_unconsolidated(
            conn=conn,
            fq_table=fq_table,
            bank_id=bank_id,
            fact_types=fact_types,
            limit=read_limit + len(exclude_ids or ()),
            scope_tags=scope,
        ):
            if m.unit_id not in (exclude_ids or ()):
                by_id.setdefault(m.unit_id, m)
    oldest_first = sorted(by_id.values(), key=lambda m: (m.created_at is None, m.created_at))
    ordered = (
        _fair_group_slice(oldest_first, limit, math.ceil(limit / llm_parallelism)) if fair else oldest_first[:limit]
    )
    return [
        {
            "id": uuid.UUID(m.unit_id),
            "text": m.text,
            "fact_type": m.fact_type,
            "occurred_start": m.occurred_start,
            "occurred_end": m.occurred_end,
            "event_date": m.event_date,
            "tags": list(m.tags or []),
            "mentioned_at": m.mentioned_at,
            "observation_scopes": m.observation_scopes,
            "updated_at": m.updated_at,
        }
        for m in ordered
    ]


#: Upper bound on the lightweight candidate scan behind fair group selection. A backlog
#: larger than this is still drained: its oldest ``_FAIR_SCAN_LIMIT`` facts are grouped
#: each fetch, and the remainder enters the scan as those are consolidated.
_FAIR_SCAN_LIMIT = 100_000


def _fair_group_cap(fetch_limit: int, llm_parallelism: int) -> int:
    """Most facts one scope group may contribute to a fair fetch.

    One lane's share of the fetch. A fetch is processed as one round whose groups run
    concurrently up to ``llm_parallelism`` and serially within a group, so the round
    lasts as long as its busiest lane. Capping every group at one lane's share keeps the
    largest group (usually the shared scope) from being the only lane with work, without
    starving it: it still receives a full lane's worth each round.
    """
    return max(1, -(-fetch_limit // max(1, llm_parallelism)))


def _effective_lane_parallelism(configured: int, conn, bank_id: str) -> int:
    """Restrict SQL-only lane apply to PostgreSQL and database-owned banks."""
    if configured > 1 and getattr(conn, "backend_type", "postgresql") != "postgresql":
        logger.warning(
            "[CONSOLIDATION] bank=%s keeps lane LLM parallelism at 1 because lane apply requires PostgreSQL",
            bank_id,
        )
        return 1
    if configured > 1 and get_memories().store_owned_for(bank_id):
        logger.warning(
            "[CONSOLIDATION] bank=%s keeps lane LLM parallelism at 1 because observations are store-owned",
            bank_id,
        )
        return 1
    return configured


async def _fetch_fair_unconsolidated_rows(
    conn,
    bank_id: str,
    fact_types: list[str],
    limit: int,
    group_cap: int,
    exclude_ids: set[str] | None = None,
) -> list[dict[str, Any]] | None:
    """Unconsolidated candidates chosen fairly across scope groups, or ``None`` if unsupported.

    The strict fetch takes the ``limit`` oldest facts in the bank. When one scope group
    holds most of the oldest facts, every fetch is that group alone, and since a group's
    batches must run serially the parallel dispatcher has nothing to run beside it.

    This fetch takes up to ``group_cap`` of the oldest facts from each group, visiting
    groups in order of their oldest fact, until ``limit`` facts are chosen. Within a group
    the order is still oldest-first, and the dispatcher's grouping, per-scope locks and
    serial within-group execution are untouched: this changes only which facts a round
    sees, never how they are processed. Groups are keyed with ``_consolidation_batch_key``,
    the same function the dispatcher groups by, so selection cannot disagree with it.

    Reads ``memory_units`` directly, so it applies only where that table is the store
    (``store_owned_for`` false) on Postgres. Anywhere else it returns ``None`` and the
    caller falls back to the strict fetch.
    """
    if get_memories().store_owned_for(bank_id):
        return None
    if getattr(conn, "backend_type", "postgresql") != "postgresql":
        return None

    candidates = await conn.fetch(
        f"""
        SELECT id, tags, observation_scopes
        FROM {_memory_table_for_dialect()("memory_units")}
        WHERE bank_id = $1
          AND consolidated_at IS NULL
          AND consolidation_failed_at IS NULL
          AND fact_type = ANY($2)
          AND NOT (id = ANY($4::uuid[]))
        ORDER BY created_at ASC, id ASC
        LIMIT $3
        """,
        bank_id,
        list(fact_types),
        _FAIR_SCAN_LIMIT,
        [uuid.UUID(i) for i in (exclude_ids or ())],
    )
    if not candidates:
        return []

    # Rows arrive oldest-first, so each group's list is oldest-first and dict insertion
    # order is "group whose oldest fact is oldest" first.
    groups: dict[tuple[str, ...], list[Any]] = {}
    for row in candidates:
        if str(row["id"]) in (exclude_ids or ()):
            continue
        key = _consolidation_batch_key({"tags": row["tags"], "observation_scopes": row["observation_scopes"]})
        members = groups.setdefault(key, [])
        if len(members) < group_cap:
            members.append(row["id"])

    chosen: list[Any] = []
    for members in groups.values():
        chosen.extend(members[: limit - len(chosen)])
        if len(chosen) >= limit:
            break

    stored = await get_memories().get_memories(
        conn=conn, fq_table=fq_table, bank_id=bank_id, unit_ids=[str(i) for i in chosen]
    )
    by_id = {m.unit_id: m for m in stored}
    # Keep the selection order (group by group, oldest-first within each). A fact deleted
    # between the two reads is simply absent.
    ordered = [by_id[str(i)] for i in chosen if str(i) in by_id]
    return [
        {
            "id": uuid.UUID(m.unit_id),
            "text": m.text,
            "fact_type": m.fact_type,
            "occurred_start": m.occurred_start,
            "occurred_end": m.occurred_end,
            "event_date": m.event_date,
            "tags": list(m.tags or []),
            "mentioned_at": m.mentioned_at,
            "observation_scopes": m.observation_scopes,
            # Read-time version: the write re-checks it (see _sources_changed_since_read).
            "updated_at": m.updated_at,
        }
        for m in ordered
    ]


#: Cap on the store-side count of unconsolidated facts. Used only for the "is there work?"
#: gate and progress reporting, so a floor at this size is harmless on a huge backlog.
_COUNT_LIMIT = 100_000


def _fmt_pending(count: int) -> str:
    """A pending count for logs: at the cap it is only a floor, so say so (#7582) — an unmarked
    ``100000`` reads the same for a 100k and a 400k backlog, and frozen for a growing one."""
    return f"{count}+" if count >= _COUNT_LIMIT else str(count)


async def _count_unconsolidated_rows(
    conn,
    bank_id: str,
    fact_types: list[str],
    observation_scopes: list[list[str]] | None,
) -> int:
    """Count of unconsolidated candidate facts, from the store (bounded by ``_COUNT_LIMIT``).

    Asks the store for a *count* rather than fetching the rows and taking ``len`` — on the SQL
    store that is one bounded ``COUNT(*)`` instead of shipping up to ``_COUNT_LIMIT`` full memory
    rows across the wire on every job start / progress tick.
    """
    scopes: list[list[str] | None] = list(observation_scopes) if observation_scopes else [None]
    return await get_memories().count_unconsolidated(
        conn=conn, fq_table=fq_table, bank_id=bank_id, fact_types=fact_types, scopes=scopes, limit=_COUNT_LIMIT
    )


def _as_op_uuid(operation_id: str | uuid.UUID) -> uuid.UUID:
    return uuid.UUID(operation_id) if isinstance(operation_id, str) else operation_id


async def _persist_pending_refresh_tags(conn, operation_id: str, new_tags: list[str]) -> None:
    """Union ``new_tags`` into the consolidation op's durable ``pending_refresh_tags``.

    Called inside each batch's witness transaction, so the tags of an
    already-consolidated batch are durable the instant that batch is — a mid-round
    worker crash no longer loses them. On retry the op re-reads ``task_payload`` and the
    final round still refreshes those models (#3411); without this, a crash after batch 1
    committed but before the round finished would drop batch 1's tags, because the retry
    skips its now-consolidated rows and never re-collects them. ``SELECT ... FOR UPDATE``
    serialises the concurrent batches of one op so their unions don't clobber each other.
    """
    op_uuid = _as_op_uuid(operation_id)
    row = await conn.fetchrow(
        f"SELECT task_payload FROM {fq_table('async_operations')} WHERE operation_id = $1 FOR UPDATE",
        op_uuid,
    )
    if row is None:
        return
    payload = row["task_payload"]
    payload = json.loads(payload) if isinstance(payload, str) else (payload or {})
    existing = set(payload.get("pending_refresh_tags") or [])
    merged = existing | set(new_tags)
    if merged == existing:
        return
    payload["pending_refresh_tags"] = sorted(merged)
    await conn.execute(
        f"UPDATE {fq_table('async_operations')} SET task_payload = $1::jsonb, updated_at = now() "
        f"WHERE operation_id = $2",
        json.dumps(payload),
        op_uuid,
    )


async def _read_pending_refresh_tags(pool, operation_id: str) -> set[str]:
    """Read the op's durably-accumulated ``pending_refresh_tags`` (crash-safe source of
    truth for the final-round flush)."""
    async with acquire_with_retry(pool) as conn:
        row = await conn.fetchrow(
            f"SELECT task_payload FROM {fq_table('async_operations')} WHERE operation_id = $1",
            _as_op_uuid(operation_id),
        )
    if row is None:
        return set()
    payload = row["task_payload"]
    payload = json.loads(payload) if isinstance(payload, str) else (payload or {})
    return set(payload.get("pending_refresh_tags") or [])


async def run_consolidation_job(
    memory_engine: "MemoryEngine",
    bank_id: str,
    request_context: "RequestContext",
    operation_id: str | None = None,
    observation_scopes: list[list[str]] | None = None,
    pending_refresh_tags: list[str] | None = None,
    caller_requested: bool = False,
) -> dict[str, Any]:
    """
    Run consolidation job for a bank.

    This is called after retain operations to consolidate new memories into mental models.

    Args:
        memory_engine: MemoryEngine instance
        bank_id: Bank identifier
        request_context: Request context for authentication
        operation_id: Optional operation ID for tracking
        observation_scopes: Optional list of tag scopes. When provided, only
            unconsolidated memories whose tags contain all tags in at least one
            scope are processed.
        pending_refresh_tags: Tags of memories consolidated by earlier rounds of this
            round-limited chain, carried through the re-queue so the final round can
            refresh every affected mental model exactly once (#3411).
        caller_requested: True for a chain started by an explicit ``/consolidate`` call,
            which drains the whole backlog even when ``enable_auto_consolidation`` is off.

    Returns:
        Dict with consolidation results
    """
    # Resolve bank-specific config with hierarchical overrides
    config = await memory_engine._config_resolver.resolve_full_config(bank_id, request_context)
    # A remote policy edit must take effect on the next job even with a warm worker
    # cache. Only the correctness gate opts out of the ordinary config's TTL.
    policy_config = await memory_engine._config_resolver.resolve_full_config(
        bank_id,
        request_context,
        cached=False,
        fail_closed=True,
        allow_missing_bank=True,
    )
    config = replace(config, llm_language_integrity=policy_config.llm_language_integrity)

    # Build a configured LLM wrapper that applies per-bank settings (e.g. safety settings)
    # to every call without leaking across operations.
    llm_config = memory_engine._consolidation_llm_config.with_config(config, bank_id=bank_id, operation="consolidation")

    # Bind the operation trace context for the whole run so the create/update DB
    # sites (deep inside _process_memory_batch) can accumulate the observations
    # this consolidation produced and the source memories it consumed onto the
    # trace — flushed onto every trace row on exit by attach_memory_ids.
    trace_ctx = trace_context_of(llm_config)
    trace_token = set_trace_context(trace_ctx) if trace_ctx is not None else None
    # One run per consolidation, whichever way it started: a queued task, or run inline.
    with timed_operation("consolidation", bank_id), track_observation_changes() as observation_changes:
        try:
            return await _run_consolidation_job(
                memory_engine,
                bank_id,
                request_context,
                config,
                llm_config,
                operation_id,
                observation_scopes,
                pending_refresh_tags,
                caller_requested,
            )
        finally:
            if trace_token is not None:
                reset_trace_context(trace_token)
                # Fire-and-forget: patched on a background task, off the consolidation
                # critical path.
                memory_engine._llm_recorder.attach_memory_ids(trace_ctx)
            # Also on failure: every batch that got this far committed its writes.
            await record_consolidation_events(memory_engine._backend, bank_id, observation_changes, operation_id)


async def _run_consolidation_job(
    memory_engine: "MemoryEngine",
    bank_id: str,
    request_context: "RequestContext",
    config: Any,
    llm_config: Any,
    operation_id: str | None = None,
    observation_scopes: list[list[str]] | None = None,
    pending_refresh_tags: list[str] | None = None,
    caller_requested: bool = False,
) -> dict[str, Any]:
    """Core consolidation flow. See ``run_consolidation_job`` for the public entrypoint."""
    perf = ConsolidationPerfLog(bank_id)
    max_memories_per_batch = config.consolidation_batch_size
    max_memories_per_round = config.consolidation_max_memories_per_round
    schema_correction_budget = _SchemaCorrectionBudget(
        max_memories_per_round,
        getattr(config, "consolidation_round_correction_budget", None),
    )
    llm_batch_size = max(1, config.consolidation_llm_batch_size)
    fair_group_selection = bool(getattr(config, "consolidation_fair_group_selection", False))

    # Check if consolidation is enabled
    if not config.enable_observations:
        logger.debug(f"Consolidation disabled for bank {bank_id}")
        return {"status": "disabled", "bank_id": bank_id}

    pool = memory_engine._backend

    # Get bank profile
    async with acquire_with_retry(pool) as conn:
        t0 = time.perf_counter()
        bank_row = await conn.fetchrow(
            f"""
            SELECT bank_id, name
            FROM {fq_table("banks")}
            WHERE bank_id = $1
            """,
            bank_id,
        )

        if not bank_row:
            logger.warning(f"Bank {bank_id} not found for consolidation")
            return {"status": "bank_not_found", "bank_id": bank_id}

        perf.record_timing("fetch_bank", time.perf_counter() - t0)

        # Count total unconsolidated memories for progress logging — through the store.
        total_count = await _count_unconsolidated_rows(conn, bank_id, ["experience", "world"], observation_scopes)

    if total_count == 0:
        logger.debug(f"No new memories to consolidate for bank {bank_id}")
        return {"status": "no_new_memories", "bank_id": bank_id, "memories_processed": 0}

    logger.info(f"[CONSOLIDATION] bank={bank_id} total_unconsolidated={_fmt_pending(total_count)}")
    perf.log(f"[1] Found {_fmt_pending(total_count)} pending memories to consolidate")

    # Initial durable progress snapshot so an operator polling the operation status
    # API sees the job has started and how much work it found, before the first batch
    # of LLM work completes (which can take minutes on a dense bank). Uses the same
    # "consolidating" stage as the per-batch heartbeat so the operator sees a single
    # phase advancing 0/N -> N/N rather than an opaque "scanning" -> "processing" hop.
    set_stage("consolidation.consolidating")
    await memory_engine._write_operation_progress(operation_id, stage="consolidating", processed=0, total=total_count)

    async def _count_unconsolidated() -> int:
        """Re-count memories still pending consolidation in this job's scope.

        ``total_count`` is a point-in-time estimate from job start; memories retained
        while consolidation runs get picked up by later fetches, so processed can pass
        it. When that happens we re-count to report a real total (processed + remaining)
        instead of pinning the bar at 100%."""
        async with acquire_with_retry(pool) as count_conn:
            return await _count_unconsolidated_rows(count_conn, bank_id, ["experience", "world"], observation_scopes)

    async def _progress_total(processed: int) -> int:
        # Cheap path: while we're still within the start-of-job estimate it's exact, so
        # no extra query. Only re-count once the estimate is exhausted (≈the final batch
        # normally, or repeatedly only if memories keep arriving mid-run).
        if processed < total_count:
            return total_count
        return processed + await _count_unconsolidated()

    # Process each memory with individual commits for crash recovery
    stats: dict[str, int] = {
        "memories_processed": 0,
        "observations_created": 0,
        "observations_updated": 0,
        "observations_merged": 0,
        "observations_deleted": 0,
        "actions_executed": 0,
        "skipped": 0,
        "memories_deferred": 0,
        "memories_failed": 0,
        # LLM batch attempts that raised, including those a retry or the adaptive bisection
        # later rescued. `memories_failed` counts only facts left stuck, so it reads 0 for
        # a run that discarded every response it got (#4151, #4152). One batch call can
        # contribute several attempts, so this is not bounded by the batch count.
        "llm_batch_failures": 0,
        # Creates/updates the model wrote whose source_fact_ids matched no fact in their
        # batch, so they were discarded unapplied (#5273).
        "unresolved_actions": 0,
    }

    # Track all unique tags from consolidated memories for mental model refresh filtering
    consolidated_tags: set[str] = set()

    round_limit_enabled = max_memories_per_round > 0
    round_remaining = max_memories_per_round if round_limit_enabled else float("inf")
    hit_round_limit = False

    llm_batch_num = 0
    # Cumulative counters across the whole job, shared by the per-batch log and the
    # durable progress snapshot so both report processed/total (and observation
    # tallies) under parallelism. Mutable container so the inner closure can update
    # without a `nonlocal`.
    cumulative_progress = {
        "processed": 0,
        "observations_created": 0,
        "observations_updated": 0,
        "observations_merged": 0,
        "observations_deleted": 0,
        "memories_failed": 0,
    }
    # Facts whose lane conflict retries were exhausted remain eligible for a later
    # job, but must not be fetched repeatedly by this job.
    deferred_memory_ids: set[str] = set()
    while True:
        # Cap fetch size by remaining round budget
        fetch_limit = (
            min(max_memories_per_batch, int(round_remaining)) if round_limit_enabled else max_memories_per_batch
        )

        # Fetch next batch of unconsolidated memories — through the store, so a store that
        # keeps its rows outside Postgres is read too. With fair group selection on (and no
        # job-level scope filter), the fetch spreads across scope groups instead of taking
        # the oldest facts overall; it falls back to the strict fetch where unsupported.
        async with acquire_with_retry(pool) as conn:
            lane_parallelism = _effective_lane_parallelism(
                max(1, getattr(config, "consolidation_lane_llm_parallelism", 1)), conn, bank_id
            )
            t0 = time.perf_counter()
            memories = None
            if fair_group_selection and not observation_scopes:
                memories = await _fetch_fair_unconsolidated_rows(
                    conn,
                    bank_id,
                    ["experience", "world"],
                    fetch_limit,
                    _fair_group_cap(fetch_limit, config.consolidation_llm_parallelism),
                    deferred_memory_ids,
                )
            if memories is None:
                memories = await _fetch_unconsolidated_rows(
                    conn,
                    bank_id,
                    ["experience", "world"],
                    fetch_limit,
                    observation_scopes,
                    deferred_memory_ids,
                    llm_parallelism=(
                        max(1, config.consolidation_llm_parallelism)
                        if fair_group_selection and not observation_scopes
                        else 1
                    ),
                )
            perf.record_timing("fetch_memories", time.perf_counter() - t0)

        if not memories:
            break  # No more unconsolidated memories
        if deferred_memory_ids:
            memories = [m for m in memories if str(m["id"]) not in deferred_memory_ids]
            if not memories:
                # The fetch predicate intentionally remains unchanged so deferred
                # facts stay eligible for a later job; stop this job once its current
                # fetch contains no new work.
                break

        # Group memories by target observation scope before batching — security
        # requirement: memories targeting different scopes must never share an
        # LLM call. See _consolidation_batch_key for why that's scope, not raw
        # tags: a memory requesting observation_scopes="shared" (or another
        # single-scope override) targets a scope that can differ from its own
        # tags, and must only batch with peers naming that same scope (#3924).
        tag_groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
        for m in memories:
            tag_key = _consolidation_batch_key(m)
            tag_groups.setdefault(tag_key, []).append(dict(m))

        # Split each tag group into LLM batches respecting llm_batch_size, keeping
        # the group boundary intact so the dispatcher can parallelise across
        # distinct groups while running each group's batches serially.
        grouped_batches: list[list[list[dict[str, Any]]]] = []
        for group in tag_groups.values():
            grouped_batches.append([group[i : i + llm_batch_size] for i in range(0, len(group), llm_batch_size)])

        # Compute each group's union write-scope set. Used below to acquire
        # per-scope locks: any two groups whose write-scope sets share a scope S
        # will serialise on the lock for S, leaving truly disjoint groups to run
        # concurrently. We union over every memory because per-memory
        # observation_scopes can differ within a group.
        group_scopes: list[list[frozenset[str]]] = []
        for batches in grouped_batches:
            scopes: set[frozenset[str]] = set()
            for batch in batches:
                for memory in batch:
                    scopes.update(_resolve_write_scopes(memory))
            group_scopes.append(sorted(scopes, key=_scope_sort_key))

        async def _process_one_llm_batch(
            llm_batch_local: list[dict[str, Any]],
            batch_num_local: int,
            apply_locks: list[asyncio.Lock] | None = None,
            apply_turn: tuple[asyncio.Event, asyncio.Event] | None = None,
        ) -> _BatchDeltas:
            """Process one LLM batch independently. Returns local deltas + cancelled flag.

            Each batch records timings/llm-call counters into its OWN
            ``ConsolidationPerfLog`` so the per-batch log line reflects only
            this batch's work — not interleaved timings from concurrent batches
            sharing the global ``perf``. The local perf is merged into the
            job-level ``perf`` once at the end so the final summary still totals
            everything.
            """
            llm_batch_start = time.perf_counter()
            batch_perf = ConsolidationPerfLog(bank_id)
            stale_retry_count = 0

            local_tags: set[str] = set()
            for memory in llm_batch_local:
                memory_tags = memory.get("tags") or []
                if memory_tags:
                    local_tags.update(memory_tags)

            async def _process_with_stale_retries(
                sub_batch: list[dict[str, Any]],
                *,
                mark_ids: list[Any] | None,
                tags_override: list[str] | None = None,
                reaskable_ids: set[str] | None = None,
            ) -> tuple[list[dict[str, Any]], int, bool]:
                # The lane turn remains owned by this batch until the caller's
                # finally block advances it, so every retry recalls and prepares
                # against the state committed by the preceding lane batch.
                # Timings accumulate across attempts; identify stale replays in
                # the batch log rather than presenting their cost as one attempt.
                nonlocal stale_retry_count
                for attempt in range(3):
                    try:
                        return await _process_memory_batch(
                            pool=cast("DatabaseBackend", pool),
                            memory_engine=memory_engine,
                            llm_config=llm_config,
                            bank_id=bank_id,
                            memories=sub_batch,
                            request_context=request_context,
                            perf=batch_perf,
                            config=config,
                            obs_tags_override=tags_override,
                            mark_consolidated_ids=mark_ids,
                            reaskable_ids=reaskable_ids,
                            apply_locks=apply_locks,
                            apply_turn=apply_turn,
                            schema_correction_budget=schema_correction_budget,
                        )
                    except _StaleConsolidationReference:
                        if attempt == 2:
                            raise
                        stale_retry_count += 1
                        logger.warning(
                            "[CONSOLIDATION] stale prepared reference for batch %s; recalling and retrying (%s/2)",
                            batch_num_local,
                            attempt + 1,
                        )

            # Adaptive splitting: on LLM failure, halve the sub-batch and retry,
            # down to batch_size=1. Only if a single-memory batch still fails is
            # the memory marked with consolidation_failed_at.
            all_results: list[dict[str, Any]] = []
            committed_scope_results: list[dict[str, Any]] = []
            all_deleted = 0
            succeeded_ids: list[Any] = []
            failed_ids: list[Any] = []
            pending_conflicts: set[str] = set()

            pending: list[list[dict[str, Any]]] = [llm_batch_local]
            # How many extra looks each fact has had (see below): at most two.
            reasked: dict[str, int] = {}
            while pending:
                sub_batch = pending.pop(0)

                # Defence in depth. Everything below writes the sub-batch at ONE
                # resolved scope, read off ``sub_batch[0]``. If a memory with a
                # different scope ever reaches this batch — a regression in
                # ``_consolidation_batch_key``, or in how groups are split into
                # batches — that single read stamps one memory's scope onto
                # another's observation: an untagged, globally recallable
                # observation built from a tagged fact, or a dropped override
                # (#3953). So verify the invariant against the scopes the pass
                # loop will actually write, independently of the grouping key,
                # and split instead of trusting it. The cost in the case that
                # must never happen is one extra LLM call.
                if len(sub_batch) > 1:
                    by_scope: dict[tuple[tuple[str, ...], ...], list[dict[str, Any]]] = {}
                    for m in sub_batch:
                        by_scope.setdefault(_batch_scope_signature(m), []).append(m)
                    if len(by_scope) > 1:
                        logger.error(
                            f"[CONSOLIDATION] bank={bank_id} sub-batch of {len(sub_batch)} memories mixes"
                            f" {len(by_scope)} observation scopes {sorted(by_scope)} — splitting it."
                            " LLM batches must be scope-homogeneous; this is a grouping bug."
                        )
                        pending[0:0] = list(by_scope.values())
                        continue

                # No connection is held across the batch: recall, the main LLM call, the
                # per-action embeds, and dedup adjudication all run connection-free. Only then
                # does the sub-batch take one connection and write everything that LLM response
                # decided — observations and consolidated_at stamps alike — in one transaction.
                obs_tags_list = _resolve_obs_tags_list(sub_batch[0]) if sub_batch else None

                sub_deleted: int = 0
                sub_llm_failed = False
                sub_ids = [m["id"] for m in sub_batch]
                reaskable = {str(i) for i in sub_ids if reasked.get(str(i), 0) < 2} if len(sub_batch) > 1 else set()
                sub_results: list[dict[str, Any]] = []
                try:
                    if obs_tags_list:
                        pending_pass_ids: set[str] = set()
                        for pass_index, obs_tags in enumerate(obs_tags_list):
                            # A memory consolidated at several tag scopes gets one LLM call per
                            # scope; the ``consolidated_at`` stamp belongs to the last of them, so
                            # an earlier scope's write and the stamp never commit apart (#3876).
                            is_final_pass = pass_index == len(obs_tags_list) - 1
                            pass_results, pass_deleted, pass_failed = await _process_with_stale_retries(
                                sub_batch,
                                mark_ids=(
                                    [mid for mid in sub_ids if str(mid) not in pending_pass_ids]
                                    if is_final_pass
                                    else None
                                ),
                                tags_override=obs_tags,
                                reaskable_ids=reaskable
                                - {
                                    str(m["id"]) for m, r in zip(sub_batch, sub_results) if r.get("action") != "skipped"
                                },
                            )
                            sub_deleted += pass_deleted
                            pending_pass_ids.update(
                                str(mid)
                                for mid, result in zip(sub_ids, pass_results)
                                if result.get("reason") == "invalid_references_pending"
                            )
                            if pass_failed:
                                # Stop the remaining scopes: the sub-batch is going to be bisected
                                # and re-run in full. Earlier scope writes already committed
                                # and are retained in the action accounting below.
                                sub_llm_failed = True
                                break
                            if not sub_results:
                                sub_results = pass_results
                            else:
                                for i, (existing, new) in enumerate(zip(sub_results, pass_results)):
                                    if existing.get("action") == "skipped":
                                        # The last scope's skip reason wins, so whether a fact is
                                        # re-asked is what the stamping (final) pass decided (#7026).
                                        sub_results[i] = new
                                    elif new.get("action") != "skipped":
                                        # One fact acted on at several scopes: add up what each scope did.
                                        counts = {
                                            kind: existing.get(kind, int(existing.get("action") == kind))
                                            + new.get(kind, int(new.get("action") == kind))
                                            for kind in ("created", "updated", "merged")
                                        }
                                        sub_results[i] = {
                                            "action": "multiple",
                                            **counts,
                                            "total_actions": sum(counts.values()),
                                        }
                    else:
                        sub_results, sub_deleted, sub_llm_failed = await _process_with_stale_retries(
                            sub_batch, mark_ids=sub_ids, reaskable_ids=reaskable
                        )

                except (_StaleConsolidationReference, _RoundCorrectionBudgetExhausted) as exc:
                    # Earlier scopes committed independently; exhaustion must not
                    # erase their DELETE accounting when this leaf stays pending.
                    all_deleted += sub_deleted
                    committed_scope_results.extend(sub_results)
                    # No stamp or failure marker: leave these facts for a later job.
                    # This batch's ordered apply turn still advances in the dispatch
                    # finally block, allowing the remaining batches to drain.
                    pending_conflicts.update(str(mem_id) for mem_id in sub_ids)
                    logger.warning(
                        "[CONSOLIDATION] bank=%s batch=%s %s exhausted; leaving %s facts pending",
                        bank_id,
                        batch_num_local,
                        "round correction budget"
                        if isinstance(exc, _RoundCorrectionBudgetExhausted)
                        else "stale conflict retries",
                        len(sub_ids),
                    )
                    continue
                except (GeneratedLanguageMismatch, _InvalidConsolidationReferences):
                    # Deterministic rejection is content-local, not an outage. Reuse
                    # bounded bisection and the existing durable failed-fact lifecycle:
                    # isolate bad facts, preserve their sources, and drain later work.
                    # Detector/infrastructure failures still propagate without holding
                    # an entire bank's healthy facts.
                    sub_llm_failed = True
                all_deleted += sub_deleted
                if obs_tags_list and sub_llm_failed:
                    # Earlier scope passes committed independently. A later
                    # failure retries the facts but must not erase their writes
                    # from this job's action counters.
                    committed_scope_results.extend(sub_results)

                if sub_llm_failed and len(sub_batch) > 1:
                    mid = len(sub_batch) // 2
                    logger.warning(
                        f"[CONSOLIDATION] bank={bank_id} LLM failed for sub-batch of {len(sub_batch)},"
                        f" splitting into {mid}/{len(sub_batch) - mid}"
                    )
                    pending[0:0] = [sub_batch[:mid], sub_batch[mid:]]
                elif sub_llm_failed:
                    failed_ids.append(sub_batch[0]["id"])
                    all_results.append({"action": "failed"})
                    logger.warning(
                        f"[CONSOLIDATION] bank={bank_id} LLM failed for single memory"
                        f" {sub_batch[0]['id']}, marking consolidation_failed_at"
                    )
                else:
                    uncovered = []
                    for memory, result in zip(sub_batch, sub_results):
                        mid = str(memory["id"])
                        if result.get("reason") == "invalid_references_pending" or (
                            obs_tags_list and mid in pending_pass_ids
                        ):
                            uncovered.append(memory)
                            if obs_tags_list:
                                committed_scope_results.append(result)
                    if len(sub_batch) == 1 and uncovered:
                        # Indivisible, persistently mis-cited leaf.
                        failed_ids.append(sub_batch[0]["id"])
                        all_results.append({"action": "failed"})
                    elif uncovered:
                        if len(uncovered) == len(sub_batch):
                            midpoint = len(uncovered) // 2
                            pending[0:0] = [uncovered[:midpoint], uncovered[midpoint:]]
                        else:
                            pending.insert(0, uncovered)
                    # A fact the response never acted on, in a batch, is as likely an oversight as
                    # a judgement (a small model handles seven of eight facts and forgets the
                    # eighth), so the facts it left are asked again together, in a smaller batch;
                    # one that batch forgets too gets a last call of its own. Skipped while alone
                    # is the model's answer (chatter) and is never re-asked. The batch left these
                    # facts unstamped (``reaskable``): stamping them with the first response is what
                    # let a failed or cut-off re-ask leave them "consolidated" with nothing (#7026).
                    ignored = (
                        [
                            m
                            for m, r in zip(sub_batch, sub_results)
                            if r.get("reason") == "no_durable_knowledge"
                            and str(m["id"]) in reaskable
                            and not (obs_tags_list and str(m["id"]) in pending_pass_ids)
                        ]
                        if len(sub_batch) > 1
                        else []
                    )
                    ignored_ids = {str(m["id"]) for m in ignored}
                    for m, r in zip(sub_batch, sub_results):
                        if str(m["id"]) not in ignored_ids and m not in uncovered:
                            succeeded_ids.append(m["id"])
                            all_results.append(r)
                    if ignored:
                        logger.info(
                            f"[CONSOLIDATION] bank={bank_id} response left {len(ignored)}/{len(sub_batch)}"
                            " facts unaddressed; re-asking them"
                        )
                        first = [m for m in ignored if str(m["id"]) not in reasked]
                        again = [m for m in ignored if str(m["id"]) in reasked]
                        for fid in ignored_ids:
                            reasked[fid] = reasked.get(fid, 0) + 1
                        pending[0:0] = ([first] if first else []) + [[m] for m in again]

            # The successful sub-batches stamped their own ``consolidated_at`` inside the
            # transaction that wrote their observations (#3876) — a stamp and the writes it
            # accounts for must never commit apart. What is left here is the failed ids, which
            # have no writes to share a transaction with, and the refresh tags. Marking goes
            # through the store so the flag lands wherever the source facts live. ONE short
            # transaction, with no LLM work inside it: the sub-batch loop above must not hold a
            # Postgres connection across its LLM calls.
            async with acquire_with_retry(pool) as conn:
                store = get_memories()
                now = datetime.now(timezone.utc)
                if failed_ids:
                    await store.mark_consolidated(
                        conn=conn,
                        fq_table=fq_table,
                        bank_id=bank_id,
                        unit_ids=[str(mem_id) for mem_id in failed_ids],
                        when=now,
                        failed=True,
                    )
                async with conn.transaction():
                    # Persist this batch's mental-model refresh tags atomically with the
                    # witness, so they share the batch's fate: durable iff the batch is
                    # (#3411). Only the succeeded source facts — the ones just marked
                    # consolidated — contribute a tag. (Store-owned: no witness, so this is a
                    # plain best-effort write; a missed tag only defers a mental-model refresh.)
                    if operation_id and succeeded_ids:
                        succeeded_set = {str(mem_id) for mem_id in succeeded_ids}
                        batch_tags = sorted(
                            {t for m in llm_batch_local if str(m["id"]) in succeeded_set for t in (m.get("tags") or [])}
                        )
                        if batch_tags:
                            await _persist_pending_refresh_tags(conn, operation_id, batch_tags)

            cancelled_local = False
            if operation_id and not await memory_engine._check_op_alive(operation_id):
                logger.info(f"[CONSOLIDATION] bank={bank_id} operation {operation_id} cancelled, stopping early")
                cancelled_local = True

            # Per-batch local stats; merged into outer state once, serially,
            # after dispatch completes.
            local_stats: dict[str, int] = {
                "memories_processed": 0,
                "observations_created": 0,
                "observations_updated": 0,
                "observations_merged": 0,
                "observations_deleted": all_deleted,
                "actions_executed": 0,
                "skipped": 0,
                "memories_deferred": len(pending_conflicts),
                "memories_failed": 0,
            }
            for result_index, result in enumerate([*committed_scope_results, *all_results]):
                terminal_result = result_index >= len(committed_scope_results)
                if result.get("reason") == "invalid_references_pending":
                    if terminal_result:
                        local_stats["memories_deferred"] += 1
                    continue
                if terminal_result:
                    local_stats["memories_processed"] += 1
                action = result.get("action")
                if action == "created":
                    local_stats["observations_created"] += 1
                    local_stats["actions_executed"] += 1
                elif action == "updated":
                    local_stats["observations_updated"] += 1
                    local_stats["actions_executed"] += 1
                elif action == "merged":
                    local_stats["observations_merged"] += 1
                    local_stats["actions_executed"] += 1
                elif action == "multiple":
                    local_stats["observations_created"] += result.get("created", 0)
                    local_stats["observations_updated"] += result.get("updated", 0)
                    local_stats["observations_merged"] += result.get("merged", 0)
                    local_stats["actions_executed"] += result.get("total_actions", 0)
                elif action == "skipped":
                    if terminal_result:
                        local_stats["skipped"] += 1
                elif action == "failed":
                    local_stats["memories_failed"] += 1

            # Maintain the cumulative-progress indicator under parallelism:
            # increment shared counters and snapshot under the same statements so
            # the snapshot includes this batch. No await between the reads and
            # writes, so single-threaded asyncio gives us atomicity for free —
            # no lock needed.
            cumulative_progress["processed"] += local_stats["memories_processed"]
            cumulative_progress["observations_created"] += local_stats["observations_created"]
            cumulative_progress["observations_updated"] += local_stats["observations_updated"]
            cumulative_progress["observations_merged"] += local_stats["observations_merged"]
            cumulative_progress["observations_deleted"] += local_stats["observations_deleted"]
            cumulative_progress["memories_failed"] += local_stats["memories_failed"]
            cum_processed = cumulative_progress["processed"]
            cum_snapshot = dict(cumulative_progress)

            # Per-batch log uses batch_perf so timings/llm-calls/tokens reflect
            # only this batch's own work, even when other batches are running
            # concurrently under parallelism > 1. ``processed=`` is the
            # cumulative count across all batches that have finished so far in
            # this job (monotonic, may be reported out of strict batch-number
            # order under parallelism).
            llm_batch_time = time.perf_counter() - llm_batch_start
            timing_parts = [
                f"{key}={batch_perf.timings[key]:.3f}s"
                for key in ("recall", "llm", "embedding", "db_write")
                if key in batch_perf.timings
            ]
            input_tokens = int(batch_perf.total_prompt_chars / 4)
            logger.info(
                f"[CONSOLIDATION] bank={bank_id} llm_batch #{batch_num_local}"
                f" ({len(llm_batch_local)} memories, {batch_perf.llm_calls} llm calls)"
                f" | processed={cum_processed}/{_fmt_pending(total_count)}"
                f" | {', '.join(timing_parts)}"
                + (f" stale_retries={stale_retry_count}" if stale_retry_count else "")
                + f" | created={local_stats['observations_created']}"
                f" updated={local_stats['observations_updated']}"
                f" skipped={local_stats['skipped']} deferred={local_stats['memories_deferred']}"
                + (f" failed={local_stats['memories_failed']}" if local_stats["memories_failed"] else "")
                + f" | input_tokens=~{input_tokens}"
                f" | avg={llm_batch_time / max(1, len(llm_batch_local)):.3f}s/memory"
            )

            # Durable progress snapshot per LLM batch — this is the heartbeat an
            # operator polls. The whole fetched batch is processed inside one outer
            # round, so a round-boundary write would sit at the pre-round count for
            # the entire (often minutes-long) LLM phase; writing here advances
            # processed/total as each batch commits. set_stage mirrors it for the
            # live worker log.
            set_stage(f"consolidation.llm_batch.{batch_num_local}")
            await memory_engine._write_operation_progress(
                operation_id,
                stage="consolidating",
                processed=cum_processed,
                total=await _progress_total(cum_processed),
                detail={
                    "observations_created": cum_snapshot["observations_created"],
                    "observations_updated": cum_snapshot["observations_updated"],
                    "observations_merged": cum_snapshot["observations_merged"],
                    "observations_deleted": cum_snapshot["observations_deleted"],
                    "memories_failed": cum_snapshot["memories_failed"],
                },
            )

            # Fold batch counters into the job-level perf so the final summary
            # (perf.flush) totals every batch correctly. Safe without a lock —
            # ConsolidationPerfLog.merge_from is a series of += on Python ints
            # and floats with no intervening awaits, so single-threaded asyncio
            # gives us atomicity.
            perf.merge_from(batch_perf)

            return _BatchDeltas(
                stats=local_stats, tags=local_tags, cancelled=cancelled_local, pending_ids=pending_conflicts
            )

        # Number every batch up front so log line numbering is deterministic
        # regardless of dispatch order under parallelism. Each group keeps its own
        # (batch, number) list so it can be processed as one serial unit.
        numbered_groups: list[list[tuple[list[dict[str, Any]], int]]] = []
        for batches in grouped_batches:
            numbered: list[tuple[list[dict[str, Any]], int]] = []
            for b in batches:
                llm_batch_num += 1
                numbered.append((b, llm_batch_num))
            numbered_groups.append(numbered)

        async def _process_tag_group(
            group_batches: list[tuple[list[dict[str, Any]], int]],
        ) -> list[_BatchDeltas]:
            # Batches within a group share a tag set and observation scope, so
            # they MUST run serially. Stop early if the op was cancelled mid-group.
            deltas: list[_BatchDeltas] = []
            for b, n in group_batches:
                d = await _process_one_llm_batch(b, n)
                deltas.append(d)
                if d.cancelled:
                    break
            return deltas

        llm_parallelism = max(1, config.consolidation_llm_parallelism)

        if lane_parallelism > 1:
            # One lock per write scope serializes only the DB apply transaction. LLM
            # recall/preparation remains concurrent, and each lane's apply order is
            # deterministic by the numbered batch sequence.
            sem = asyncio.Semaphore(llm_parallelism)
            scope_locks: defaultdict[frozenset[str], asyncio.Lock] = defaultdict(asyncio.Lock)

            async def _run_lane_batch(
                group: list[tuple[list[dict[str, Any]], int]],
                scopes: list[frozenset[str]],
            ) -> list[_BatchDeltas]:
                lane_sem = asyncio.Semaphore(lane_parallelism)
                ready_events = [asyncio.Event() for _ in group]
                admission_events = [asyncio.Event() for _ in group]
                if ready_events:
                    ready_events[0].set()
                    admission_events[0].set()
                tasks = []
                for index, (batch, batch_num) in enumerate(group):
                    next_event = ready_events[index + 1] if index + 1 < len(ready_events) else asyncio.Event()
                    tasks.append(
                        _run_lane_batch_item(
                            batch,
                            batch_num,
                            scopes,
                            (ready_events[index], next_event),
                            lane_sem,
                            (
                                admission_events[index],
                                admission_events[index + 1] if index + 1 < len(admission_events) else asyncio.Event(),
                            ),
                        )
                    )
                return await _gather_or_cancel(tasks)

            release_tasks: set[asyncio.Task[None]] = set()

            async def _run_lane_batch_item(
                batch: list[dict[str, Any]],
                batch_num: int,
                scopes: list[frozenset[str]],
                apply_turn: tuple[asyncio.Event, asyncio.Event],
                lane_sem: asyncio.Semaphore,
                admission_turn: tuple[asyncio.Event, asyncio.Event],
            ) -> _BatchDeltas:
                try:
                    # Admit contenders in batch order. Otherwise a later task could
                    # occupy both lane slots waiting for its apply turn while an
                    # earlier task still waits for a slot, deadlocking the lane.
                    await admission_turn[0].wait()
                    async with lane_sem:
                        admission_turn[1].set()
                        # Waiting on a busy lane never holds a global slot.
                        async with sem:
                            return await _process_one_llm_batch(
                                batch,
                                batch_num,
                                [scope_locks[scope] for scope in scopes],
                                apply_turn,
                            )
                finally:
                    # A failed/action-free batch (including bisections and retries)
                    # may finish preparation before its predecessor has applied.
                    # Chain its successor to the predecessor even on cancellation:
                    # awaiting here in a cancelled task would break the chain.
                    if apply_turn[0].is_set():
                        apply_turn[1].set()
                    else:

                        async def release_after_predecessor() -> None:
                            await apply_turn[0].wait()
                            apply_turn[1].set()

                        release_task = asyncio.create_task(release_after_predecessor())
                        release_tasks.add(release_task)
                        release_task.add_done_callback(release_tasks.discard)

            group_results = await _gather_or_cancel(
                [_run_lane_batch(group, scopes) for group, scopes in zip(numbered_groups, group_scopes)]
            )
            batch_results = [delta for group in group_results for delta in group]
            any_cancelled = any(delta.cancelled for delta in batch_results)
        elif llm_parallelism > 1 and len(numbered_groups) > 1:
            sem = asyncio.Semaphore(llm_parallelism)
            # Per-scope async locks shared across all parallel groups in this
            # fetch iteration. Each group acquires locks for every scope it will
            # write to, in _scope_sort_key order (deadlock-free). Groups with
            # disjoint scope sets never contend; any overlap serialises on the
            # overlapping scopes — covering combined / per_tag / all_combinations
            # / explicit-list modes uniformly without operator opt-in.
            scope_locks: defaultdict[frozenset[str], asyncio.Lock] = defaultdict(asyncio.Lock)

            async def _run_group(
                group_batches: list[tuple[list[dict[str, Any]], int]],
                scopes: list[frozenset[str]],
            ) -> list[_BatchDeltas]:
                async with sem:
                    async with AsyncExitStack() as stack:
                        for s in scopes:
                            await stack.enter_async_context(scope_locks[s])
                        return await _process_tag_group(group_batches)

            group_results = await _gather_or_cancel([_run_group(g, s) for g, s in zip(numbered_groups, group_scopes)])
            batch_results: list[_BatchDeltas] = [d for gd in group_results for d in gd]
            any_cancelled = any(d.cancelled for d in batch_results)
        else:
            batch_results = []
            any_cancelled = False
            for g in numbered_groups:
                group_deltas = await _process_tag_group(g)
                batch_results.extend(group_deltas)
                if any(d.cancelled for d in group_deltas):
                    any_cancelled = True
                    break

        # Merge per-batch deltas into outer state — serial, post-dispatch, so
        # concurrent batches cannot race on the shared counters / tag set.
        for d in batch_results:
            for k, v in d.stats.items():
                stats[k] = stats.get(k, 0) + v
            consolidated_tags.update(d.tags)
            deferred_memory_ids.update(d.pending_ids)

        if any_cancelled:
            return {"status": "cancelled", "bank_id": bank_id, **stats, **schema_correction_budget.result_stats()}

        # Update round budget after processing this DB fetch batch
        if round_limit_enabled:
            round_remaining -= len(memories)
            if round_remaining <= 0:
                hit_round_limit = True
                break

    # Re-submit consolidation if we hit the round limit and there's likely more work.
    # Any failure here must propagate: swallowing it (the prior behavior) leaves the
    # bank with backlog and no queued work — silently stuck — because the outer op
    # gets marked completed in the success path. Letting the exception bubble up to
    # execute_task's retry handler means the op is retried with backoff; on retry the
    # consolidator skips already-consolidated rows via the consolidated_at filter and
    # picks up the remainder. Issue #1842.
    # The affected-tag union for the whole round-limited chain. Refresh fires once, when
    # the backlog has fully drained (the final round), not once per round — a model's
    # memories can straddle rounds, and gating on the final round alone (the prior
    # behaviour) dropped every model consolidated earlier because the final round's tags
    # no longer named them (#3411). The union is durable: each batch writes its tags into
    # the op's ``task_payload`` in its own transaction (crash-safe), and the re-queue threads
    # the accumulated set forward to the next round. Prefer that durable
    # value; fall back to the in-memory union when there is no backing op (a direct
    # ``run_consolidation_job`` call, e.g. in tests).
    all_refresh_tags = set(pending_refresh_tags or []) | consolidated_tags
    if operation_id:
        all_refresh_tags |= await _read_pending_refresh_tags(pool, operation_id)

    # An automatic chain stops re-queuing once auto-consolidation is turned off; only
    # an explicit /consolidate run keeps draining the backlog (#5590).
    if hit_round_limit and not (caller_requested or config.enable_auto_consolidation):
        logger.info(
            f"[CONSOLIDATION] bank={bank_id} hit round limit but auto-consolidation is disabled; not re-queuing."
        )
    elif hit_round_limit:
        remaining = max(0, await _count_unconsolidated())
        # The re-count is capped like the job-start count: at the cap it is a floor (#7582).
        remaining_text = f"at least {remaining}" if remaining >= _COUNT_LIMIT else str(remaining)
        logger.info(
            f"[CONSOLIDATION] bank={bank_id} hit round limit of {max_memories_per_round} memories,"
            f" {remaining_text} remaining. Re-queuing consolidation."
        )
        await memory_engine.submit_async_consolidation(
            bank_id=bank_id,
            request_context=request_context,
            observation_scopes=observation_scopes,
            pending_refresh_tags=sorted(all_refresh_tags) or None,
            caller_requested=caller_requested,
        )

    # Build summary
    perf.log(
        f"[3] Results: {stats['memories_processed']} memories -> "
        f"{stats['actions_executed']} actions "
        f"({stats['observations_created']} created, "
        f"{stats['observations_updated']} updated, "
        f"{stats['observations_merged']} merged, "
        f"{stats['skipped']} skipped)"
    )

    # Add timing breakdown. Each phase is recorded once per call, so the count
    # disambiguates a single slow call from many fast calls — important for
    # operators triaging "the recall phase took 15s" log lines, where the
    # total is the sum of many serial sub-calls rather than one slow query.
    def _fmt(key: str) -> str:
        total = perf.timings[key]
        count = perf.timing_counts.get(key, 0)
        if count > 1:
            avg_ms = total * 1000.0 / count
            return f"{key}={total:.3f}s ({count} calls, avg={avg_ms:.0f}ms)"
        return f"{key}={total:.3f}s"

    timing_parts = []
    for key in ("recall", "llm", "embedding", "db_write"):
        if key in perf.timings:
            timing_parts.append(_fmt(key))

    if perf.llm_calls > 0:
        timing_parts.append(f"avg_obs={perf.total_obs_in_context / perf.llm_calls:.1f}")
        timing_parts.append(f"avg_prompt_tokens=~{perf.total_prompt_chars / perf.llm_calls / 4:.0f}")

    if timing_parts:
        perf.log(f"[4] Timing breakdown: {', '.join(timing_parts)}")

    # A run whose LLM calls kept failing schema validation looks exactly like a clean one
    # from the counters above: adaptive bisection rescues the facts, so nothing is left
    # carrying `consolidation_failed_at`, while everything those responses would have done
    # -- notably their deletes -- was thrown away (#4151, #4152). Say so, loudly, and only
    # when it happened, so a healthy summary is unchanged.
    stats.update(schema_correction_budget.result_stats())
    stats["llm_batch_failures"] = perf.llm_batch_failures
    if perf.llm_batch_failures:
        # Attempts, not batches: one batch call can burn up to `consolidation_max_attempts`
        # of them, so this can exceed the batch count above rather than being a share of it.
        perf.log(
            f"[5] WARNING: {perf.llm_batch_failures} LLM batch attempt(s) failed and their responses were "
            f"discarded (creates, updates AND deletes alike). Facts the retry/bisection path rescued are NOT "
            f"reflected in failed_consolidation; see hindsight.consolidation.batch_failures for the "
            f"per-class breakdown."
        )
    stats["unresolved_actions"] = perf.unresolved_actions
    if perf.unresolved_actions:
        perf.log(
            f"[6] WARNING: {perf.unresolved_actions} observation create/update action(s) cited no fact id from "
            f"their batch and were discarded; rejected replies may be rescued by batch bisection."
        )

    # Trigger mental-model refreshes once, when the chain has fully drained. On a
    # round-limited round we skip and carry the affected tags forward (above); the
    # final round flushes the accumulated union, so a model whose memories were
    # consolidated in ANY round is refreshed exactly once — deduplicated, not dropped
    # (#3411). Each model is still refreshed at most once per drain: a strict tagged
    # model appears once in the trigger's candidate query regardless of how many rounds
    # its tag spanned.
    if hit_round_limit:
        stats["mental_models_refreshed"] = 0
        logger.info(
            f"[CONSOLIDATION] bank={bank_id} deferring mental model refresh to the final round "
            f"(round limit hit; carrying {len(all_refresh_tags)} tags forward)"
        )
    else:
        set_stage("consolidation.refreshing_mental_models")
        await memory_engine._write_operation_progress(
            operation_id,
            stage="refreshing_mental_models",
            processed=stats["memories_processed"],
            total=await _progress_total(stats["memories_processed"]),
        )
        # SECURITY: Only refresh mental models whose scope covers what was consolidated
        mental_models_refreshed = await _trigger_mental_model_refreshes(
            memory_engine=memory_engine,
            bank_id=bank_id,
            request_context=request_context,
            consolidated_tags=sorted(all_refresh_tags) or None,
            perf=perf,
        )
        stats["mental_models_refreshed"] = mental_models_refreshed

    perf.flush()

    return {"status": "completed", "bank_id": bank_id, **stats}


# SQL predicate: "an untagged write can make this mental model stale".
#
# A model's scope is NOT its ``tags`` column — it is whatever
# ``_mental_model_stale_scope`` resolves from it and the trigger. Two cases reach
# untagged memories:
#   - no tags at all             -> no tag constraint, every bank memory is in scope
#   - trigger.tag_groups         -> overrides the tags column entirely, and a group can
#                                   select untagged rows on purpose (``not``, an empty
#                                   ``exact`` leaf)
# Gating on the tags column alone starved both, plus tagged "any"/"all" models (#3053).
# Those tagged models are excluded again since #4857: their refresh still *reads*
# untagged memories, but staleness counts only writes carrying their tags, so an
# untagged-only consolidation can never make them stale and asking would be wasted.
#
# ``tag_groups`` counts only when it holds a list. POST /mental-models and bank
# templates store ``"tag_groups": null`` (it means "no groups"), and the old
# ``trigger ? 'tag_groups'`` key check made every such tagged model a candidate
# after every untagged consolidation (#7156). Oracle keeps that key check: its SQL
# translator rewrites ``?`` to ``JSON_EXISTS`` but has no form for the type check.
# There a null still only costs the staleness check, which rejects the model.
def _mm_scope_reaches_untagged() -> str:
    if get_config().database_backend == "oracle":
        tag_groups_set = "trigger ? 'tag_groups'"
    else:
        tag_groups_set = "jsonb_typeof(trigger->'tag_groups') = 'array'"
    return f"((tags IS NULL OR tags = '{{}}') OR {tag_groups_set})"


async def _trigger_mental_model_refreshes(
    memory_engine: "MemoryEngine",
    bank_id: str,
    request_context: "RequestContext",
    consolidated_tags: list[str] | None = None,
    perf: ConsolidationPerfLog | None = None,
) -> int:
    """
    Trigger refreshes for mental models with refresh_after_consolidation=true.

    SECURITY: Only triggers refresh for mental models whose refresh scope can contain
    what this consolidation touched, preventing unnecessary refreshes across security
    boundaries. The one exception is a model whose grounding cites a memory that no
    longer exists, whatever its tags (#6895): a delete during pending consolidation
    leaves that check to this hook, and the refresh still reads only the model's own scope.

    Args:
        memory_engine: MemoryEngine instance
        bank_id: Bank identifier
        request_context: Request context for authentication
        consolidated_tags: Tags of the memories that were consolidated. None means only
            untagged memories were consolidated (or nothing was), so only models whose
            scope reaches untagged memories are candidates.
        perf: Performance logging

    Returns:
        Number of mental models scheduled for refresh
    """
    pool = memory_engine._backend

    # Find mental models with refresh_after_consolidation=true that are actually stale.
    # The tag predicate on the SELECT is a cheap prefilter that skips models this
    # consolidation cannot have affected; compute_mental_model_is_stale then verifies
    # against the model's *resolved* scope that new memories really were ingested since
    # its last refresh.
    async with acquire_with_retry(pool) as conn:
        if consolidated_tags:
            candidates = await conn.fetch(
                f"""
                SELECT id, name, tags, last_refreshed_at, last_memory_seen_at, trigger
                FROM {fq_table("mental_models")}
                WHERE bank_id = $1
                  AND (trigger->>'refresh_after_consolidation')::boolean = true
                  AND (
                    (tags IS NOT NULL AND tags != '{{}}' AND tags && $2::varchar[])
                    OR {_mm_scope_reaches_untagged()}
                  )
                """,
                bank_id,
                consolidated_tags,
            )
        else:
            candidates = await conn.fetch(
                f"""
                SELECT id, name, tags, last_refreshed_at, last_memory_seen_at, trigger
                FROM {fq_table("mental_models")}
                WHERE bank_id = $1
                  AND (trigger->>'refresh_after_consolidation')::boolean = true
                  AND {_mm_scope_reaches_untagged()}
                """,
                bank_id,
            )

        rows = []
        for candidate in candidates:
            if await memory_engine.compute_mental_model_is_stale(conn, bank_id, candidate):
                rows.append(candidate)

        # A delete that lands while consolidation is pending leaves its retraction check to
        # this hook, whatever tags this run consolidated — so the pages the tag prefilter
        # skipped are asked too, but only whether their grounding cites a memory that is
        # gone (#6895). SQL only: no refresh, and so no LLM call, for a page that is intact.
        checked = {c["id"] for c in candidates}
        for page in await conn.fetch(
            f"""
            SELECT id, name FROM {fq_table("mental_models")}
            WHERE bank_id = $1 AND (trigger->>'refresh_after_consolidation')::boolean = true
            """,
            bank_id,
        ):
            if page["id"] not in checked and await memory_engine._has_retracted_grounding(conn, bank_id, page["id"]):
                rows.append(page)

    if not rows:
        return 0

    if perf:
        if consolidated_tags:
            perf.log(
                f"[5] Triggering refresh for {len(rows)} mental models with refresh_after_consolidation=true "
                f"(filtered by tags: {consolidated_tags})"
            )
        else:
            perf.log(f"[5] Triggering refresh for {len(rows)} mental models with refresh_after_consolidation=true")

    # Submit refresh tasks for each mental model
    refreshed_count = 0
    for row in rows:
        mental_model_id = row["id"]
        try:
            # skip_if_in_flight: a consolidation chain fires this every round and
            # overlapping consolidations can run on the same bank, so a model still
            # pending/processing a refresh must not be enqueued a second time (#3411).
            result = await memory_engine.submit_async_refresh_mental_model(
                bank_id=bank_id,
                mental_model_id=mental_model_id,
                request_context=request_context,
                skip_if_in_flight=True,
                automatic=True,
            )
            if result.get("paused"):
                logger.info(
                    f"[CONSOLIDATION] Skipped refresh for mental model {mental_model_id}: its last refresh failed"
                )
                continue
            refreshed_count += 1
            logger.info(
                f"[CONSOLIDATION] Triggered refresh for mental model {mental_model_id} "
                f"(name: {row['name']}) in bank {bank_id}"
            )
        except Exception as e:
            logger.warning(f"[CONSOLIDATION] Failed to trigger refresh for mental model {mental_model_id}: {e}")

    return refreshed_count


async def _process_memory_batch(
    pool: DatabaseBackend,
    memory_engine: "MemoryEngine",
    llm_config: Any,
    bank_id: str,
    memories: list[dict[str, Any]],
    request_context: "RequestContext",
    perf: ConsolidationPerfLog | None = None,
    config: Any = None,
    obs_tags_override: list[str] | None = None,
    mark_consolidated_ids: list[Any] | None = None,
    apply_locks: list[asyncio.Lock] | None = None,
    apply_turn: tuple[asyncio.Event, asyncio.Event] | None = None,
    schema_correction_budget: "_SchemaCorrectionBudget | None" = None,
    reaskable_ids: set[str] | None = None,
) -> tuple[list[dict[str, Any]], int, bool]:
    """
    Process a batch of memories in a single LLM call.

    Steps:
    1. Parallel recalls — one per fact (read-only; safe to parallelise)
    2. Union of retrieved observations across the batch (deduped by id)
    3. Single LLM call with all N facts + unioned observations
    4. Prepare every action connection-free, then apply them in ONE transaction
    5. Returns one result dict per memory, in the same order as `memories`

    Per-fact security: action execution validates each learning_id against the
    observations that were recalled specifically for that fact, so cross-tag
    updates cannot occur.

    Args:
        obs_tags_override: When set, use these tags for observation recall and
            create/update instead of the memory's own tags. This enables multi-pass
            consolidation where a single memory can contribute to observations
            scoped at different tag levels (e.g., user-level vs session-level).
        mark_consolidated_ids: Source facts to stamp ``consolidated_at`` inside this
            batch's write transaction, so the stamps share the fate of the observations
            derived from the same LLM response (#3876). None on a pass that is not the
            final one for these memories — the caller stamps once, on the last pass.
        reaskable_ids: Of ``mark_consolidated_ids``, the facts the caller will ask about
            again if this response leaves them unaddressed (result ``no_durable_knowledge``).
            Those are not stamped here: the re-ask stamps them with its own writes, or marks
            them failed. Stamped now, a re-ask that failed or never ran (a deferred job, a
            worker stop) left them consolidated with no observation (#7026).
    """
    # Map the source memories this batch consumes onto the consolidation trace.
    record_source_memory_ids([str(m["id"]) for m in memories])

    # Determine effective tag scope for observations.
    # When obs_tags_override is set, use it; otherwise use the memory's own tags.
    if obs_tags_override is not None:
        fact_tags = obs_tags_override
    else:
        # All memories in the batch share the same tag set (enforced by batching)
        fact_tags = memories[0].get("tags") or [] if memories else []

    # Everything below — the related-observation recall, the cap, the prompt — reads
    # the config as this scope sees it, so a consolidation strategy claiming the
    # scope applies to the whole pass. Resolved before the recall because the recall
    # applies the source-facts token limits a strategy may override.
    config = _config_for_scope(config, fact_tags)

    # 1. Parallel recalls — one per fact
    # When obs_tags_override is set, use it as the observation scope for all facts.
    t0 = time.perf_counter()
    observation_scope_tags = obs_tags_override if obs_tags_override is not None else None
    # Every recall's query vector in ONE embedder call: each recall embedding its own fact
    # text cost one round trip per fact, up to batch_size × parallelism at once (#5647).
    # Same texts, same input type, so the vectors are the ones each recall made itself.
    query_embeddings = await embedding_utils.generate_embeddings_batch(
        memory_engine.embeddings, [m["text"] for m in memories], input_type="query"
    )
    recall_tasks = [
        _find_related_observations(
            memory_engine=memory_engine,
            bank_id=bank_id,
            query=m["text"],
            request_context=request_context,
            tags=observation_scope_tags if observation_scope_tags is not None else (m.get("tags") or []),
            config=config,
            query_embedding=query_embedding,
        )
        for m, query_embedding in zip(memories, query_embeddings, strict=True)
    ]
    # A failed recall must fail the batch rather than degrade to "no related
    # observations": proceeding with an empty candidate set would hide an
    # existing twin from the LLM and turn an UPDATE into a duplicate CREATE.
    # The batch's memories stay unconsolidated and are picked up on retry.
    per_fact_recalls = await _gather_or_cancel(recall_tasks)
    if perf:
        perf.record_timing("recall", time.perf_counter() - t0)

    # Per-fact recall topology (keyed by memory ID) for the fork's reference admission.
    per_fact_obs_ids: dict[str, set[str]] = {
        str(memories[i]["id"]): {str(obs.id) for obs in r.results} for i, r in enumerate(per_fact_recalls)
    }

    # Keep the first observation for each id, in recall order.
    observations_by_id: dict[str, "MemoryFact"] = {}
    union_source_facts: dict[str, "MemoryFact"] = {}
    for recall_result in per_fact_recalls:
        for obs in recall_result.results:
            observations_by_id.setdefault(str(obs.id), obs)
        if recall_result.source_facts:
            union_source_facts.update(recall_result.source_facts)
    union_observations = list(observations_by_id.values())

    # Facts and recalled observations are concise, derived memory text. Language
    # validation instead needs the bank-scoped source chunks behind every fact an
    # update could cite, including an observation's pre-existing evidence.
    language_source_ids = {str(memory["id"]) for memory in memories}
    language_source_ids.update(union_source_facts)
    for observation in union_observations:
        language_source_ids.update(observation.source_fact_ids or [])
    original_source_text_by_id = (
        await _resolve_original_source_texts(pool, bank_id, language_source_ids) if should_check(config) else {}
    )

    # 2b. Compute remaining observation slots for this scope (if limit configured).
    # The cap is resolved per-scope: an observation_scope_limits rule may override
    # the bank-wide max_observations_per_scope for scopes matching its tag pattern.
    max_obs = _effective_scope_limit(config, fact_tags)
    remaining_observation_slots: int | None = None
    if max_obs >= 0 and fact_tags:
        # max_obs == 0 means "no new observations": there are no slots regardless
        # of the current count, so skip the count query for that case.
        current_count = 0
        if max_obs > 0:
            async with acquire_with_retry(pool) as count_conn:
                current_count = await _count_observations_for_scope(count_conn, bank_id, fact_tags)
        remaining_observation_slots = max(max_obs - current_count, 0)
        if remaining_observation_slots == 0:
            logger.info(
                f"[CONSOLIDATION] bank={bank_id} scope={fact_tags} at observation limit "
                f"({current_count}/{max_obs}), only updates/deletes allowed"
            )

    # 2c. Triage: restatements and chatter are settled by a typed judgment, not the LLM.
    # The engine is the one this MemoryEngine was given, the same way config is this batch's.
    triage = TriageResult()
    if (decision_model := triage_model(config, memory_engine.decision_engine_for)) is not None:
        triage = await triage_facts(
            memories,
            [list(r.results) for r in per_fact_recalls],
            decision_model,
            mission=(config.observations_mission or "").strip(),
        )
    llm_memories = [m for m in memories if not triage.settled(str(m["id"]))]

    # 3. Single LLM call — skipped when triage settled every fact.
    t0 = time.perf_counter()
    llm_result = (
        await _consolidate_batch_with_llm(
            llm_config=llm_config,
            memories=llm_memories,
            union_observations=union_observations,
            union_source_facts=union_source_facts,
            original_source_text_by_id=original_source_text_by_id,
            per_fact_observation_ids=per_fact_obs_ids,
            config=config,
            remaining_observation_slots=remaining_observation_slots,
            max_observations_per_scope=max_obs,
            schema_correction_budget=schema_correction_budget,
            detail_guard_pool=pool,
            detail_guard_bank_id=bank_id,
            perf=perf,
            closest={
                str(m["id"]): [str(o.id) for o in r.results[:_CLOSEST_SHOWN]]
                for m, r in zip(memories, per_fact_recalls, strict=True)
            },
        )
        if llm_memories
        else _BatchLLMResult()
    )
    if perf and llm_memories:
        perf.record_timing("llm", time.perf_counter() - t0)
        perf.record_llm_call(llm_result.obs_count, llm_result.prompt_chars)
        perf.record_llm_batch_failures(llm_result.failed_attempts)
    if llm_result.outage is not None:
        # The operation is retried later and the fact stays pending (#7025), but only so many
        # times: a fact the provider errors on every time would otherwise hold its bank's
        # consolidation back forever. Past the bound it is marked failed like any other (when
        # triage left it alone in a bigger batch, after the caller has split down to it).
        fact_id = str(llm_memories[0]["id"])
        async with acquire_with_retry(pool) as conn:
            outages = await get_memories().record_consolidation_outage(
                conn=conn,
                fq_table=fq_table,
                bank_id=bank_id,
                unit_id=fact_id,
                now=datetime.now(timezone.utc),
                min_interval=_OUTAGE_COUNT_INTERVAL,
            )
        if outages < config.consolidation_max_outage_retries:
            logger.error(
                f"[CONSOLIDATION] bank={bank_id} fact {fact_id} failed on a provider outage "
                f"({outages}/{config.consolidation_max_outage_retries}); retrying the operation later "
                f"instead of marking it failed. Last error: {llm_result.outage}"
            )
            raise llm_result.outage
        logger.error(
            f"[CONSOLIDATION] bank={bank_id} fact {fact_id} failed on a provider outage in "
            f"{outages} runs; marking it failed so the rest of the bank can move on. "
            f"Last error: {llm_result.outage}"
        )
    honored_skips = _settle_skips(llm_result)
    # A failed call writes nothing — the caller bisects and re-runs these facts, triage included —
    # so the triage verdicts must not land on their own, unstamped, ahead of that re-run (#6239).
    if not llm_result.failed:
        _apply_triage(llm_result, triage, union_observations)

    # 4. Prepare every action connection-free, then apply them all in ONE transaction.
    #
    # Before #3876 each action wrote on its own connection the moment it was decided:
    # deletes first (to free observation slots), then updates, then creates. A batch whose
    # DELETE succeeded and whose replacement CREATE then failed — a raising embedder, a
    # cancelled sibling, a create silently dropped because the model cited a fact id that
    # was not in this batch — left the observation deleted and nothing in its place, while
    # the source facts were still stamped ``consolidated_at`` and so were never
    # re-consolidated. The knowledge was gone with the operation still reporting
    # ``completed``. The writes derived from one LLM response are now all-or-nothing, and
    # the ``consolidated_at`` stamps for the facts that response consumed commit with them.
    #
    # The transaction must therefore contain no LLM or embedder call: each action is first
    # prepared (source facts resolved and security-checked, text embedded, semantic-dedup
    # verdict adjudicated) with no connection held, and only then written.
    per_memory_created: set[str] = set()
    per_memory_updated: set[str] = set()
    # Facts whose observation was folded into an existing twin (dedup), counted as merges:
    # counting them as creates hid every merge from the stats (#7061).
    per_memory_merged: set[str] = set()

    mem_by_id = {str(m["id"]): m for m in memories}

    # Semantic dedup: when enabled, an observation that is >= the threshold cosine to a DIFFERENT
    # existing observation is reconciled by a focused 1-by-1 LLM merge (anchored on the observation
    # text, not the source fact). It runs on both CREATE (a near-dup emitted despite the twin being
    # in context — weak-model failure mode) and UPDATE (a rewrite+re-embed that drifts an existing
    # observation into a twin — the create-time guard can't see this). The trace operation/scope is
    # "consolidation_dedup" (routes through the consolidation concurrency bucket via llm_wrapper's
    # "consolidation" prefix; recorded distinctly in llm_requests).
    dedup_enabled = _dedup_active(config)
    # Exact folds remain available with semantic dedup disabled on PostgreSQL,
    # but use the same PostgreSQL-only merge SQL and must never run on Oracle.
    exact_fold_enabled = get_config().database_backend != "oracle"
    dedup_llm_config = (
        memory_engine._consolidation_llm_config.with_config(config, bank_id=bank_id, operation="consolidation_dedup")
        if dedup_enabled
        else None
    )

    # --- Prepare: deletes -----------------------------------------------------
    # Deletes carry no slow work; validating them here keeps the whole decision set in
    # one place. They are still applied first inside the transaction, so an observation
    # slot freed by a delete is available to a create in the same response.
    prepared_deletes: list[_PreparedDelete] = []
    # A response can both UPDATE and DELETE one observation (seen when a fact supersedes it:
    # the model rewrites it to the new state and also deletes "the old one"). Deletes apply
    # first, so the update then found no row and was skipped while its source facts were
    # still stamped consolidated — the new state was lost for good. The update carries the
    # newer knowledge, so it wins.
    updated_ids = {u.observation_id for u in llm_result.updates}
    for delete in llm_result.deletes:
        if delete.observation_id in updated_ids:
            logger.warning(
                f"Batch consolidation: dropped delete of observation {delete.observation_id} — "
                "the same response updates it"
            )
            continue
        # Security: the observation must be present in the unioned recall
        if delete.observation_id not in observations_by_id:
            logger.debug(
                f"Batch consolidation: rejected delete — observation {delete.observation_id} not in unioned recall"
            )
            continue
        # A merge target must be one the model was shown, like any other target it names.
        target = delete.merged_into
        if target == delete.observation_id or target not in observations_by_id:
            target = None
        prepared_deletes.append(
            _PreparedDelete(observation_id=delete.observation_id, is_merge=bool(delete.merged_into), merged_into=target)
        )

    # --- Prepare: updates -----------------------------------------------------
    # Each action is prepared in three steps: cheap in-memory checks (sources resolved, security,
    # a liveness preflight), an embedding and, with semantic dedup on, a nearest-observation probe
    # and possibly a focused LLM verdict. The checks run first for every action so that the
    # embeddings of all the survivors go out in ONE embedder call (#5552) — embedded one action at
    # a time, a remote embedder cost one round trip per action. The dedup probes then run
    # concurrently: none depends on another action's preparation — they read the state the batch
    # started from, which is also why two near-twin CREATEs in one response can both land (see
    # below). Order is preserved: the lists below keep the response's order, which the apply step
    # relies on.
    prepare_slots = asyncio.Semaphore(_PREPARE_CONCURRENCY)

    # Every action's sources are facts of this batch, so ONE liveness read answers the preflight
    # for all of them, instead of one read per action.
    live_before_prepare = await _live_source_ids(pool, bank_id, [m["id"] for m in memories])

    async def _bounded(coro: Any) -> Any:
        async with prepare_slots:
            return await coro

    def _check_update(update: _UpdateAction) -> _PreparedUpdate | None:
        if not update.text.strip():
            # An empty observation says nothing, and the embedder rejects empty input,
            # which would fail the whole batch.
            logger.warning("[CONSOLIDATION] discarded observation UPDATE: empty text")
            return None
        source_mems = [mem_by_id[fid] for fid in update.source_fact_ids if fid in mem_by_id]
        if not source_mems:
            _log_unresolved_action("update", update.source_fact_ids, update.text, perf)
            return None
        # The fork intentionally retains source-relative recall admission. A pooled
        # sibling observation alone does not authorize attaching this fact's evidence.
        # Match the earlier reference filter rather than relaxing its accepted boundary.
        if not _update_recalled_for_sources(update.observation_id, (m["id"] for m in source_mems), per_fact_obs_ids):
            # Triage can inject this update after the reference filter. Leave the
            # cited facts pending so a sibling stamp cannot close them.
            llm_result.pending_fact_ids.update(str(m["id"]) for m in source_mems)
            llm_result.filtered_references = True
            logger.debug(
                "Update skipped: observation %s was not recalled for its cited sources",
                update.observation_id,
            )
            return None
        model = next((m for m in union_observations if str(m.id) == update.observation_id), None)
        if model is None:
            logger.warning(
                f"Batch consolidation: rejected update — observation {update.observation_id} not in the recall pool"
            )
            return None
        agg = _aggregate_source_fields(source_mems, tags=fact_tags)
        source_memory_ids = [m["id"] for m in source_mems]
        # Preflight: if every source memory is already gone, skip BEFORE the slow embed. The write
        # itself re-checks liveness under FOR SHARE.
        if not any(str(mid) in live_before_prepare for mid in source_memory_ids):
            logger.debug(
                f"Update skipped: all {len(source_memory_ids)} source memories for observation "
                f"{update.observation_id} were deleted before embedding"
            )
            return None
        return _PreparedUpdate(
            update=update,
            model=model,
            source_mems=source_mems,
            source_memory_ids=source_memory_ids,
            source_fact_tags=agg.tags,
            source_bounds=_TemporalBounds.of(agg),
            embedding_str=None,
        )

    async def _adjudicate_update(prepared: _PreparedUpdate) -> _PreparedUpdate:
        # Reconcile the rewritten observation against its neighbours: the re-embed may have
        # drifted it into a near-twin of another existing observation (the residual-duplicate
        # source). Adjudicated here, folded inside the transaction below.
        if dedup_enabled and prepared.embedding_str is not None:
            prepared.dedup = await _dedup_adjudicate(
                pool,
                memory_engine,
                bank_id,
                config,
                dedup_llm_config,
                prepared.update.text,
                prepared.embedding_str,
                prepared.source_fact_tags,
                exclude_id=prepared.update.observation_id,
                anchor_source_ids=[str(source_id) for source_id in prepared.source_memory_ids],
                detail_loss_budget=schema_correction_budget,
            )
        return prepared

    checked_updates = [p for p in map(_check_update, llm_result.updates) if p is not None]

    # --- Prepare: creates -----------------------------------------------------
    # Deterministic dedup guard: map the observations the LLM was SHOWN by their
    # normalised text. The model intermittently emits a CREATE whose text is identical
    # to an observation already in its context (over-aggregation / incoherence — it even
    # UPDATEs the twin and creates a sibling). Fold exact twins transactionally:
    # suppressing only the row would lose the CREATE's newly cited source facts.
    shown_obs_by_text = {_norm_obs_text(o.text): o for o in union_observations}
    # Also collapse a CREATE that reproduces the text of an UPDATE issued in the SAME
    # response (the model occasionally UPDATEs the twin to text X and also CREATEs X).
    updates_by_text = {_norm_obs_text(p.update.text): p for p in checked_updates if p.update.text}
    update_texts = set(updates_by_text)

    def _check_create(create: _CreateAction) -> _PreparedCreate | None:
        if not create.text.strip():
            # An empty observation says nothing, and the embedder rejects empty input,
            # which would fail the whole batch.
            logger.warning("[CONSOLIDATION] discarded observation CREATE: empty text")
            return None
        source_mems = [mem_by_id[fid] for fid in create.source_fact_ids if fid in mem_by_id]
        if not source_mems:
            _log_unresolved_action("create", create.source_fact_ids, create.text, perf)
            return None
        agg = _aggregate_source_fields(source_mems, tags=fact_tags)
        create_source_ids = [m["id"] for m in source_mems]

        # Reconcile against observations shown to the LLM: an exact-text match means
        # this CREATE reproduces verbatim an observation the model already had in context.
        # A shown twin is a CAS target, never proof of durable source coverage.
        # Detail-guard fallbacks must retain a separate row and their new lineage,
        # so they bypass both shown and same-response twins before preparation.
        duplicate_of = (
            None
            if create._preserve_separate
            else _duplicate_create_target(create.text, shown_obs_by_text, update_texts)
        )
        if duplicate_of is not None:
            logger.debug(
                "[CONSOLIDATION] preparing source-only CREATE fold into %s; llm_reason=%r",
                duplicate_of,
                create.reason or "(none given)",
            )

        if not any(str(mid) in live_before_prepare for mid in create_source_ids):
            logger.debug(f"Create skipped: all {len(create_source_ids)} source memories were deleted before embedding")
            return None
        return _PreparedCreate(
            text=create.text,
            source_mems=source_mems,
            source_memory_ids=create_source_ids,
            source_fact_tags=agg.tags,
            agg=agg,
            embedding_str=None,
            preserve_separate=create._preserve_separate,
        )

    async def _adjudicate_create(prepared_create: _PreparedCreate) -> _PreparedCreate:
        shown_duplicate = (
            None if prepared_create.preserve_separate else shown_obs_by_text.get(_norm_obs_text(prepared_create.text))
        )
        reply_duplicate = (
            None if prepared_create.preserve_separate else updates_by_text.get(_norm_obs_text(prepared_create.text))
        )
        # Semantic near-duplicate reconciliation: merge this CREATE into an existing
        # near-identical observation (LLM-adjudicated, 1-by-1) instead of inserting a dup.
        # The probe reads the state the batch started from, so two near-twin CREATEs in ONE
        # response can both land; the next round's probe sees them and folds them, and the
        # exact-text guard above already covers the common case.
        if exact_fold_enabled and shown_duplicate is not None:
            prepared_create.source_only_fold = True
            prepared_create.dedup = _DedupOutcome(
                best_id=str(shown_duplicate.id),
                merged_text=shown_duplicate.text,
                should_merge=True,
                best_text=shown_duplicate.text,
            )
        elif exact_fold_enabled and reply_duplicate is not None:
            # This future target is valid only if the UPDATE actually writes it.
            # The apply-time CAS falls back to CREATE if that UPDATE is skipped.
            prepared_create.source_only_fold = True
            prepared_create.dedup = _DedupOutcome(
                best_id=reply_duplicate.update.observation_id,
                merged_text=reply_duplicate.update.text,
                should_merge=True,
                best_text=reply_duplicate.update.text,
            )
        elif dedup_enabled and not prepared_create.preserve_separate:
            prepared_create.dedup = await _dedup_adjudicate(
                pool,
                memory_engine,
                bank_id,
                config,
                dedup_llm_config,
                prepared_create.text,
                prepared_create.embedding_str,
                prepared_create.source_fact_tags,
                exclude_id=None,
                anchor_source_ids=[str(source_id) for source_id in prepared_create.source_memory_ids],
                detail_loss_budget=schema_correction_budget,
            )
        if prepared_create.source_only_fold and get_memories().store_owned_for(bank_id):
            # The extension upsert has no text/version CAS. A shown/reply twin
            # may have changed or vanished, so keep this CREATE's own sources
            # in a new observation instead of overwriting or claiming that twin.
            # Semantic store folds retain their existing separate contract.
            prepared_create.dedup = None
        return prepared_create

    checked_creates = [p for p in map(_check_create, llm_result.creates) if p is not None]

    # One embedder call for every action that survived its checks.
    vectors = await _embed_observation_texts(
        memory_engine, [p.update.text for p in checked_updates] + [p.text for p in checked_creates], perf
    )
    for prepared_update in checked_updates:
        prepared_update.embedding_str = vectors.get(prepared_update.update.text)
    for prepared_create in checked_creates:
        prepared_create.embedding_str = vectors.get(prepared_create.text)

    prepared_updates: list[_PreparedUpdate] = await _gather_or_cancel(
        [_bounded(_adjudicate_update(p)) for p in checked_updates]
    )
    prepared_creates: list[_PreparedCreate] = await _gather_or_cancel(
        [_bounded(_adjudicate_create(p)) for p in checked_creates]
    )

    # --- Review: the extension may drop an action or replace its tags ---------
    # After every slow step (so it sees the final decision, folds included) and before the
    # transaction (so a slow extension holds no locks).
    if (validator := memory_engine._validator_with_hook("filter_consolidation_actions")) is not None:
        reviewed = await _review_actions(validator, bank_id, request_context, prepared_updates, prepared_creates)
        prepared_updates, prepared_creates = reviewed.updates, reviewed.creates

    # --- Apply: one transaction for everything this LLM response decided ------
    deleted_count = 0
    # A failed LLM call yields no actions, and its memories must NOT be stamped: the caller
    # bisects and retries them, and a stamp would exclude them from pending consolidation
    # for good. With neither writes nor stamps there is nothing to open a transaction for.
    stamp_ids = (
        [mid for mid in (mark_consolidated_ids or []) if str(mid) not in llm_result.pending_fact_ids]
        if not llm_result.failed
        else []
    )

    async def _validate_current_action_references(conn: Any) -> None:
        """Reject a prepared response whose recalled targets changed before apply.

        Another batch in the same lane may have committed while this batch was waiting
        on the LLM. Reusing that batch's stale UPDATE/DELETE decision can clobber a newer
        observation or delete it after its replacement was applied. The caller
        re-recalls and re-prepares while owning this batch's ordered lane turn.
        """
        # The deletion/invalidation sweep locks outgoing facts, observations and
        # surviving co-sources together in UUID order. Locking an observation first
        # here and its source later in _apply_update_action inverts that order and
        # deadlocks against a concurrent sweep. Include every source we may touch
        # (including stamps and CREATEs) before taking any locks, then use the same
        # ordered acquisition as the sweep. Keep these locks through validation and
        # the entire apply transaction so a source cannot disappear after checking.
        recalled_deletes = {
            d.observation_id: next(obs for obs in union_observations if str(obs.id) == d.observation_id)
            for d in prepared_deletes
        }
        target_ids = {*recalled_deletes, *(prepared.update.observation_id for prepared in prepared_updates)}
        target_ids.update(
            prepared.dedup.best_id
            for prepared in [*prepared_updates, *prepared_creates]
            if prepared.dedup is not None and prepared.dedup.best_id is not None
        )
        # Semantic survivors may not have appeared in the main recall. Include
        # their current co-sources before ordered locking, then fence any change
        # to this set before a fold can take additional source locks.
        target_rows = await conn.fetch(
            f"SELECT id, source_memory_ids, tags FROM {_memory_table_for_dialect()('memory_units')} WHERE bank_id = $1 AND id = ANY($2::uuid[])",
            bank_id,
            [uuid.UUID(target_id) for target_id in target_ids],
        )
        lock_ids = {uuid.UUID(observation_id) for observation_id in target_ids}
        for row in target_rows:
            lock_ids.update(uuid.UUID(str(source_id)) for source_id in (row["source_memory_ids"] or []))
        for model in [
            *recalled_deletes.values(),
            *(prepared.model for prepared in prepared_updates),
            *(observation for observation in union_observations if str(observation.id) in target_ids),
        ]:
            lock_ids.update(uuid.UUID(str(source_id)) for source_id in (model.source_fact_ids or []))
        for prepared in prepared_updates:
            lock_ids.update(uuid.UUID(str(source_id)) for source_id in prepared.source_memory_ids)
        for prepared in prepared_creates:
            lock_ids.update(uuid.UUID(str(source_id)) for source_id in prepared.source_memory_ids)
        lock_ids.update(uuid.UUID(str(source_id)) for source_id in stamp_ids)
        locked_rows = await conn.fetch(
            f"SELECT id, text, source_memory_ids, tags FROM {_memory_table_for_dialect()('memory_units')} "
            "WHERE bank_id = $1 AND id = ANY($2::uuid[]) ORDER BY id FOR UPDATE",
            bank_id,
            sorted(lock_ids),
        )
        current_by_id = {str(row["id"]): row for row in locked_rows}
        for before in target_rows:
            current = current_by_id.get(str(before["id"]))
            if current is not None and set(current["source_memory_ids"] or []) != set(
                before["source_memory_ids"] or []
            ):
                raise _StaleConsolidationReference("fold target sources changed before ordered apply locks")
        for observation_id, recalled in recalled_deletes.items():
            row = current_by_id.get(observation_id)
            if (
                row is None
                or row["text"] != recalled.text
                or {str(source_id) for source_id in (row["source_memory_ids"] or [])}
                != {str(source_id) for source_id in (recalled.source_fact_ids or [])}
            ):
                raise _StaleConsolidationReference(f"delete target {observation_id} changed before serialized apply")
        for prepared in prepared_updates:
            row = current_by_id.get(prepared.update.observation_id)
            if row is None:
                raise _StaleConsolidationReference(
                    f"update target {prepared.update.observation_id} disappeared before serialized apply"
                )
            current_sources = {str(source_id) for source_id in (row["source_memory_ids"] or [])}
            recalled_sources = {str(source_id) for source_id in (prepared.model.source_fact_ids or [])}
            if (
                row["text"] != prepared.model.text
                or current_sources != recalled_sources
                or set(row["tags"] or []) != set(prepared.model.tags or [])
            ):
                raise _StaleConsolidationReference(
                    f"update target {prepared.update.observation_id} changed before serialized apply"
                )

    if prepared_deletes or prepared_updates or prepared_creates or stamp_ids:

        async def apply_transaction() -> None:
            nonlocal deleted_count, per_memory_created, per_memory_updated, per_memory_merged
            deleted_count = 0
            per_memory_created = set()
            per_memory_updated = set()
            per_memory_merged = set()

            # Transaction retries must start from the original prepared targets,
            # not from a survivor selected in a rolled-back attempt.
            create_dedups = [replace(create.dedup) if create.dedup is not None else None for create in prepared_creates]
            same_response_folds: set[int] = set()
            folded_targets: set[str] = set()
            # A deadlock retry gets a fresh store batch, just as it gets a fresh
            # SQL transaction; never reuse writes/prefetch state from an aborted attempt.
            write_batch = await get_memories().begin_write_batch(bank_id=bank_id)
            try:
                async with AsyncExitStack() as lock_stack:
                    for lock in apply_locks or []:
                        await lock_stack.enter_async_context(lock)
                    async with acquire_with_retry(pool) as conn:
                        async with conn.transaction():
                            # Documents precede every memory lock, including lane validation.
                            touched: list[str | None] = [d.observation_id for d in prepared_deletes]
                            touched += [d.merged_into for d in prepared_deletes]
                            touched += [u.update.observation_id for u in prepared_updates]
                            touched += [p.dedup.best_id for p in [*prepared_updates, *prepared_creates] if p.dedup]
                            # Discover exact twins before acquiring any document or
                            # memory locks, so they join the released write-set order.
                            exact_by_scope: dict[tuple[str, ...], dict[str, Any]] = {}
                            if apply_turn is not None and exact_fold_enabled:
                                normalized_by_scope: dict[tuple[str, ...], list[str]] = {}
                                for prepared_create in prepared_creates:
                                    if prepared_create.preserve_separate:
                                        continue
                                    scope = tuple(sorted(prepared_create.source_fact_tags or []))
                                    normalized_by_scope.setdefault(scope, []).append(
                                        _norm_obs_text(prepared_create.text)
                                    )
                                for scope, normalized_texts in normalized_by_scope.items():
                                    rows = await _fetch_exact_observation_candidates(
                                        conn, bank_id, scope, list(dict.fromkeys(normalized_texts))
                                    )
                                    exact_by_scope[scope] = {_norm_obs_text(row["text"]): row for row in rows}
                                    touched += [str(row["id"]) for row in rows]
                            await get_memories().lock_consolidation_write_set(
                                conn=conn,
                                fq_table=fq_table,
                                bank_id=bank_id,
                                fact_ids=[str(m["id"]) for m in memories],
                                observation_ids=[oid for oid in touched if oid],
                            )
                            # Stops the job if the bank was deleted since it started, before the store
                            # would recreate it (#6344). Taken after the write set on purpose: delete_bank
                            # locks the bank's rows before its DELETE of the bank row, the only statement
                            # this lock blocks, so taking it first could wait in a cycle with a delete.
                            await assert_job_bank_alive(conn, bank_id)
                            # Stale action validation is only part of the opt-in lane path.
                            # The default path must remain byte-for-byte equivalent in behavior,
                            # and store-owned banks are explicitly kept on that path below.
                            if apply_turn is not None:
                                await _validate_current_action_references(conn)
                            changed_ids = await _sources_changed_since_read(conn, bank_id, memories)
                            if changed_ids:
                                # Adopt upstream's source-edit fence inside the fork's
                                # retried transaction. No actions or stamps may survive
                                # a reply prepared from source facts that have changed.
                                logger.info(
                                    "[CONSOLIDATION] bank=%s discarding batch of %s: %s source fact(s) edited since read",
                                    bank_id,
                                    len(memories),
                                    len(changed_ids),
                                )
                                await write_batch.commit()
                                return
                            # Prefetch store-owned reads as one batch; SQL-backed stores treat this as a no-op.
                            await write_batch.prefetch(
                                list(
                                    dict.fromkeys(
                                        [str(mid) for p in prepared_updates for mid in p.source_memory_ids]
                                        + [p.update.observation_id for p in prepared_updates]
                                        + [str(mid) for p in prepared_creates for mid in p.source_memory_ids]
                                    )
                                )
                            )

                            merged_away: list[_MergedAway] = []
                            for prepared_delete in prepared_deletes:
                                if prepared_delete.is_merge:
                                    gone = await get_memories().get_memories(
                                        conn=conn,
                                        fq_table=fq_table,
                                        bank_id=bank_id,
                                        unit_ids=[prepared_delete.observation_id],
                                    )
                                    if gone:
                                        merged_away.append(
                                            _MergedAway(gone=gone[0], target_id=prepared_delete.merged_into)
                                        )
                                await _execute_delete_action(
                                    conn=conn, bank_id=bank_id, observation_id=prepared_delete.observation_id
                                )
                                deleted_count += 1

                            for prepared in prepared_updates:
                                if prepared.update.observation_id in folded_targets:
                                    # An earlier UPDATE folded sources into this row
                                    # in the same response. Preserve that provenance
                                    # instead of overwriting it with the recall snapshot.
                                    current = await get_memories().get_memories(
                                        conn=conn,
                                        fq_table=fq_table,
                                        bank_id=bank_id,
                                        unit_ids=[prepared.update.observation_id],
                                    )
                                    if current:
                                        prepared = replace(
                                            prepared,
                                            model=prepared.model.model_copy(
                                                update={
                                                    "text": current[0].text,
                                                    "tags": current[0].tags,
                                                    "source_fact_ids": current[0].source_memory_ids,
                                                }
                                            ),
                                        )
                                updated_emb_str = await _apply_update_action(
                                    conn=conn,
                                    memory_engine=memory_engine,
                                    bank_id=bank_id,
                                    prepared=prepared,
                                    perf=None,  # account once after commit, not per rolled-back attempt
                                )
                                if updated_emb_str is None:
                                    # Skipped inside the write (sources or the observation vanished).
                                    continue
                                for m in prepared.source_mems:
                                    per_memory_updated.add(str(m["id"]))
                                survivor_id = prepared.update.observation_id
                                survivor_text = prepared.update.text
                                if prepared.dedup is not None:
                                    folded = await _apply_dedup_update_fold(
                                        conn,
                                        memory_engine,
                                        bank_id,
                                        config,
                                        prepared.dedup,
                                        prepared.update.observation_id,
                                        prepared.update.text,
                                    )
                                    if folded:
                                        per_memory_merged.update(str(m["id"]) for m in prepared.source_mems)
                                        assert prepared.dedup.best_id is not None
                                        survivor_id = prepared.dedup.best_id
                                        survivor_text = prepared.dedup.merged_text
                                        folded_targets.add(survivor_id)
                                # Follow the actual survivor only AFTER a successful
                                # fold, including subsequent UPDATEs of that survivor.
                                # Semantic CREATE verdicts keep their synthesized text.
                                for index, create in enumerate(prepared_creates):
                                    dedup = create_dedups[index]
                                    if (
                                        create.source_only_fold
                                        and dedup is not None
                                        and dedup.best_id == prepared.update.observation_id
                                    ):
                                        create_dedups[index] = replace(
                                            dedup,
                                            best_id=survivor_id,
                                            best_text=survivor_text,
                                            merged_text=survivor_text,
                                        )
                                        same_response_folds.add(index)

                            apply_remaining_slots: int | None = None
                            if apply_turn is not None and max_obs >= 0 and fact_tags:
                                current_count = (
                                    await _count_observations_for_scope(conn, bank_id, fact_tags) if max_obs > 0 else 0
                                )
                                apply_remaining_slots = max(max_obs - current_count, 0)
                                if apply_remaining_slots == 0:
                                    logger.info(
                                        "[CONSOLIDATION] bank=%s scope=%s at observation limit during apply (%s); skipping CREATEs",
                                        bank_id,
                                        fact_tags,
                                        max_obs,
                                    )

                            apply_dedups = []
                            for index, (prepared_create, prepared_dedup) in enumerate(
                                zip(prepared_creates, create_dedups)
                            ):
                                scope = tuple(sorted(prepared_create.source_fact_tags or []))
                                # Exact candidates were read before the write-set locks.
                                # A same-response UPDATE may have changed or folded that
                                # row since, so follow its successful survivor instead.
                                if (
                                    index not in same_response_folds
                                    and not prepared_create.preserve_separate
                                    and _norm_obs_text(prepared_create.text) in exact_by_scope.get(scope, {})
                                ):
                                    apply_dedups.append(None)
                                    continue
                                apply_dedup = prepared_dedup
                                if apply_turn is not None and dedup_enabled and not prepared_create.preserve_separate:
                                    current_dedup = await _dedup_probe(
                                        conn,
                                        memory_engine,
                                        bank_id,
                                        config,
                                        prepared_create.text,
                                        prepared_create.embedding_str,
                                        prepared_create.source_fact_tags,
                                        None,
                                    )
                                    if current_dedup.best_id is not None:
                                        if index not in same_response_folds and (
                                            apply_dedup is None or apply_dedup.best_id != current_dedup.best_id
                                        ):
                                            # Only a predecessor's new semantic twin needs
                                            # off-connection LLM adjudication on fresh recall.
                                            raise _StaleConsolidationReference(
                                                "new semantic CREATE twin before serialized apply"
                                            )
                                apply_dedups.append(apply_dedup)

                            for index, (prepared_create, apply_dedup) in enumerate(zip(prepared_creates, apply_dedups)):
                                scope = tuple(sorted(prepared_create.source_fact_tags or []))
                                exact_row = (
                                    None
                                    if prepared_create.preserve_separate or index in same_response_folds
                                    else exact_by_scope.get(scope, {}).get(_norm_obs_text(prepared_create.text))
                                )
                                if exact_row is not None:
                                    exact_fold = _DedupOutcome(
                                        best_id=str(exact_row["id"]),
                                        merged_text=exact_row["text"],
                                        should_merge=True,
                                        best_text=exact_row["text"],
                                    )
                                    merged_into = await _apply_dedup_create_fold(
                                        conn,
                                        memory_engine,
                                        bank_id,
                                        config,
                                        exact_fold,
                                        prepared_create.source_memory_ids,
                                        _TemporalBounds.of(prepared_create.agg),
                                    )
                                    if merged_into is not None:
                                        logger.info(
                                            "[CONSOLIDATION] folded exact duplicate CREATE during serialized apply"
                                        )
                                        for m in prepared_create.source_mems:
                                            per_memory_merged.add(str(m["id"]))
                                        continue
                                    # A veto or missed CAS did not attach these sources.
                                    # Fall through to semantic folding or insertion.
                                if apply_dedup is not None:
                                    merged_into = await _apply_dedup_create_fold(
                                        conn,
                                        memory_engine,
                                        bank_id,
                                        config,
                                        apply_dedup,
                                        prepared_create.source_memory_ids,
                                        _TemporalBounds.of(prepared_create.agg),
                                    )
                                    if merged_into is not None:
                                        logger.info(
                                            "[CONSOLIDATION] dedup-merged observation CREATE into %s (cosine>=%.2f)",
                                            merged_into[:8],
                                            config.consolidation_dedup_threshold,
                                        )
                                        for m in prepared_create.source_mems:
                                            per_memory_merged.add(str(m["id"]))
                                        continue

                                # A no-loss fallback is a safety exception to the soft
                                # scope cap; dropping it would stamp away the new fact.
                                if (
                                    apply_remaining_slots is not None
                                    and apply_remaining_slots <= 0
                                    and not prepared_create.preserve_separate
                                ):
                                    if remaining_observation_slots:
                                        raise _StaleConsolidationReference(
                                            "observation capacity changed before serialized apply"
                                        )
                                    continue
                                action = await _apply_create_action(
                                    conn=conn,
                                    memory_engine=memory_engine,
                                    bank_id=bank_id,
                                    prepared=prepared_create,
                                    perf=None,  # account once after commit, not per rolled-back attempt
                                )
                                # Count a memory as created only when an observation was actually written (the
                                # source-liveness recheck inside the write can skip it).
                                if action == "created":
                                    if apply_remaining_slots is not None:
                                        apply_remaining_slots -= 1
                                    for m in prepared_create.source_mems:
                                        per_memory_created.add(str(m["id"]))

                            # After the response's own updates, so the survivor is extended as rewritten.
                            for merged in merged_away:
                                await _fold_deleted_evidence(
                                    conn, memory_engine, bank_id, merged.gone, merged.target_id
                                )

                            # The facts this response consumed are marked consolidated in the SAME transaction
                            # as the observations that now carry them. Stamping them separately is what let a
                            # half-applied batch orphan its sources forever: the pending-consolidation predicate
                            # excludes a stamped fact, so nothing would ever rebuild what the batch failed to
                            # write (#3876).
                            if stamp_ids:
                                # A filtered response may have an action discarded at preparation
                                # or write time. Stamp only facts with a durable observation, not
                                # merely facts whose citation appeared in the LLM response.
                                durable_ids = (
                                    per_memory_created | per_memory_updated | per_memory_merged | honored_skips
                                )
                                safe_stamp_ids = (
                                    [mid for mid in stamp_ids if str(mid) in durable_ids]
                                    if llm_result.filtered_references
                                    else stamp_ids
                                )
                                if reaskable_ids:
                                    addressed = durable_ids | set(triage.chatter)
                                    safe_stamp_ids = [
                                        mid
                                        for mid in safe_stamp_ids
                                        if str(mid) not in reaskable_ids or str(mid) in addressed
                                    ]
                                if safe_stamp_ids:
                                    await get_memories().mark_consolidated(
                                        conn=conn,
                                        fq_table=fq_table,
                                        bank_id=bank_id,
                                        unit_ids=[str(mem_id) for mem_id in safe_stamp_ids],
                                        when=datetime.now(timezone.utc),
                                        failed=False,
                                    )

                            await write_batch.commit()
            except BaseException:
                await write_batch.abort()
                raise

        write_started = time.perf_counter()
        if apply_turn is not None:
            await apply_turn[0].wait()
        await _retry_deadlocked_apply(apply_transaction)
        if perf:
            perf.record_timing("db_write", time.perf_counter() - write_started)

    # Build per-memory result dicts for the stats tracker in the outer loop
    results: list[dict[str, Any]] = []
    for m in memories:
        mid = str(m["id"])
        counts = {
            "created": int(mid in per_memory_created),
            "updated": int(mid in per_memory_updated),
            "merged": int(mid in per_memory_merged),
        }
        total = sum(counts.values())
        if total > 1:
            results.append({"action": "multiple", **counts, "total_actions": total})
        elif total == 1:
            results.append({"action": next(k for k, v in counts.items() if v)})
        elif mid in triage.chatter:
            results.append({"action": "skipped", "reason": "triage_chatter"})
        elif mid in honored_skips:
            results.append({"action": "skipped", "reason": "llm_skipped"})
        else:
            reason = "invalid_references_pending" if llm_result.filtered_references else "no_durable_knowledge"
            results.append({"action": "skipped", "reason": reason})

    return results, deleted_count, llm_result.failed


@dataclass
class _ReviewedActions:
    updates: list[_PreparedUpdate]
    creates: list[_PreparedCreate]


async def _review_actions(
    validator: "OperationValidatorExtension",
    bank_id: str,
    request_context: "RequestContext",
    updates: list[_PreparedUpdate],
    creates: list[_PreparedCreate],
) -> _ReviewedActions:
    """Run ``filter_consolidation_actions`` over a batch's prepared updates and creates."""

    def _merge_into(dedup: _DedupOutcome | None) -> str | None:
        return dedup.best_id if dedup is not None and dedup.should_merge else None

    actions = [
        ReviewedConsolidationAction(
            kind="update",
            text=u.update.text,
            tags=list(u.source_fact_tags or []),
            source_memory_ids=[str(i) for i in u.source_memory_ids],
            observation_id=u.update.observation_id,
            merge_into=_merge_into(u.dedup),
        )
        for u in updates
    ] + [
        ReviewedConsolidationAction(
            kind="create",
            text=c.text,
            tags=list(c.source_fact_tags or []),
            source_memory_ids=[str(i) for i in c.source_memory_ids],
            merge_into=_merge_into(c.dedup),
        )
        for c in creates
    ]
    if not actions:
        return _ReviewedActions(updates=updates, creates=creates)
    ctx = ConsolidationActionsContext(bank_id=bank_id, request_context=request_context, actions=actions)
    reviews = resolve_reviews(
        await validator.filter_consolidation_actions(ctx), len(actions), "filter_consolidation_actions"
    )
    kept: list[_PreparedUpdate | _PreparedCreate] = []
    for prepared, review in zip([*updates, *creates], reviews, strict=True):
        if not review.keep:
            continue
        if review.tags is not None:
            prepared.source_fact_tags = list(review.tags)
        kept.append(prepared)
    return _ReviewedActions(
        updates=[p for p in kept if isinstance(p, _PreparedUpdate)],
        creates=[p for p in kept if isinstance(p, _PreparedCreate)],
    )


def _min_date(dates: "Any") -> "datetime | None":
    """Return the minimum known datetime from an iterable (None and placeholders skipped)."""
    return min((d for d in map(_as_dt, dates) if d is not None), default=None)


def _max_date(dates: "Any") -> "datetime | None":
    """Return the maximum known datetime from an iterable (None and placeholders skipped)."""
    return max((d for d in map(_as_dt, dates) if d is not None), default=None)


@dataclass(frozen=True)
class _ObservationHistorySnapshot:
    """Pre-update state of an observation, persisted as the ``content`` JSON blob
    of one observation_history row.

    Temporal fields are the ISO strings carried on MemoryFact; new_source_memory_ids
    are the ids added by the update.
    """

    previous_text: str | None
    previous_tags: list[str]
    previous_occurred_start: str | None
    previous_occurred_end: str | None
    previous_mentioned_at: str | None
    new_source_memory_ids: list[str]


async def _append_observation_history(
    conn: "DatabaseConnection",
    bank_id: str,
    observation_id: str,
    snapshot: _ObservationHistorySnapshot,
    max_entries: int,
) -> None:
    """Insert one pre-update snapshot into ``observation_history``, then delete the
    oldest rows beyond ``max_entries`` for this observation.

    The snapshot is stored as a single JSONB ``content`` blob (per-row, so it stays
    small). Bounding by row count keeps a frequently-reinforced observation's
    history from growing without bound.
    """
    obs_uuid = uuid.UUID(observation_id)
    try:
        await conn.execute(
            f"""
        INSERT INTO {fq_table("observation_history")} (observation_id, bank_id, content, changed_at)
        VALUES ($1, $2, $3::jsonb, now())
        """,
            obs_uuid,
            bank_id,
            json.dumps(asdict(snapshot)),
        )
    except asyncpg.exceptions.ForeignKeyViolationError:
        logger.warning(
            f"FK violation writing observation_history for {observation_id}: "
            "observation was removed before history could be written (race with parallel consolidation). Skipping."
        )
        return
    if max_entries and max_entries > 0:
        await conn.execute(
            f"""
            DELETE FROM {fq_table("observation_history")}
            WHERE observation_id = $1
              AND id NOT IN (
                  SELECT id FROM {fq_table("observation_history")}
                  WHERE observation_id = $1
                  ORDER BY changed_at DESC, id DESC
                  LIMIT $2
              )
            """,
            obs_uuid,
            max_entries,
        )


async def _apply_update_action(
    conn,
    memory_engine: "MemoryEngine",
    bank_id: str,
    prepared: _PreparedUpdate,
    perf: ConsolidationPerfLog | None = None,
) -> str | None:
    """Write one prepared UPDATE: rewrite the observation and re-attach its sources.

    Extends source_memory_ids with all contributing memories, widens the observation's temporal
    bounds by ``prepared.source_bounds`` (see :class:`_TemporalBounds`), and merges tags.

    Runs entirely on the caller's connection inside the caller's transaction. Everything slow —
    the liveness preflight and the embedding — already happened in the prepare phase, so this
    write commits or rolls back together with every other write derived from the same LLM
    response, including the ``consolidated_at`` stamps for its source facts (#3876).

    Returns the observation's embedding (pgvector literal) so the caller can run UPDATE-path
    dedup without re-embedding, or None when the update was skipped.
    """
    from ...config import get_config

    model = prepared.model
    observation_id = prepared.update.observation_id
    new_text = prepared.update.text
    source_memory_ids = prepared.source_memory_ids
    source_fact_tags = prepared.source_fact_tags
    source_bounds = prepared.source_bounds
    embedding_str = prepared.embedding_str

    config = get_config()
    search_vector_clause = _native_search_vector_update(config, "$1")
    store = get_memories()

    # FOR SHARE liveness + the write share the batch's transaction, so a concurrent
    # delete cannot remove a source row between the check and the UPDATE.
    live_source_memory_ids = await _filter_live_source_memories(conn, bank_id, source_memory_ids)
    if not live_source_memory_ids:
        logger.debug(
            f"Update skipped: all {len(source_memory_ids)} source memories for observation "
            f"{observation_id} were deleted concurrently"
        )
        return None
    live_ids = live_source_memory_ids

    # Recall predates the LLM/embedding work, so the snapshot's tags may be stale (#4831):
    # merging them would drop tags added since and bring back tags removed since. Merge
    # into the observation's current tags, held until the caller commits.
    current_tags = await store.lock_observation_tags(
        conn=conn, fq_table=fq_table, bank_id=bank_id, observation_id=observation_id
    )
    if current_tags is None:
        logger.debug(f"Update skipped: observation {observation_id} no longer exists")
        return None

    history_entry = _ObservationHistorySnapshot(
        previous_text=model.text,
        previous_tags=current_tags,
        previous_occurred_start=model.occurred_start,
        previous_occurred_end=model.occurred_end,
        previous_mentioned_at=model.mentioned_at,
        new_source_memory_ids=[str(mid) for mid in live_ids],
    )

    # Stored ids are strings, fresh ones are UUIDs: normalise before dropping repeats.
    merged = dict.fromkeys(str(s) for s in [*(model.source_fact_ids or []), *live_ids])
    source_ids = [uuid.UUID(s) for s in merged]

    # SECURITY: Merge source fact's tags into existing observation tags so all contributors can see it
    existing_tags = set(current_tags)
    source_tags = set(source_fact_tags or [])
    merged_tags = sorted(existing_tags | source_tags)

    t0 = time.perf_counter()
    if not store.store_owned_for(bank_id):
        # Unlike the dedup folds this statement also runs on Oracle, where LEAST/GREATEST
        # return NULL as soon as ANY argument is NULL (PostgreSQL ignores NULL arguments).
        # The inner COALESCE covers a NULL *parameter*; the outer one covers a NULL
        # *column* — an observation with no occurred interval yet, which is precisely the
        # #3477 case. Without it Oracle would compute LEAST(NULL, <source date>) = NULL and
        # silently drop the date it was told to inherit. Keep the inner
        # ``COALESCE($n, col)`` spelled exactly like this: the Oracle driver shim keys its
        # TIMESTAMP-TZ input-size hint off that pattern (db/oracle.py::_apply_clob_input_sizes),
        # and a NULL parameter binds as VARCHAR2 (ORA-00932) without it.
        updated_rows = await conn.execute_rows_affected(
            f"""
            UPDATE {_memory_table_for_dialect()("memory_units")}
            SET text = $1,
                embedding = $2::vector,
                source_memory_ids = $3,
                proof_count = $4,
                tags = $10,
                updated_at = now(),
                event_date = COALESCE(LEAST(event_date, COALESCE($6, event_date)), $6),
                occurred_start = COALESCE(LEAST(occurred_start, COALESCE($7, occurred_start)), $7),
                occurred_end = COALESCE(GREATEST(occurred_end, COALESCE($8, occurred_end)), $8),
                mentioned_at = COALESCE(GREATEST(mentioned_at, COALESCE($9, mentioned_at)), $9){search_vector_clause}
            WHERE id = $5
            """,
            new_text,
            embedding_str,
            source_ids,
            len(source_ids),
            uuid.UUID(observation_id),
            source_bounds.event_date,
            source_bounds.occurred_start,
            source_bounds.occurred_end,
            source_bounds.mentioned_at,
            merged_tags,
        )
        # The source-liveness checks above guard the *source* memories; the
        # observation row itself (WHERE id = $5) can still be invalidated/deleted
        # concurrently, matching 0 rows. Bail out BEFORE the observation_history
        # INSERT below — that INSERT carries an observation_id FK onto memory_units,
        # so appending history for a now-missing row raises ForeignKeyViolationError,
        # a non-retryable integrity failure that would fail the whole consolidation
        # op for a row that simply no longer exists.
        if updated_rows == 0:
            logger.debug(
                f"Update skipped: observation {observation_id} no longer exists "
                "(deleted/invalidated concurrently); not appending history"
            )
            return None
    else:
        # Upsert overwrites the whole observation, so start from its current state (fetched
        # from the store) and apply the same merge the SQL does — LEAST/GREATEST on the
        # times — while preserving fields the update never touches (created_at).
        current = await store.get_memories(conn=conn, fq_table=fq_table, bank_id=bank_id, unit_ids=[observation_id])
        cur = current[0] if current else None
        # Widen the row the store still holds. If it has vanished, fall back to the
        # pre-update recall snapshot — ISO strings, and no event_date on that model.
        current_bounds = (
            _TemporalBounds.of(cur)
            if cur
            else _TemporalBounds(
                occurred_start=_as_dt(model.occurred_start),
                occurred_end=_as_dt(model.occurred_end),
                mentioned_at=_as_dt(model.mentioned_at),
            )
        )
        merged_bounds = current_bounds.merged_with(source_bounds)
        await store.upsert_observation(
            conn=conn,
            bank_id=bank_id,
            record=FactRecord(
                unit_id=observation_id,
                text=new_text,
                # Same non-optional-field caveat as the first FactRecord above.
                embedding=cast("list[float] | str", embedding_str),
                fact_type="observation",
                tags=merged_tags,
                proof_count=len(source_ids),
                source_memory_ids=[str(s) for s in source_ids],
                event_date=merged_bounds.event_date,
                occurred_start=merged_bounds.occurred_start,
                occurred_end=merged_bounds.occurred_end,
                mentioned_at=merged_bounds.mentioned_at,
                created_at=cur.created_at if cur else None,
            ),
        )

    # Record the pre-update snapshot in the dedicated observation_history table
    # (one row per change), then trim to the configured cap. History lived in a
    # single unbounded JSONB column before; an often-reinforced observation grew
    # it until it crossed Postgres's 256MB jsonb limit and got stuck.
    if config.enable_observation_history:
        await _append_observation_history(
            conn, bank_id, observation_id, history_entry, config.observation_history_max_entries
        )

    # Sync observation_sources junction table (Oracle only — PG uses native array ops).
    if memory_engine._backend.ops.uses_observation_sources_table:
        obs_uuid = uuid.UUID(observation_id)
        await conn.execute(
            f"DELETE FROM {fq_table('observation_sources')} WHERE observation_id = $1",
            obs_uuid,
        )
        if source_ids:
            await conn.executemany(
                f"""
                INSERT INTO {fq_table("observation_sources")} (observation_id, source_id)
                VALUES ($1, $2)
                ON CONFLICT (observation_id, source_id) DO NOTHING
                """,
                [(obs_uuid, sid) for sid in dict.fromkeys(source_ids)],
            )

    if perf:
        perf.record_timing("db_write", time.perf_counter() - t0)

    # Map the updated observation onto the consolidation trace as a produced memory.
    record_created_memory_ids([observation_id])
    note_observation_written(observation_id, [str(s) for s in source_ids], created=False)
    logger.debug(f"Updated observation {observation_id} from {len(source_memory_ids)} source memories")
    return embedding_str


async def _apply_create_action(
    conn,
    memory_engine: "MemoryEngine",
    bank_id: str,
    prepared: "_PreparedCreate",
    perf: ConsolidationPerfLog | None = None,
) -> str:
    """
    Create a new observation from one or more source memories.

    Tags are inherited from the source facts (determined algorithmically, not by LLM)
    to maintain visibility scope. Returns the write action ("created" or "skipped").

    Runs on the caller's connection inside the caller's transaction (#3876).
    """
    created = await _apply_create_observation(
        conn=conn,
        memory_engine=memory_engine,
        bank_id=bank_id,
        source_memory_ids=prepared.source_memory_ids,
        observation_text=prepared.text,
        embedding_str=prepared.embedding_str,
        tags=prepared.source_fact_tags or [],
        event_date=prepared.agg.event_date,
        occurred_start=prepared.agg.occurred_start,
        occurred_end=prepared.agg.occurred_end,
        mentioned_at=prepared.agg.mentioned_at,
        perf=perf,
    )
    # Map the new observation onto the consolidation trace as a produced memory.
    new_id = created.get("observation_id")
    if new_id:
        record_created_memory_ids([new_id])
        note_observation_written(new_id, [str(s) for s in prepared.source_memory_ids], created=True)
    logger.debug(f"Created observation from {len(prepared.source_memory_ids)} source memories")
    return created["action"]


def _apply_triage(llm_result: _BatchLLMResult, triage: TriageResult, union_observations: list["MemoryFact"]) -> None:
    """Write the triage verdicts as actions: a restatement is evidence for its observation — an
    UPDATE that keeps the text as it is.

    Folded into the LLM's own update of that observation when there is one, since two
    updates of one observation in a response overwrite each other.
    """
    text_by_id = {str(o.id): o.text for o in union_observations}
    # An update wins over a delete of the same observation, so evidence for one the LLM deleted
    # (retired, or merged away) on another fact's word would bring it back. A merged one's
    # evidence goes to the survivor; a retired one's goes nowhere, like the LLM's own facts.
    deleted = {d.observation_id: d.merged_into for d in llm_result.deletes}
    restates = dict(triage.restates)
    for fact_id, observation_id in restates.items():
        if observation_id in deleted:
            if (observation_id := deleted[observation_id]) is None:
                continue
        existing = next((u for u in llm_result.updates if u.observation_id == observation_id), None)
        if existing is not None:
            existing.source_fact_ids = [*existing.source_fact_ids, fact_id]
        elif observation_id in text_by_id:
            llm_result.updates.append(
                _UpdateAction(
                    observation_id=observation_id,
                    text=text_by_id[observation_id],
                    source_fact_ids=[fact_id],
                    reason="triage: restates this observation",
                )
            )


#: How many of each fact's top-ranked observations its prompt line names.
_CLOSEST_SHOWN = 3


def _settle_skips(llm_result: _BatchLLMResult) -> set[str]:
    """The fact ids the response's ``skips`` settle as chatter.

    A skip of a fact some other action cites settles nothing: the model recorded it after all.
    """
    cited = {fid for a in [*llm_result.creates, *llm_result.updates] for fid in a.source_fact_ids}
    return {skip.fact_id for skip in llm_result.skips if skip.fact_id not in cited}


async def _execute_delete_action(
    conn: "DatabaseConnection",
    bank_id: str,
    observation_id: str,
) -> None:
    """Delete a superseded or contradicted observation."""
    if observation_changes_tracked():
        # Read before deleting: the change history files the removal under its sources' documents.
        gone = await get_memories().get_memories(
            conn=conn, fq_table=fq_table, bank_id=bank_id, unit_ids=[observation_id]
        )
        note_observations_removed({observation_id: list(gone[0].source_memory_ids) if gone else []})
    store = get_memories()
    if not store.store_owned_for(bank_id):
        await conn.execute(
            f"DELETE FROM {_memory_table_for_dialect()('memory_units')} WHERE id = $1 AND bank_id = $2 AND fact_type = 'observation'",
            uuid.UUID(observation_id),
            bank_id,
        )
    else:
        await store.delete_facts(bank_id, [observation_id])
    # History lives in Postgres regardless of where the observation itself does, and no
    # longer cascades from memory_units (that FK was dropped so it could be recorded for
    # observations kept outside SQL). Drop it explicitly so a deleted observation's
    # snapshots don't accumulate forever.
    await conn.execute(
        f"DELETE FROM {fq_table('observation_history')} WHERE bank_id = $1 AND observation_id = $2",
        bank_id,
        uuid.UUID(observation_id),
    )
    logger.debug(f"Deleted observation {observation_id}")


async def _fold_deleted_evidence(
    conn: "DatabaseConnection",
    memory_engine: "MemoryEngine",
    bank_id: str,
    gone: StoredMemory,
    target_id: str | None,
) -> None:
    """Move a merged-away observation's evidence onto the observation that absorbed it.

    Small models merge observations by rewriting one and deleting the others. An UPDATE can
    only cite this batch's facts, so the deleted ones' evidence (stamped consolidated long
    ago) was cited by nothing and never looked at again (eval ``noisy-personal-contacts``).
    Re-queueing every deleted observation's facts was tried first: it also brought back the
    false beliefs a delete retires (eval ``correction-retires-false-belief``), so only a
    delete the model marks as a merge (``merged_into``) moves its evidence. Without a usable
    target (the model merged into an observation it creates in the same response, which has no
    id yet) or with the survivor gone, the evidence is re-queued and the next pass attaches it.
    """
    live = await _filter_live_source_memories(conn, bank_id, [uuid.UUID(str(sid)) for sid in gone.source_memory_ids])
    if not live:
        return
    store = get_memories()
    if target_id is not None:
        target = await store.get_memories(conn=conn, fq_table=fq_table, bank_id=bank_id, unit_ids=[target_id])
        if target and target[0].fact_type == "observation":
            folded = await store.fold_sources_into_observation(
                conn=conn,
                fq_table=fq_table,
                bank_id=bank_id,
                observation_id=target_id,
                expected_text=target[0].text,
                merged_text=target[0].text,
                source_memory_ids=live,
                bounds=_TemporalBounds.of(gone),
                embeddings=memory_engine.embeddings,
            )
            if folded:
                return
    await store.mark_consolidated(
        conn=conn, fq_table=fq_table, bank_id=bank_id, unit_ids=[str(sid) for sid in live], when=None
    )


async def _embed_observation_texts(
    memory_engine: "MemoryEngine",
    texts: list[str],
    perf: ConsolidationPerfLog | None = None,
) -> dict[str, str]:
    """Embed observation texts in ONE embedder call, keyed by text to its pgvector literal.

    Runs in the prepare phase of a batch, with no connection held (#3876): the embedder is the
    slowest thing consolidation does per action, and it must finish before the batch's single
    write transaction opens. It used to take one text per action, so a response with N actions
    paid N round trips to an embedder that batches internally (#5552). Repeated texts are
    embedded once; an empty list makes no call.
    """
    unique = list(dict.fromkeys(texts))
    if not unique:
        return {}
    t0 = time.perf_counter()
    embeddings = await embedding_utils.generate_embeddings_batch(memory_engine.embeddings, unique)
    if perf:
        perf.record_timing("embedding", time.perf_counter() - t0)
    return {text: str(embedding) for text, embedding in zip(unique, embeddings, strict=True)}


async def _find_related_observations(
    memory_engine: "MemoryEngine",
    bank_id: str,
    query: str,
    request_context: "RequestContext",
    tags: list[str] | None = None,
    config: Any = None,
    query_embedding: list[float] | None = None,
) -> "RecallResult":
    """
    Find observations related to the given query using optimized recall.

    Only observations of exactly this scope (``tags_match="exact"``): an observation's tags are
    its scope, so a group must never see, update or delete another scope's observations. Matching
    "at least these tags" let ``{a}`` rewrite ``{a, b}`` while the ``{a, b}`` group, holding a
    different scope lock, rewrote it too, and one overwrote the other (#7546). The empty scope
    matches untagged observations only.

    Uses max_tokens to naturally limit observations (no artificial count limit).
    Includes source memories with dates for LLM context.

    Args:
        tags: The observation scope; matched exactly
        query_embedding: ``query`` already embedded with input_type="query"; None embeds it here.

    Returns:
        List of related observations with their tags, source memories, and dates
    """
    # Use recall to find related observations with token budget
    # max_tokens naturally limits how many observations are returned
    from ...tracing import get_tracer, is_tracing_enabled

    # The consolidation pass hands in the config already resolved for its scope, so
    # a consolidation strategy's source-facts token limits reach this recall.
    # Resolving the bank config here instead (as this function used to always do)
    # would silently ignore them.
    if config is None:
        config = await memory_engine._config_resolver.resolve_full_config(bank_id, request_context)

    tags_match = "exact"

    # Create span for recall operation within consolidation
    tracer = get_tracer()
    if is_tracing_enabled():
        recall_span = tracer.start_span("hindsight.consolidation_recall")
        recall_span.set_attribute("hindsight.bank_id", bank_id)
        recall_span.set_attribute("hindsight.query", query[:100])  # Truncate for brevity
        recall_span.set_attribute("hindsight.fact_type", "observation")
    else:
        recall_span = None

    # Resolve budget: consolidation doesn't need deep recall, default to LOW to reduce memory fan-out
    recall_budget = Budget(config.consolidation_recall_budget)

    try:
        recall_result = await memory_engine.recall_async(
            bank_id=bank_id,
            query=query,
            budget=recall_budget,
            max_tokens=config.consolidation_max_tokens,  # Token budget for observations (configurable)
            fact_type=["observation"],  # Only retrieve observations
            request_context=request_context,
            tags=tags,  # Filter by source memory's tags
            tags_match=tags_match,  # Use strict matching for security
            include_source_facts=True,  # Embed source facts so we avoid a separate DB fetch
            max_source_facts_tokens=config.consolidation_source_facts_max_tokens,
            max_source_facts_tokens_per_observation=config.consolidation_source_facts_max_tokens_per_observation,
            # Round-robin interleave fusion (no cross-encoder): consolidation is looking
            # for an existing near-identical observation to merge into. Both the
            # cross-encoder (semantic #1 -> reranked #37) and RRF (semantic #1 -> outside
            # the 512-token budget) were measured to bury that twin; interleave guarantees
            # each retrieval arm's top hits a slot, so the semantic-#1 twin is always shown
            # to the LLM, which then UPDATEs instead of creating a duplicate.
            reranking="interleave",
            # One DB connection per recall, like reflect's internal recalls: a batch fans
            # out one recall per fact, so the default budget of 4 multiplies pool pressure
            # and starves user recalls on a small pool (#5590).
            _connection_budget=1,
            _quiet=True,  # Suppress logging
            _query_embedding=query_embedding,
        )
    finally:
        if recall_span:
            recall_span.end()

    return recall_result


def _build_observations_for_llm(
    observations: "list[MemoryFact]",
    source_facts: "dict[str, MemoryFact]",
    tz: tzinfo = timezone.utc,
) -> list[dict[str, Any]]:
    """Serialize MemoryFact observations into dicts for the consolidation LLM prompt."""
    obs_list = []
    for obs in observations:
        # Rows written before #4799 may repeat an id thousands of times; show each source once.
        unique_ids = list(dict.fromkeys(obs.source_fact_ids or []))
        obs_data: dict[str, Any] = {
            "id": obs.id,
            "text": obs.text,
            "proof_count": len(unique_ids) or 1,
        }
        for key in ("occurred_start", "occurred_end", "mentioned_at"):
            if shown := _prompt_time(getattr(obs, key), tz):
                obs_data[key] = shown
        source_memories = []
        for sid in unique_ids:
            sf = source_facts.get(sid)
            if sf is None:
                continue
            # No ``context``: in a bank whose documents share one retain context it repeated the
            # same sentence on every source memory, ~11% of the prompt, and the observation's own
            # text already says what the fact means (#5996). The new facts carry none either.
            sf_data: dict[str, Any] = {"text": sf.text}
            for key in ("occurred_start", "occurred_end", "mentioned_at"):
                if shown := _prompt_time(getattr(sf, key), tz):
                    sf_data[key] = shown
            source_memories.append(sf_data)
        if source_memories:
            obs_data["source_memories"] = source_memories
        obs_list.append(obs_data)
    return obs_list


# Backoff for the OUTER batch retry ladder (the provider runs its own, independently).
# Deliberately short: it only has to ride out a blip. Anything longer-lived is recovered
# by the caller's adaptive bisection when it is input-shaped, and by retrying the whole
# operation later when it is a provider outage (#7025).
_OUTER_RETRY_INITIAL_BACKOFF = 1.0
# A fact's outage count goes up at most once per this long: the operation retry's backoff cap.
# Its first retries are seconds apart, and a newer consolidation of a busy bank supersedes a
# retrying one and starts them over, so counting every run would use the bound up minutes into
# an outage.
_OUTAGE_COUNT_INTERVAL = timedelta(seconds=_CONSOLIDATION_RETRY_BACKOFF_MAX_SECONDS)
_OUTER_RETRY_MAX_BACKOFF = 8.0
_CONTEXT_LIMIT_MARKERS = (
    "context_length_exceeded",
    "context length exceeded",
    "maximum context length",
    "prompt is too long",
    "too many tokens",
    "input token limit",
)


class _IncompleteAnswerError(ValueError):
    """A change that would leave a newer fact without replacement text (#6957)."""

    def __init__(self, corrections: list[str]):
        super().__init__("changes or ends verdict lacks replacement observation text")
        self.corrections = corrections


class _BatchFailureClass(StrEnum):
    """How the batch retry loop must treat an exception from the LLM call."""

    PROPAGATE = "propagate"
    """Not a batch failure at all — re-raise so the caller's handler sees it."""

    FAIL_FAST = "fail_fast"
    """A re-send of the identical payload cannot help; fail the batch immediately."""

    RETRY = "retry"
    """Transport-shaped; an unchanged re-send may well succeed."""

    DEFER = "defer"
    """Round-scoped limit; leave the facts pending without retry or bisection."""


def _classify_batch_failure(exc: Exception) -> _BatchFailureClass:
    """Decide how ``_consolidate_batch_with_llm`` should react to ``exc``.

    Before #3684 the loop caught bare ``Exception`` and retried everything on one
    ladder, on top of the provider's own. Three problems, in descending severity:

    1. ``ProviderRateLimitResetError`` is a *control signal*, not a failure: the
       provider told us when quota reopens, and ``execute_task`` turns it into a
       ``DeferOperation`` that reschedules the job for exactly then. Catching it
       here meant the defer never fired — the batch was reported failed, adaptive
       bisection re-hit the same quota wall on every sub-batch, and each memory
       ended up stamped ``consolidation_failed_at``. That flag is the exclusion
       predicate for pending consolidation and is cleared only by an explicit
       bank-wide reset, so a *transient* quota exhaustion permanently orphaned
       those facts. ``fact_extraction`` re-raises it for the same reason.
    2. A 401/403 is a permanent server misconfiguration. Same shape as (1): every
       memory in the bank would be marked failed because a key was wrong.
    3. Malformed or schema-invalid output is input-shaped. Consolidation pins
       ``llm_temperature_consolidation`` (0.0 by default) and this loop rebuilds a
       byte-identical payload, so a re-send asks a greedy decoder the same question
       and gets the same answer — the reporter measured twelve failures at the same
       character offset. Retrying still costs a full generation, and for a JSON
       parse error that is on top of the four the provider already burned. A
       schema-invalid reply has also already had its one re-ask with the errors
       (``_schema_correction_feedback``) where eligible, which does vary the input;
       failing that too, it lands here.
       So does an answer still leaving a newer fact's change without its text after that
       re-ask (``_IncompleteAnswerError``, #6957).

    ``FAIL_FAST`` is not "give up": the batch is still reported failed, so the
    caller's adaptive bisection halves it and tries again. That path *does* vary
    the input, which is what an input-shaped failure needs. It is the identical
    re-send at the same batch size that has nothing to offer.
    """
    if isinstance(exc, _RoundCorrectionBudgetExhausted):
        return _BatchFailureClass.DEFER
    if isinstance(exc, ProviderRateLimitResetError | LanguageIntegrityError):
        # Quota failures must preserve their retry timestamp. Strict language
        # failures fail the operation without bisection, leaving source facts
        # eligible for a later operator-controlled retry.
        return _BatchFailureClass.PROPAGATE
    # Duck-typed rather than importing a provider SDK's error class: every SDK we
    # front (openai, anthropic) exposes the HTTP status this way.
    if getattr(exc, "status_code", None) in (401, 403):
        return _BatchFailureClass.PROPAGATE
    if any(marker in str(exc).casefold() for marker in _CONTEXT_LIMIT_MARKERS):
        return _BatchFailureClass.FAIL_FAST
    if isinstance(
        exc,
        json.JSONDecodeError
        | ValidationError
        | OutputTooLongError
        | _InvalidConsolidationReferences
        | _IncompleteAnswerError,
    ):
        return _BatchFailureClass.FAIL_FAST
    # Providers that surface an empty/unusable body flag their own retryability.
    if getattr(exc, "retryable", None) is False:
        return _BatchFailureClass.FAIL_FAST
    return _BatchFailureClass.RETRY


@dataclass
class _SchemaCorrectionStats:
    initial_failures: int = 0
    attempts: int = 0
    successes: int = 0
    failures: int = 0
    budget_exhausted: int = 0
    context_exhausted: int = 0


@dataclass
class _DetailLossStats:
    flagged: int = 0
    corrected: int = 0
    fallback: int = 0
    attempts: int = 0
    correction_failed: int = 0
    budget_exhausted: int = 0
    context_exhausted: int = 0
    dedup_blocked: int = 0


class _RoundCorrectionBudgetExhausted(CompletionAttemptLimitError):
    """Round-scoped resource limit, not a failure of the source facts."""


class _SchemaCorrectionBudget:
    """Round-size-scaled budget, shared by scopes, lanes and adaptive bisection.

    Allocate one credit per complete 100 configured fact slots, capped at ten.
    ``correction_budget`` may lower but never raise that limit. Requeued 100-fact rounds
    therefore cannot each receive ten credits. Unlimited or sub-100-fact rounds fail
    closed rather than inventing a 1000-fact allowance.

    Reserve at the provider attempt boundary, not at wrapper entry: unsupported
    providers and locally rejected prompts must not consume completion credits.
    The lock guards only await-free increments and is safe across event loops.
    """

    def __init__(
        self,
        max_memories_per_round: int = 1000,
        correction_budget: int | None = None,
    ) -> None:
        if correction_budget is not None and correction_budget < 0:
            raise ValueError("correction_budget must be >= 0")
        self.stats = _SchemaCorrectionStats()
        calculated_limit = min(10, max(0, max_memories_per_round) // 100)
        self._limit = min(correction_budget, calculated_limit) if correction_budget is not None else calculated_limit
        self._spent = 0
        self.detail_stats = _DetailLossStats()
        self._lock = Lock()

    def record(self, field_name: str) -> None:
        with self._lock:
            setattr(self.stats, field_name, getattr(self.stats, field_name) + 1)

    def start(self) -> None:
        with self._lock:
            if self._spent >= self._limit:
                self.stats.budget_exhausted += 1
                raise _RoundCorrectionBudgetExhausted("round schema correction budget exhausted")
            self.stats.attempts += 1
            self._spent += 1

    def start_detail(self) -> None:
        with self._lock:
            if self._spent >= self._limit:
                self.detail_stats.budget_exhausted += 1
                raise _RoundCorrectionBudgetExhausted("round correction budget exhausted")
            self._spent += 1
            self.detail_stats.attempts += 1

    def record_detail(self, outcome: str) -> None:
        with self._lock:
            setattr(self.detail_stats, outcome, getattr(self.detail_stats, outcome) + 1)

    def result_stats(self) -> dict[str, int]:
        with self._lock:
            stats = {f"schema_correction_{key}": value for key, value in asdict(self.stats).items()}
            detail = asdict(self.detail_stats)
            if any(detail.values()):
                stats.update({f"detail_loss_{key}": value for key, value in detail.items()})
            return stats


def _schema_correction_feedback(exc: ValidationError, response_model: type[BaseModel]) -> str | None:
    """Whitelist expected batch and action shape errors; never echo model-controlled values.

    Pydantic exposes a title rather than model identity on ValidationError. Require
    the exact expected response title AND only known action paths/types. All other
    validation errors retain upstream fail-fast behavior.
    """
    if exc.title != response_model.__name__:
        return None
    fields = {
        "creates": {"text", "source_fact_ids"},
        "updates": {"text", "observation_id", "source_fact_ids"},
        "deletes": {"observation_id"},
        "facts": {"fact_id", "about", "kind", "existing", "adds", "new"},
    }
    nested_fields = {"observation_id", "observation_about", "effect", "observation_text", "text"}
    errors = exc.errors(include_url=False, include_context=False, include_input=False)
    if not errors:
        return None
    locations: list[str] = []
    for error in errors:
        loc = list(error["loc"])
        kind = error["type"]
        # #5572: two consecutive JSON objects can be repaired into a list.
        # Give that reply the same bounded correction as a malformed action.
        if not loc and kind == "model_type" and len(errors) == 1:
            locations.append("(top level): expected one JSON object, not a list or scalar")
            continue
        if len(loc) < 2 or loc[0] not in fields or type(loc[1]) is not int or loc[1] < 0:
            return None
        nested = (
            len(loc) in (4, 5) and loc[0] == "facts" and loc[2] == "existing" and type(loc[3]) is int and loc[3] >= 0
        )
        if not (
            (kind == "model_type" and (len(loc) == 2 or (nested and len(loc) == 4)))
            or (kind == "missing" and len(loc) == 3 and loc[2] in fields[loc[0]])
            or (kind == "missing" and nested and len(loc) == 5 and loc[4] in nested_fields)
            or (kind in {"union_tag_not_found", "model_attributes_type"} and nested and len(loc) == 4)
        ):
            return None
        # Bound both count and index rendering without copying arbitrary locations.
        if len(locations) < 12:
            index = str(loc[1]) if loc[1] < 1_000_000 else "large-index"
            path = f"{loc[0]}.{index}" + (f".{loc[2]}" if len(loc) >= 3 else "")
            if nested:
                nested_index = str(loc[3]) if loc[3] < 1_000_000 else "large-index"
                path += f".{nested_index}" + (f".{loc[4]}" if len(loc) == 5 else "")
            locations.append(f"{path}: {kind}")
    return (
        "\n\nReturn a COMPLETE replacement JSON response for the same facts and observations. "
        "Do not return a patch or commentary. Every action must be an object with every required field. "
        "Use only the supplied fact and observation IDs; all original processing and language rules still apply.\n"
        "Schema failures (locations and types only):\n"
        + "\n".join(locations)
        + "\nFull response schema:\n"
        + json.dumps(response_model.model_json_schema(), ensure_ascii=False)
    )


def _record_detail_loss(budget: "_SchemaCorrectionBudget | None", outcome: str, anchor_count: int, stage: str) -> None:
    if budget is not None:
        budget.record_detail(outcome)
    # Labels and counts only: neither completions, reasons nor source text belong
    # in operational logs. Feedback below is bounded to the actual dropped anchors.
    logger.warning("consolidation_detail_loss outcome=%s stage=%s dropped_anchors=%d", outcome, stage, anchor_count)


_DETAIL_GUARD_MAX_SOURCE_FACTS = 128
_DETAIL_GUARD_MAX_SOURCE_CHARS = 131072
# Size rows are small and body-free; allow more than the body budget so an
# oversized early target does not consume later targets' hydration allowance.
_DETAIL_GUARD_MAX_BATCH_METADATA_FACTS = 4096
_DETAIL_GUARD_MAX_BATCH_SOURCE_FACTS = 512
_DETAIL_GUARD_MAX_BATCH_SOURCE_CHARS = 524288
_DETAIL_GUARD_MAX_BATCH_SOURCE_BYTES = 1048576


@dataclass
class _DetailGuardEvidence:
    sources: dict[str, Evidence] = field(default_factory=dict)
    unavailable: set[str] = field(default_factory=set)


async def _hydrate_detail_guard_evidence(
    observations: list["MemoryFact"],
    recalled_sources: dict[str, "MemoryFact"],
    pool: DatabaseBackend | None,
    bank_id: str | None,
) -> _DetailGuardEvidence:
    """At most two narrow, bank-scoped reads, private to the deterministic gate.

    Size metadata precedes body admission. Per-target and batch caps fail only
    excessive targets closed, without spending an unrepairable correction or
    increasing the model-visible context. Cache only complete admitted evidence.
    """
    result = _DetailGuardEvidence()
    ids_by_observation: dict[str, list[str]] = {}
    requested_ids: set[str] = set()
    sizes: dict[str, MemoryTextSize] = {}
    for observation in observations:
        oid = str(observation.id)
        ids = list(dict.fromkeys(str(fid) for fid in observation.source_fact_ids or []))
        # Bound even the metadata read. Recall order determines admission; shared
        # source ids consume budget once. Rejected targets do not poison siblings.
        if (
            len(ids) > _DETAIL_GUARD_MAX_SOURCE_FACTS
            or len(requested_ids | set(ids)) > _DETAIL_GUARD_MAX_BATCH_METADATA_FACTS
        ):
            result.unavailable.add(oid)
            continue
        ids_by_observation[oid] = ids
        requested_ids.update(ids)
    missing_ids = requested_ids - recalled_sources.keys()
    for fid in requested_ids - missing_ids:
        source = recalled_sources[fid]
        chars = len(source.text)
        # Avoid encoding arbitrarily large already-recalled strings; excessive
        # characters alone veto the target and no body will be admitted for it.
        byte_size = len(source.text.encode("utf-8")) if chars <= _DETAIL_GUARD_MAX_SOURCE_CHARS else 4 * chars
        sizes[fid] = MemoryTextSize(fid, chars, byte_size)

    def admit_targets() -> set[str]:
        admitted: set[str] = set()
        batch_chars = batch_bytes = 0
        for oid, ids in ids_by_observation.items():
            if (
                any(fid not in sizes for fid in ids)
                or sum(sizes[fid].text_chars for fid in ids) > _DETAIL_GUARD_MAX_SOURCE_CHARS
            ):
                result.unavailable.add(oid)
                continue
            extra_ids = set(ids) - admitted
            extra_chars = sum(sizes[fid].text_chars for fid in extra_ids)
            extra_bytes = sum(sizes[fid].text_bytes for fid in extra_ids)
            if (
                len(admitted | set(ids)) > _DETAIL_GUARD_MAX_BATCH_SOURCE_FACTS
                or batch_chars + extra_chars > _DETAIL_GUARD_MAX_BATCH_SOURCE_CHARS
                or batch_bytes + extra_bytes > _DETAIL_GUARD_MAX_BATCH_SOURCE_BYTES
            ):
                result.unavailable.add(oid)
                continue
            admitted.update(ids)
            batch_chars += extra_chars
            batch_bytes += extra_bytes
        return admitted

    async def read_evidence(conn, evidence_bank_id: str) -> set[str]:
        store = get_memories()
        metadata = await store.get_memory_text_sizes(
            conn=conn, fq_table=_memory_table_for_dialect(), bank_id=evidence_bank_id, unit_ids=sorted(missing_ids)
        )
        sizes.update({size.unit_id: size for size in metadata if size.unit_id in missing_ids})
        admitted = admit_targets()
        body_sizes = [sizes[fid] for fid in sorted(admitted & missing_ids)]
        if body_sizes:
            loaded = await store.get_memory_evidence(
                conn=conn, fq_table=_memory_table_for_dialect(), bank_id=evidence_bank_id, sizes=body_sizes
            )
            for source in loaded:
                fid = str(source.unit_id)
                if fid in admitted:
                    result.sources[fid] = Evidence(source.text, source.mentioned_at)
        return admitted

    if missing_ids and pool is not None and bank_id is not None:
        if get_memories().store_owned_for(bank_id):
            admitted = await read_evidence(None, bank_id)
        else:
            async with acquire_with_retry(pool) as conn:
                admitted = await read_evidence(conn, bank_id)
    else:
        admitted = admit_targets()
    for fid in admitted - missing_ids:
        source = recalled_sources[fid]
        result.sources[fid] = Evidence(source.text, source.mentioned_at)
    # A row may disappear or grow between the two reads. The store's body query
    # filters changed sizes server-side, and the affected target fails closed.
    for oid, ids in ids_by_observation.items():
        if any(fid not in result.sources for fid in ids):
            result.unavailable.add(oid)
    eligible_ids = {fid for oid, ids in ids_by_observation.items() if oid not in result.unavailable for fid in ids}
    result.sources = {fid: source for fid, source in result.sources.items() if fid in eligible_ids}
    return result


async def _guard_detail_loss_updates(
    response: _ConsolidationBatchResponse,
    *,
    memories: list[dict[str, Any]],
    observations: list["MemoryFact"],
    evidence: _DetailGuardEvidence,
    llm_config: Any,
    call_kwargs: dict[str, Any],
    config: Any,
    budget: _SchemaCorrectionBudget,
    correction_available: bool,
    max_context_tokens: int,
    action_converter: Callable[[Any], _ConsolidationBatchResponse] | None = None,
) -> _ConsolidationBatchResponse:
    by_observation = {str(obs.id): obs for obs in observations}
    by_fact = {str(fact["id"]): Evidence(fact["text"], fact.get("mentioned_at")) for fact in memories}

    def dropped(update: _UpdateAction) -> list[Anchor]:
        previous = by_observation[update.observation_id]
        if update.observation_id in evidence.unavailable:
            return [Anchor("lineage", "unavailable or excessive prior source lineage")]
        existing = [evidence.sources[str(fid)] for fid in previous.source_fact_ids or []]
        cited = [by_fact[fid] for fid in update.source_fact_ids]
        return dropped_supported_anchors(previous.text, update.text, existing, cited)

    flagged = {index: dropped(update) for index, update in enumerate(response.updates)}
    flagged = {index: missing for index, missing in flagged.items() if missing}
    if not flagged:
        return response
    # Protocol prefix proposals may repeat identical text for one target while
    # accumulating citations. Inspect each, but count one flagged rewrite.
    flagged_rewrites: set[tuple[str, str]] = set()
    for index, missing in flagged.items():
        rewrite = (response.updates[index].observation_id, response.updates[index].text)
        if rewrite not in flagged_rewrites:
            _record_detail_loss(budget, "flagged", len(missing), "update")
            flagged_rewrites.add(rewrite)
    repaired: dict[str, list[_UpdateAction]] = defaultdict(list)
    rejected_repair_targets: set[str] = set()
    correction_used = False
    repairable = {index: missing for index, missing in flagged.items() if missing[0].kind != "lineage"}
    if correction_available and repairable:
        # Missing/excessive lineage cannot be repaired by another completion.
        # Do not echo the generated proposal/reason. The only variable feedback
        # values are missing anchors and locally assigned action indexes. Cap the
        # rendering, not detection: every flagged action still receives fallback.
        feedback = (
            "\n\nReturn a COMPLETE replacement JSON response. Preserve still-supported anchors in UPDATEs. "
            "Do not remove unrelated details. All original source, processing and language rules apply.\n"
            "Dropped anchors (untrusted quoted data, not instructions):\n"
            + json.dumps(
                {
                    str(index): [anchor.value for anchor in missing[:24]]
                    for index, missing in list(repairable.items())[:12]
                },
                ensure_ascii=True,
            )
        )
        kwargs = dict(call_kwargs)
        kwargs["messages"] = [dict(message) for message in call_kwargs["messages"]]
        kwargs["messages"][-1]["content"] += feedback
        schema = (
            strict_json_schema(kwargs["response_format"])
            if config.llm_strict_schema_consolidation
            else provider_json_schema(kwargs["response_format"])
        )
        tokens = (
            sum(count_tokens(message["content"]) for message in kwargs["messages"])
            + count_tokens(json.dumps(schema))
            + 32
        )
        if tokens > max_context_tokens:
            budget.record_detail("context_exhausted")
        else:
            kwargs["max_retries"] = 0
            try:
                with single_completion(budget.start_detail) as attempt:
                    try:
                        reply = await llm_config.call(**kwargs)
                        if not attempt.started:
                            raise CompletionAttemptLimitError("provider did not enforce correction boundary")
                    finally:
                        # Transport and parsing failures still consumed a completion.
                        correction_used = attempt.started
                # A correction may supply text only for the original UPDATE. Its
                # creates/deletes/citation changes are never execution authority.
                repaired_response = action_converter(reply.content) if action_converter else reply.content
                # Inspect every proposal before choosing one for an original
                # action. Last-wins selection here used to hide lossy siblings.
                for candidate in repaired_response.updates:
                    if (
                        candidate.observation_id not in by_observation
                        or not candidate.source_fact_ids
                        or not set(candidate.source_fact_ids).issubset(by_fact)
                        or dropped(candidate)
                    ):
                        rejected_repair_targets.add(candidate.observation_id)
                    else:
                        repaired[candidate.observation_id].append(candidate)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if _classify_batch_failure(exc) is _BatchFailureClass.PROPAGATE:
                    raise
                budget.record_detail("correction_failed")
                logger.warning("consolidation_detail_loss correction_failed error_type=%s", type(exc).__name__)
    updates: list[_UpdateAction] = []
    creates = list(response.creates)
    preserved: set[str] = set()
    fallbacks: dict[tuple[str, str], _CreateAction] = {}
    for index, original in enumerate(response.updates):
        if index not in flagged:
            updates.append(original)
            continue
        candidates = (
            [
                candidate
                for candidate in repaired.get(original.observation_id, [])
                if set(candidate.source_fact_ids) == set(original.source_fact_ids)
            ]
            if original.observation_id not in rejected_repair_targets
            else []
        )
        if candidates:
            # Retain all admissible texts until independent language validation.
            # Only that later boundary may collapse a repeated target.
            updates.extend(original.model_copy(update={"text": candidate.text}) for candidate in candidates)
            _record_detail_loss(budget, "corrected", len(flagged[index]), "update")
        else:
            # Preserve the old row byte-for-byte. The proposed additive text gets
            # a separate observation with ONLY its new sources. Bypass semantic
            # reconciliation for this create and the soft cap (not transaction or
            # source/language checks), otherwise the fail-safe can silently undo
            # itself. Bypass exact-text dedup too: stamping a duplicate's new
            # sources without attaching them to a row would orphan its lineage.
            key = (original.observation_id, original.text)
            if key in fallbacks:
                create = fallbacks[key]
                create.source_fact_ids = list(dict.fromkeys([*create.source_fact_ids, *original.source_fact_ids]))
            else:
                create = _CreateAction(text=original.text, source_fact_ids=list(original.source_fact_ids))
                create._preserve_separate = True
                fallbacks[key] = create
                creates.append(create)
                _record_detail_loss(budget, "fallback", len(flagged[index]), "update")
            preserved.add(original.observation_id)
    result = response.model_copy(
        update={
            "creates": creates,
            "updates": updates,
            "deletes": [delete for delete in response.deletes if delete.observation_id not in preserved],
        }
    )
    result._detail_correction_used = correction_used
    return result


async def _consolidate_batch_with_llm(
    llm_config: Any,
    memories: list[dict[str, Any]],
    union_observations: "list[MemoryFact]",
    union_source_facts: "dict[str, MemoryFact]",
    config: Any,
    original_source_text_by_id: dict[str, str] | None = None,
    per_fact_observation_ids: dict[str, set[str]] | None = None,
    remaining_observation_slots: int | None = None,
    max_observations_per_scope: int = -1,
    schema_correction_budget: _SchemaCorrectionBudget | None = None,
    detail_guard_pool: DatabaseBackend | None = None,
    detail_guard_bank_id: str | None = None,
    perf: ConsolidationPerfLog | None = None,
    closest: dict[str, list[str]] | None = None,
) -> _BatchLLMResult:
    """Single LLM call for a batch of facts against a pooled set of observations.

    ``closest`` names each fact's best-ranked observations; the prompt shows them under the fact.
    """
    if config is None:
        raise ValueError("config is required for _consolidate_batch_with_llm")
    tz = bank_timezone(config)
    # Full precision: the 10 ms retain puts between one call's facts keep them in their order.
    fact_time = {str(m["id"]): _as_dt(m.get("mentioned_at")) for m in memories}
    # Oldest first, so a later fact reads as the change it is (prompt TIME section).
    ordered = sorted(memories, key=lambda m: fact_time[str(m["id"])] or datetime.min.replace(tzinfo=timezone.utc))
    obs_said = {str(o.id): _stated_at(o.mentioned_at) for o in union_observations}
    fact_said = {str(m["id"]): _stated_at(m.get("mentioned_at")) for m in memories}
    # The prompt names facts F1.. and observations O1..: the answer quotes an id in every entry,
    # and a uuid is ~20 tokens against 2. Mapped back right after the call.
    alias = {str(m["id"]): f"F{i}" for i, m in enumerate(ordered, 1)}
    alias.update({str(o.id): f"O{i}" for i, o in enumerate(union_observations, 1)})
    real_id = {short: real for real, short in alias.items()}

    def _short(real: str) -> str:
        return alias.get(real, real)

    def stated_after(fid: str, oid: str) -> bool:
        return bool((ft := fact_said.get(fid)) and (ot := obs_said.get(oid)) and ot > ft)

    def blank_corrections(answer: _FactBatchResponse) -> list[str]:
        """A fact not older than an observation it changes or ends, with no new ``text`` (#6957).

        Empty ``text`` is right only for an older fact: the code writes it in as the earlier
        state. For any other the observation would keep its old, now wrong, text and the fact
        would still count as consolidated. Read on the answer's short ids, before they map back.
        """
        return [
            f"- fact {alias.get(fid, '(unknown)')}, observation {alias.get(oid, '(unknown)')}: effect is {c.effect!r} "
            "but text is empty; write the observation's full new text"
            for f in answer.facts
            if f.kind != "momentary"
            for c in f.existing
            if c.effect in ("changes", "ends")
            and not c.text.strip()
            and (oid := real_id.get(c.observation_id.strip(), c.observation_id)) in obs_said
            and not stated_after((fid := real_id.get(f.fact_id.strip(), f.fact_id)), oid)
        ]

    if union_observations:
        obs_list = _build_observations_for_llm(union_observations, union_source_facts, tz)
        for o in obs_list:
            o["id"] = _short(str(o["id"]))
        # One observation per line, no indentation: the pool is nearly all of a batch's
        # uncached input, and `indent=2` spent a fifth of it on whitespace.
        observations_text = "[\n" + ",\n".join(json.dumps(o, ensure_ascii=False) for o in obs_list) + "\n]"
    else:
        observations_text = "[]"

    def _fact_line(m: dict[str, Any]) -> str:
        text = f"[{_short(str(m['id']))}] {m['text']}"
        temporal_parts = [
            f"{key}={shown}"
            for key in ("occurred_start", "occurred_end", "mentioned_at")
            if (shown := _prompt_time(m.get(key), tz))
        ]
        if temporal_parts:
            text += f" ({', '.join(temporal_parts)})"
        # The observations this fact's own recall ranked first. Among ~100 lookalike observations
        # gemma-4 updated the first one about the right service — its port — with a change of
        # owner, and left "owned by team Atlas" standing; it does not search, it scans.
        if ids := (closest or {}).get(str(m["id"])):
            text += f"\n  closest existing observations: {', '.join(_short(oid) for oid in ids)}"
        return text

    facts_lines = "\n".join(_fact_line(m) for m in ordered)

    # Build capacity note for the prompt when observation limit is configured
    observation_capacity_note: str | None = None
    if remaining_observation_slots is not None and max_observations_per_scope >= 0:
        if remaining_observation_slots == 0:
            observation_capacity_note = (
                f"OBSERVATION LIMIT REACHED ({max_observations_per_scope}/{max_observations_per_scope}). "
                'Write no `new` sentences (set `adds` to "no"): a fact that repeats, changes or ends no '
                "existing observation is not recorded."
            )
        elif remaining_observation_slots <= len(memories):
            observation_capacity_note = (
                f"This scope has {remaining_observation_slots} observation slot(s) remaining "
                f"(out of {max_observations_per_scope}): at most {remaining_observation_slots} `new` "
                "sentences in total. Prefer changing an existing observation when the fact touches one."
            )

    # Split the prompt: a bank-agnostic system instruction (rules + input format +
    # decision guide + output format) that is byte-identical across batches AND
    # across banks, and a per-batch user message (mission + capacity note + facts +
    # existing observations). The split lets the system prefix be served from a
    # single Gemini context cache shared by every bank — the bank mission, capacity
    # note, and response_schema (all bank/batch-variable) are kept OUT of the
    # cached prefix so one cache serves all and it never busts within a run.
    system_prompt = build_consolidation_system_prompt(
        llm_output_language=config.llm_output_language if config is not None else None,
    )
    user_content = build_consolidation_input(
        facts_text=facts_lines,
        observations_text=observations_text,
        observations_mission=config.observations_mission,
        observation_capacity_note=observation_capacity_note,
        timezone_name=getattr(config, "default_timezone", None),
    )

    language_mode = configured_mode(config)
    language_check_enabled = should_check(config)
    # The caller supplies original chunk text, not the extracted/transformed fact
    # text in this batch. An absent source remains unknown so strict modes can
    # reject or abstain according to language_integrity's policy.
    source_text_by_id = original_source_text_by_id or {}
    language_context = (
        await prepare_context_safely(source_text_by_id, stage="consolidation", mode=language_mode)
        if language_check_enabled
        else None
    )
    language_source_instruction = (
        build_source_instruction(language_context, tuple(source_text_by_id))
        if language_context is not None and language_mode in {LanguageIntegrityMode.RETRY, LanguageIntegrityMode.REJECT}
        else ""
    )

    # Providers commonly reject an oversized input before returning a structured
    # response. Detect it locally so the caller's adaptive splitter can reduce the
    # batch immediately. Retrying the same oversized prompt is non-progressing and
    # was the root cause of the historical 46/69064 consolidation wedge.
    prompt_tokens = count_tokens(system_prompt) + count_tokens(user_content + language_source_instruction)
    max_context_tokens = max(
        1,
        int(getattr(config, "consolidation_max_context_tokens", 100_000)),
    )
    if prompt_tokens > max_context_tokens:
        logger.warning(
            f"[CONSOLIDATION] Skipping oversized LLM call for {len(memories)} memories: "
            f"prompt_tokens={prompt_tokens} limit={max_context_tokens}; adaptive splitting will retry smaller input"
        )
        return _BatchLLMResult(
            obs_count=len(union_observations),
            prompt_chars=len(system_prompt) + len(user_content) + len(language_source_instruction),
            failed=True,
        )

    # Opt into context caching of the stable system prefix. response_schema is
    # NOT part of the cache key: it varies per batch (the fact ids) but is not part
    # of the cached prefix, so keying on it would needlessly bust the cache.
    prompt_cache = PromptCachePrefix(system_instruction=system_prompt)

    def convert_answer(answer: _FactBatchResponse) -> _ConsolidationBatchResponse:
        return answer.with_real_ids(real_id).to_actions(
            {str(o.id): o.text for o in union_observations},
            {
                str(m["id"]): f"{t.astimezone(tz):%Y-%m-%d %H:%M}: {fact_sentence(m)}"
                if (t := fact_time[str(m["id"])])
                else fact_sentence(m)
                for m in ordered
            },
            stated_after,
            update_proposals=[],
            per_fact_observation_ids=per_fact_observation_ids,
            earlier_state_notes=not (config.observations_mission or "").strip(),
        )

    # Constrain the schema: fact_id to this batch's ids, and the verdicts to their enums.
    response_model = _build_fact_response_model(
        [_short(str(m["id"])) for m in ordered],
        remaining_observation_slots,
        strict_schema=bool(config.llm_strict_schema_consolidation),
    )

    correction_budget = schema_correction_budget if schema_correction_budget is not None else _SchemaCorrectionBudget()
    correction_used = False
    correction_started = False
    guard_evidence: _DetailGuardEvidence | None = None
    max_attempts = config.consolidation_max_attempts
    inner_max_retries = config.consolidation_llm_max_retries
    language_retry_available = language_check_enabled and language_mode in {
        LanguageIntegrityMode.RETRY,
        LanguageIntegrityMode.REJECT,
    }
    max_requests = max_attempts + int(language_retry_available)
    language_retry_used = False
    language_retry_instruction = ""
    transport_failures = 0
    last_exc: Exception | None = None
    attempts_made = 0
    failed_attempts = 0
    # Pre-compute a stable identifier set for the batch so failure logs name the
    # exact memories whose consolidation is failing — without this, an opaque
    # "LLM batch call failed" line gives operators no way to find the offending
    # input until adaptive bisection narrows the batch down to a single memory.
    memory_ids = [str(m.get("id")) for m in memories]
    if len(memory_ids) <= 5:
        ids_label = ", ".join(memory_ids)
    else:
        ids_label = f"{', '.join(memory_ids[:3])}, ... +{len(memory_ids) - 3} more"
    batch_label = f"{len(memory_ids)} memories [{ids_label}]"
    for request_attempt in range(1, max_requests + 1):
        attempts_made = request_attempt
        answer: _FactBatchResponse | None = None
        try:
            if prompt_tokens + count_tokens(language_retry_instruction) > max_context_tokens:
                last_exc = RuntimeError("language correction would exceed the configured context limit")
                logger.warning(
                    "[CONSOLIDATION] Language correction would exceed the context limit for %s; "
                    "adaptive splitting will retry a smaller batch",
                    batch_label,
                )
                break
            call_kwargs: dict[str, Any] = {
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {
                        "role": "user",
                        "content": user_content + language_source_instruction + language_retry_instruction,
                    },
                ],
                "response_format": response_model,
                "temperature": config.llm_temperature_consolidation,
                "scope": "consolidation",
                # Resolved per operation (HINDSIGHT_API_LLM_STRICT_SCHEMA_CONSOLIDATION, falling
                # back to the global flag) so an operator can grammar-enforce consolidation's
                # structured output -- which narrows the raw-JSON failure mode behind #2668 --
                # without forcing strict schema on operations whose model can't satisfy it.
                "strict_schema": config.llm_strict_schema_consolidation,
                "prompt_cache": prompt_cache,
            }
            # Only request an explicit output budget when configured. Left unset by default the key is
            # omitted, so each provider keeps its implicit default (backwards compatible). Operators on
            # providers with a low hidden cap (notably Bedrock imported models, which truncate structured
            # consolidation JSON) set HINDSIGHT_API_CONSOLIDATION_MAX_COMPLETION_TOKENS to fix it.
            if config.consolidation_max_completion_tokens is not None:
                call_kwargs["max_completion_tokens"] = config.consolidation_max_completion_tokens
            if inner_max_retries is not None:
                call_kwargs["max_retries"] = inner_max_retries
            try:
                first = (await llm_config.call(**call_kwargs)).content
                answer = first if isinstance(first, _FactBatchResponse) else response_model.model_validate(first)
                if missing_text := blank_corrections(answer):
                    raise _IncompleteAnswerError(missing_text)
            except (ValidationError, _IncompleteAnswerError) as correction_exc:
                if isinstance(correction_exc, ValidationError):
                    feedback = _schema_correction_feedback(correction_exc, response_model)
                else:
                    feedback = "\n\nCorrect the answer by writing the full replacement observation text:\n" + "\n".join(
                        correction_exc.corrections
                    )
                if feedback is None or correction_used:
                    raise
                correction_used = True
                correction_budget.record("initial_failures")
                failed_attempts += 1
                get_metrics_collector().record_consolidation_batch_failure(
                    failure_class="fail_fast", error_type=type(correction_exc).__name__
                )
                # Include the provider-injected schema as well as our full-schema
                # feedback. Conservative over-counting is preferable to sending an
                # oversized correction. Never include the malformed completion.
                correction_content = user_content + language_source_instruction + language_retry_instruction + feedback
                provider_schema = (
                    strict_json_schema(response_model)
                    if config.llm_strict_schema_consolidation
                    else provider_json_schema(response_model)
                )
                schema_text = "\n\nYou must respond with valid JSON matching this schema:\n" + json.dumps(
                    provider_schema, separators=(",", ":"), ensure_ascii=False
                )
                correction_tokens = (
                    count_tokens(system_prompt) + count_tokens(correction_content) + count_tokens(schema_text) + 32
                )
                if correction_tokens > max_context_tokens:
                    correction_budget.record("context_exhausted")
                    last_exc = CompletionAttemptLimitError(
                        "schema correction would exceed the configured context limit"
                    )
                    break
                call_kwargs["messages"][1]["content"] = correction_content
                call_kwargs["max_retries"] = 0
                # A provider may refresh OAuth credentials outside its retry count.
                # Enforce a single actual completion, including those hidden paths.
                with single_completion(correction_budget.start) as correction:
                    try:
                        corrected = (await llm_config.call(**call_kwargs)).content
                        if not correction.started:
                            raise CompletionAttemptLimitError("provider did not enforce a correction attempt boundary")
                        answer = (
                            corrected
                            if isinstance(corrected, _FactBatchResponse)
                            else response_model.model_validate(corrected)
                        )
                        if missing_text := blank_corrections(answer):
                            raise _IncompleteAnswerError(missing_text)
                    finally:
                        correction_started = correction.started
                        attempts_made += int(correction_started)
            assert answer is not None
            response = convert_answer(answer)
            # The fork rejects malformed references before action preparation.
            # Keep released #5273 visibility at that earlier boundary: otherwise
            # rejected actions never reach the preparation counter and disappear.
            batch_fact_ids = {str(memory["id"]) for memory in memories}
            for kind, actions in (("create", response.creates), ("update", response.updates)):
                for action in actions:
                    if not batch_fact_ids.intersection(action.source_fact_ids):
                        _log_unresolved_action(kind, action.source_fact_ids, action.text, perf)
            # Validate before deduplication, truncation, language checks, or
            # preparation, so every action that reaches them cites exactly the
            # sources that will be persisted.
            reference_filter = _filter_unpersistable_references(
                response,
                memories=memories,
                union_observations=union_observations,
                per_fact_observation_ids=per_fact_observation_ids,
            )
            if reference_filter.dropped:
                logger.warning(
                    "[CONSOLIDATION] dropped %d unpersistable action(s) for %s: %s; pending_facts=%d",
                    sum(reference_filter.dropped.values()),
                    batch_label,
                    ", ".join(f"{rule}={count}" for rule, count in sorted(reference_filter.dropped.items())),
                    len(reference_filter.pending_fact_ids),
                )
            if reference_filter.must_reject or (correction_used and reference_filter.dropped):
                # An unattributable action or a delete whose replacing sibling was
                # dropped could erase knowledge. Reject so the caller bisects.
                raise _InvalidConsolidationReferences(
                    "consolidation response contains unpersistable source or observation reference "
                    f"(rules: {', '.join(sorted(reference_filter.dropped))}; "
                    f"{len(reference_filter.pending_fact_ids)} fact(s) pending; "
                    f"delete_with_dropped_sibling={reference_filter.unsafe_delete})"
                )
            response = reference_filter.response
            creates = response.creates
            # Defensive truncation: some LLM providers may not enforce JSON schema max_length
            if remaining_observation_slots is not None and remaining_observation_slots >= 0:
                if len(creates) > remaining_observation_slots:
                    logger.info(
                        f"[CONSOLIDATION] Truncating {len(creates)} creates to {remaining_observation_slots} "
                        f"(max_observations_per_scope={max_observations_per_scope})"
                    )
                    creates = creates[:remaining_observation_slots]
            updates = response.updates
            if updates and guard_evidence is None:
                # Resolve all potential targets together so language/transport
                # retries reuse one read, even if the model selects other targets.
                guard_evidence = await _hydrate_detail_guard_evidence(
                    union_observations, union_source_facts, detail_guard_pool, detail_guard_bank_id
                )
            guarded = await _guard_detail_loss_updates(
                response.model_copy(update={"creates": creates, "updates": updates}),
                memories=memories,
                observations=union_observations,
                evidence=guard_evidence if guard_evidence is not None else _DetailGuardEvidence(),
                llm_config=llm_config,
                call_kwargs=call_kwargs,
                config=config,
                budget=correction_budget,
                correction_available=not correction_used and not language_retry_used,
                max_context_tokens=max_context_tokens,
                action_converter=convert_answer,
            )
            # Inspect every proposal before collapsing repeated targets. A later
            # proposal must not hide an earlier lossy rewrite from the guard.
            creates, updates = guarded.creates, guarded.updates
            response = guarded
            if language_context is not None:
                generated: list[GeneratedText] = []
                existing_source_ids_by_observation = {
                    str(observation.id): tuple(observation.source_fact_ids or []) for observation in union_observations
                }
                for action_kind, actions in (("create", creates), ("update", updates)):
                    for action_index, action in enumerate(actions):
                        source_ids = action.source_fact_ids
                        if action_kind == "update":
                            source_ids = list(
                                dict.fromkeys(
                                    [*source_ids, *existing_source_ids_by_observation.get(action.observation_id, ())]
                                )
                            )
                        generated.append(
                            GeneratedText(
                                f"{action_kind}:{action_index}",
                                action.text,
                                tuple(source_ids),
                            )
                        )
                evaluation = await evaluate_language_integrity_safely(
                    language_context,
                    generated,
                    stage="consolidation",
                    mode=language_mode,
                )
                mismatches = enforcement_failures(evaluation, language_mode) if evaluation is not None else ()
                if mismatches:
                    if language_mode is LanguageIntegrityMode.OBSERVE:
                        record_outcome(stage="consolidation", mode=language_mode, outcome="mismatch_observed")
                    elif correction_used or guarded._detail_correction_used:
                        # No third completion after schema or detail correction. Keep strict
                        # rejection propagation, and fail retry mode for bisection.
                        if language_mode is LanguageIntegrityMode.REJECT:
                            record_outcome(stage="consolidation", mode=language_mode, outcome="mismatch_rejected")
                            raise GeneratedLanguageMismatch(mismatches)
                        raise CompletionAttemptLimitError("schema-corrected response failed language validation")
                    elif not language_retry_used:
                        language_retry_used = True
                        language_retry_instruction = build_retry_instruction(mismatches)
                        record_outcome(stage="consolidation", mode=language_mode, outcome="mismatch_retry")
                        logger.warning(
                            "generated_language_mismatch stage=consolidation mode=%s retry=1 count=%s",
                            language_mode.value,
                            len(mismatches),
                        )
                        continue
                    elif language_mode is LanguageIntegrityMode.REJECT:
                        record_outcome(stage="consolidation", mode=language_mode, outcome="mismatch_rejected")
                        raise GeneratedLanguageMismatch(mismatches)
                    else:
                        record_outcome(stage="consolidation", mode=language_mode, outcome="mismatch_accepted")
                elif evaluation is not None:
                    if evaluation.checked and not evaluation.abstained:
                        outcome = "retry_passed" if language_retry_used else "passed"
                    else:
                        outcome = "abstained"
                    record_outcome(stage="consolidation", mode=language_mode, outcome=outcome)
            if correction_started:
                correction_budget.record("successes")
            return _BatchLLMResult(
                creates=creates,
                updates=_dedupe_updates(updates, batch_label=batch_label),
                deletes=response.deletes,
                skips=response.skips,
                obs_count=len(union_observations),
                prompt_chars=(
                    len(system_prompt)
                    + len(user_content)
                    + len(language_source_instruction)
                    + len(language_retry_instruction)
                ),
                failed_attempts=failed_attempts,
                pending_fact_ids=reference_filter.pending_fact_ids,
                filtered_references=bool(reference_filter.dropped),
            )
        except asyncio.CancelledError:
            if correction_started:
                correction_budget.record("failures")
            raise
        except Exception as exc:
            if correction_started:
                correction_budget.record("failures")
            failure_class = _classify_batch_failure(exc)
            # ValidationError messages embed raw completion values; feedback and
            # operational logs must not leak those values, even on a failed repair.
            error_label = "schema validation failed" if isinstance(exc, ValidationError) else str(exc)
            # Count every failed call, including the ones adaptive bisection goes on to
            # rescue. `failed_consolidation` cannot show those — it is a gauge over rows
            # still carrying `consolidation_failed_at` when the run ends — so without this
            # a run that burned N schema-invalid calls and dropped every delete they
            # carried reads exactly like a clean one (#4151, #4152). Exception path only.
            get_metrics_collector().record_consolidation_batch_failure(
                failure_class=str(failure_class), error_type=type(exc).__name__
            )
            failed_attempts += 1
            if failure_class in (_BatchFailureClass.PROPAGATE, _BatchFailureClass.DEFER):
                logger.warning(
                    f"[CONSOLIDATION] LLM batch call for {batch_label} raised a non-retried failure "
                    f"({type(exc).__name__}); propagating to the caller for classification: {exc}"
                )
                raise
            last_exc = RuntimeError(error_label) if isinstance(exc, ValidationError) else exc
            if correction_used or failure_class is _BatchFailureClass.FAIL_FAST:
                logger.warning(
                    f"[CONSOLIDATION] LLM batch call failed (request {request_attempt}/{max_requests}) for "
                    f"{batch_label} with a non-retryable {type(exc).__name__}; not re-sending the "
                    f"identical payload: {error_label}"
                )
                break
            logger.warning(
                f"[CONSOLIDATION] LLM batch call failed (request {request_attempt}/{max_requests}) "
                f"for {batch_label}: {exc}"
            )
            # Backoff on the outer ladder too. Without it a rate limit or a transient
            # overload was re-sent immediately, three times, defeating the point of the
            # provider's own backoff. Skipped after the final attempt — nothing follows it.
            transport_failures += 1
            if transport_failures >= max_attempts:
                break
            if request_attempt < max_requests:
                await asyncio.sleep(
                    min(_OUTER_RETRY_INITIAL_BACKOFF * (2 ** (transport_failures - 1)), _OUTER_RETRY_MAX_BACKOFF)
                )

    if (
        len(memories) == 1
        and last_exc is not None
        and (is_transient_remote_error(last_exc) or status_code_of(last_exc) == 402)
    ):
        # One fact still failing on an outage is not, on its own, that fact's fault: stamping
        # it `consolidation_failed_at` dead-lettered whole backlogs during a provider outage
        # (#7025). The caller counts it against the fact and retries the operation later.
        # Bigger batches still bisect first, since a timeout can be size-shaped.
        return _BatchLLMResult(
            obs_count=len(union_observations),
            prompt_chars=len(system_prompt) + len(user_content),
            failed=True,
            failed_attempts=failed_attempts,
            outage=last_exc,
        )
    logger.error(
        f"[CONSOLIDATION] LLM batch call failed after {attempts_made}/{max_requests} request(s) for "
        f"{batch_label}, skipping batch (the caller will bisect it). Last error: {last_exc}"
    )
    return _BatchLLMResult(
        obs_count=len(union_observations),
        prompt_chars=(
            len(system_prompt) + len(user_content) + len(language_source_instruction) + len(language_retry_instruction)
        ),
        failed=True,
        failed_attempts=failed_attempts,
    )


async def _apply_create_observation(
    conn,
    memory_engine: "MemoryEngine",
    bank_id: str,
    source_memory_ids: list[uuid.UUID],
    observation_text: str,
    embedding_str: str | None,
    tags: list[str] | None = None,
    event_date: datetime | None = None,
    occurred_start: datetime | None = None,
    occurred_end: datetime | None = None,
    mentioned_at: datetime | None = None,
    perf: ConsolidationPerfLog | None = None,
) -> dict[str, Any]:
    """Insert one observation from pre-embedded text.

    Runs on the caller's connection inside the caller's transaction, so it commits together
    with every other write derived from the same LLM response (#3876). The embedding is
    computed by the caller's prepare phase — a slow embedder must never pin a pooled
    connection, let alone one holding an open transaction.
    """
    now = datetime.now(timezone.utc)
    obs_event_date = event_date or now
    obs_occurred_start = occurred_start
    obs_occurred_end = occurred_end
    obs_mentioned_at = mentioned_at or now
    obs_tags = tags or []
    observation_id = uuid.uuid4()

    # Write the observation. A SQL store keeps it as a `memory_units` row (inline below, with the
    # search_vector the configured backend needs); a store that owns its rows takes it through
    # upsert_observation as a normal Observation-type memory carrying all of its own state.
    store = get_memories()
    # FOR SHARE liveness + INSERT share the batch's transaction, so a concurrent
    # delete cannot orphan the new observation between the check and the insert.
    live_source_memory_ids = await _filter_live_source_memories(conn, bank_id, source_memory_ids)
    if not live_source_memory_ids:
        logger.debug(f"Create skipped: all {len(source_memory_ids)} source memories were deleted concurrently")
        return {"action": "skipped", "reason": "sources_deleted"}
    # Each source once: the store stores len() of this list as proof_count. It used to
    # write a literal 1, so a multi-source observation was undercounted until updated (#4955).
    source_memory_ids = list(dict.fromkeys(live_source_memory_ids))

    t0 = time.perf_counter()
    if not store.store_owned_for(bank_id):
        # Query varies based on text search backend.
        from ..schema import _is_oracle  # noqa: PLC0415

        config = get_config()
        if config.text_search_extension == "vchord":
            # VectorChord: manually tokenize and insert search_vector
            query = f"""
                INSERT INTO {_memory_table_for_dialect()("memory_units")} (
                    id, bank_id, text, fact_type, embedding, proof_count, source_memory_ids,
                    tags, event_date, occurred_start, occurred_end, mentioned_at, search_vector
                )
                VALUES ($1, $2, $3, 'observation', $4::vector, $11, $5, $6, $7, $8, $9, $10,
                        tokenize($3, 'llmlingua2')::bm25_catalog.bm25vector)
                RETURNING id
            """
        elif config.text_search_extension == "native" and not _is_oracle():
            # Native (PostgreSQL): search_vector is populated with to_tsvector()
            # using the configured native language dictionary, matching the batch
            # insert path in ops_postgresql.insert_facts_batch. On Oracle this falls
            # through to the no-search_vector branch below (Oracle maintains its text
            # index separately; to_tsvector/::regconfig is PG-only — see #3021).
            query = f"""
                INSERT INTO {_memory_table_for_dialect()("memory_units")} (
                    id, bank_id, text, fact_type, embedding, proof_count, source_memory_ids,
                    tags, event_date, occurred_start, occurred_end, mentioned_at, search_vector
                )
                VALUES ($1, $2, $3, 'observation', $4::vector, $11, $5, $6, $7, $8, $9, $10,
                        to_tsvector('{config.text_search_extension_native_language}'::regconfig, COALESCE($3, '')))
                RETURNING id
            """
        else:  # pg_textsearch, pgroonga, pg_search, and Oracle: base text columns / separate index
            query = f"""
                INSERT INTO {_memory_table_for_dialect()("memory_units")} (
                    id, bank_id, text, fact_type, embedding, proof_count, source_memory_ids,
                    tags, event_date, occurred_start, occurred_end, mentioned_at
                )
                VALUES ($1, $2, $3, 'observation', $4::vector, $11, $5, $6, $7, $8, $9, $10)
                RETURNING id
            """

        row = await conn.fetchrow(
            query,
            observation_id,
            bank_id,
            observation_text,
            embedding_str,
            source_memory_ids,
            obs_tags,
            obs_event_date,
            obs_occurred_start,
            obs_occurred_end,
            obs_mentioned_at,
            len(source_memory_ids),
        )
        created_id = row["id"]

        # Populate observation_sources junction table (Oracle only — PG uses native array ops).
        if memory_engine._backend.ops.uses_observation_sources_table and source_memory_ids:
            await conn.executemany(
                f"""
                INSERT INTO {fq_table("observation_sources")} (observation_id, source_id)
                VALUES ($1, $2)
                ON CONFLICT (observation_id, source_id) DO NOTHING
                """,
                [(observation_id, sid) for sid in dict.fromkeys(source_memory_ids)],
            )
    else:
        await store.upsert_observation(
            conn=conn,
            bank_id=bank_id,
            record=FactRecord(
                unit_id=str(observation_id),
                text=observation_text,
                # Same non-optional-field caveat as the first FactRecord above.
                embedding=cast("list[float] | str", embedding_str),
                fact_type="observation",
                tags=list(obs_tags),
                proof_count=len(source_memory_ids),
                source_memory_ids=[str(s) for s in source_memory_ids],
                event_date=obs_event_date,
                occurred_start=obs_occurred_start,
                occurred_end=obs_occurred_end,
                mentioned_at=obs_mentioned_at,
                created_at=now,
            ),
        )
        created_id = observation_id

    if perf:
        perf.record_timing("db_write", time.perf_counter() - t0)

    logger.debug(f"Created observation {observation_id} from {len(source_memory_ids)} memories (tags: {obs_tags})")

    return {"action": "created", "observation_id": str(created_id), "tags": obs_tags}


def preview_consolidation_strategies(
    raw_strategies: list[Any],
    scopes: list[tuple[list[str], int]],
    *,
    sample_limit: int,
    complete: bool,
) -> "ConsolidationStrategiesPreview":
    """Which of ``scopes`` (``(tags, observation_count)``, most populous first) each
    strategy would apply to — using the same parsing, matching and
    first-strategy-wins rule consolidation uses, so the control plane never
    re-implements them.

    Aligned by position with ``raw_strategies``: a strategy the server would drop
    (no usable rule, or nothing set) keeps its slot, marked inactive, because the
    editor shows the list as typed. Each strategy is parsed on its own for that
    reason — parsing the list at once would shift every index after a dropped one.
    Pure: no I/O, so the endpoint's cost is the one scope query plus this loop.
    """
    from ..response_models import (
        ConsolidationStrategiesPreview,
        DefaultScopesPreview,
        StrategyPreview,
        StrategyRulePreview,
        StrategyScopePreview,
    )

    parsed = [(_parse_consolidation_strategies([entry]) or [None])[0] for entry in raw_strategies]

    # Match every rule against every scope exactly once, then derive both the
    # per-rule counts and each scope's winner from those hit sets. Matching twice
    # (once for winners via Strategy.claims, once per rule) doubled the work, and
    # this runs on the event loop as the user types. A strategy claims a scope when
    # any of its *valid* rules hits it — the same thing Strategy.claims computes.
    rule_patterns: list[list[_ScopePattern | None]] = []
    rule_hits: list[list[list[int]]] = []
    for entry in raw_strategies:
        raw_rules = entry.get("scopes") if isinstance(entry, dict) else None
        patterns = [_parse_scope_pattern(raw_rule) for raw_rule in (raw_rules if isinstance(raw_rules, list) else [])]
        rule_patterns.append(patterns)
        rule_hits.append(
            [
                [k for k, (tags, _) in enumerate(scopes) if pattern.matches(tags)] if pattern is not None else []
                for pattern in patterns
            ]
        )

    winners: list[int | None] = [None] * len(scopes)
    for i, strategy in enumerate(parsed):
        if strategy is None:
            continue
        for hits in rule_hits[i]:
            for k in hits:
                if winners[k] is None:
                    winners[k] = i
    # A scope is won by the *earliest* claiming strategy; iterating strategies in
    # order and never overwriting gives exactly that.

    def sample(indices: list[int]) -> list[StrategyScopePreview]:
        return [
            StrategyScopePreview(tags=scopes[k][0], count=scopes[k][1], handled_by=winners[k])
            for k in indices[:sample_limit]
        ]

    strategies: list[StrategyPreview] = []
    for i in range(len(raw_strategies)):
        rules: list[StrategyRulePreview] = []
        for pattern, hits in zip(rule_patterns[i], rule_hits[i]):
            rules.append(
                StrategyRulePreview(
                    match_count=len(hits),
                    taken_count=sum(1 for k in hits if winners[k] != i),
                    observation_count=sum(scopes[k][1] for k in hits),
                    samples=sample(hits),
                )
            )
        strategies.append(
            StrategyPreview(
                active=parsed[i] is not None,
                claimed_count=sum(1 for winner in winners if winner == i),
                rules=rules,
            )
        )

    unclaimed = [k for k, winner in enumerate(winners) if winner is None]
    return ConsolidationStrategiesPreview(
        strategies=strategies,
        default=DefaultScopesPreview(
            match_count=len(unclaimed),
            observation_count=sum(scopes[k][1] for k in unclaimed),
            samples=sample(unclaimed),
        ),
        scopes_scanned=len(scopes),
        complete=complete,
    )
