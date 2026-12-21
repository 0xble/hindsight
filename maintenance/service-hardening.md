# Live service hardening

Part of the root [maintenance contract](../MAINTENANCE.md).

Preserve bounded consolidation, failure isolation, typed response validation,
and database-operation hardening carried forward from the prior live source.
Do not replace these safeguards with the upstream recovery features identified
in the root contract.

## HINDSIGHT-002: Preserve live service hardening

- **Status:** Active
- **Commits:** `1a7e48c` (`fix: preserve live hardening on fork upgrade`),
  `ae25d02` (`fix: preserve materialized observation scoring after sync`)
- **Surfaces:** consolidation, PostgreSQL operations, structured output, config,
  monitoring documentation, and their focused tests
- **Upstream issue:** None after checked 2026-09-11
- **Upstream PR:** None after checked 2026-09-11
- **Regression:** `uv run --frozen --extra all pytest tests/test_consolidation_failure_isolation.py tests/test_consolidation_prompt_budget.py tests/test_db_abstraction.py tests/test_response_schema_validation.py tests/test_refresh_outcome_metadata.py tests/test_bank_template_full_roundtrip.py`
- **Upstream test alignment:** Upstream's refresh-outcome matrix expects a
  `MentalModelRefreshError` to be retried; the fork's copy expects the terminal
  failure instead, while other escaped refresh errors keep the generic retry.
  In `tests/test_mental_model_scheduled_refresh.py`, verify that a rejected
  search fails its operation and preserves the page. A transient cause leaves
  future refreshes enabled. Exercise backoff with an escaped provider error.
  In `tests/test_consolidation_round_limit.py`, compare the fresh pending
  count after the round with both the capped and exact log messages.
  `consolidation_max_context_tokens` is bank-configurable, so it is also declared
  on `BankTemplateConfig` and exported with bank templates.
- **Rollback:** Revert the listed commits; do not alter production data during source rollback.
- **Retire when:** Released upstream passes the focused regressions without these commits.
- **Component assessment:** None of the remaining safeguards is replaced by quota
  deferral or cancellation at the accepted baseline:
  - Prompt budget: upstream lacks `consolidation_max_context_tokens` and the
    pre-call token check that triggers adaptive splitting. Both convenience
    clients map the bank override. A dropped model action citing only invented
    fact IDs must reject the batch rather than silently losing output.
  - Deterministic failures: upstream lacks the context-limit marker classifier
    and does not classify `MentalModelRefreshError` as non-retryable.
  - Scoring fence: upstream lacks the materialized candidate-source boundary
    before observation scoring.
  - Schema validation: upstream tests property `type` membership without
    rejecting non-string values first, allowing unhashable types to escape as
    `TypeError` instead of validation errors.

## HINDSIGHT-007: Consolidation lock ordering and deadlock retry

The v1.2.0 production reconciliation preserves the released store fold-refusal
boundary and native backend-aware search-vector writes without changing lock
order, source/version fences, history or the deadlock retry allowance. Filtered
response stamping includes genuine uncited momentary skips alongside durable
writes, but never facts cited only by rejected actions. Guard fallback
coalescing requires identical target and text and retains all validated sources;
it does not merge separate guard lineage into an ordinary exact twin.

- **Status:** Active
- **Commits:** `27fcb7b`
- **Surfaces:** `engine/consolidation/consolidator.py` (ordered `FOR SHARE` source
  check and bounded whole-transaction retry of the apply step on deadlock),
  `engine/retain/fact_storage.py` (document-wide metadata update locks rows in
  `ORDER BY id` first), and `tests/test_consolidation_deadlock_order.py`
- **v0.10.3 adoption:** Preserve the ordered/dialect-aware liveness filter while
  adopting released CREATE proof counts: count each distinct surviving source
  once in both SQL-backed inline INSERTs and store-owned observation records.
  The fork's inline SQL must not retain a literal 1 when the released store path
  uses source cardinality. `tests/test_observation_invalidation.py` exercises the
  real PostgreSQL write; `tests/test_consolidation_create_proof_count.py` covers
  native/vchord/other SQL bindings and store-owned records without a server.
  Released #5273 unresolved-action visibility runs at the fork's earlier
  reference-validation boundary, before unsafe whole-reply rejection; bisection
  can rescue a valid sibling without silently losing the discarded-action count.
  `tests/test_consolidation_batch_failure_visibility.py` retains the released
  created/unresolved assertions and additionally pins fail-fast/bisection and
  persisted source provenance. Embedding/tag fixtures model released exact-ID
  preflight and complete configuration, not the old boolean/stub interfaces.
- **v1.1.0 adaptation:** Released [#5768](https://github.com/vectorize-io/hindsight/pull/5768)
  supplies `lock_consolidation_write_set`: lock documents before the complete
  sorted memory write set, including observation sources and merge targets.
  Reuse it inside the fork's whole-transaction retry and before lane snapshot
  validation. The released protocol supersedes source ordering alone as the
  retain/consolidation deadlock prevention boundary. Preserve the fork's
  residual-deadlock retry, ordered Oracle source fences and lane validation.
  Qualify `tests/test_retain_consolidation_deadlock.py` alongside the existing
  deadlock, lane, dedup and Oracle routing regressions. This is partial adoption,
  not retirement of the remaining retry and backend contracts.
- **v1.1.0 qualification repair (2026-10-30):** At frozen release
  `a5a619b5ca59c5c39e0f96be6f7a31fabd136bd5`, recall queries and observation
  actions use batched embeddings (#5647/#5552). Test doubles accept
  `query_embedding`, provide observation `source_fact_ids`, and return one vector
  per input. Preserve query-side batching, unique action embedding order, and
  transactional source coverage for a CREATE copying an UPDATE. Mock the released
  write-set read separately in dedup-only tests, retaining the existing fold
  transaction, source-lock and RETURNING assertions.
  The integration moved lane exact-candidate reads before document/write-set
  locking. That snapshot predates same-response UPDATEs, while `create_dedups`
  already follows their successful survivors. Discarding that outcome for the
  old exact row causes its CAS to miss and inserts an obsolete duplicate.
  Keep the released lock order and prefer the successful same-response survivor
  over the earlier exact snapshot. The diagnosis is falsified if the 4-case
  `test_same_response_update_survivor_precedes_exact_candidate_snapshot` matrix
  cannot distinguish the original lane path from the repair: original source
  passes both serial controls and fails both lane cases, while repaired source
  passes all 4. Keep the PostgreSQL `test_shown_create_fold_preserves_current_state`
  matrix, including fold chains, CAS misses, source edits and rollback, as the
  integration boundary. No lock, guard, retry or dispatch budget is relaxed.
- **Behavior:** Consolidation's source-liveness check and retain's document-wide
  tag/scope update acquire `memory_units` row locks in the same order, so they no
  longer deadlock. The apply transaction retries a residual PostgreSQL deadlock and
  discards rolled-back results rather than failing the operation.
- **Upstream issue:** None after checked 2026-09-27
- **Upstream PR:** None after checked 2026-09-27
- **Regression:** `uv run --frozen pytest tests/test_consolidation_deadlock_order.py tests/test_consolidation_dedup.py`
- **Rollback:** Revert the listed commit; do not alter production data during source rollback.
- **Retire when:** Released upstream orders both lock paths or retries consolidation
  deadlocks, and passes this regression.

## HINDSIGHT-012: Named retry pauses outrank the failover chain's cooldown order

- **Status:** Active
- **Behavior:** A chain member that names its own pause (a `Retry-After`, a
  quota reset, or a Codex stream failure saying "try again in Ns" that outlasts
  the call's own backoff) is not tried again before that pause ends, even as the
  last resort. Sorting a cooling member last still sent it whatever work the
  chain had left, so an explicitly overloaded route kept being asked to serve.
  Healthy and plain-cooling members keep their existing order, so measured
  fallback availability is unchanged and no route is added or reordered. When
  every member is inside a named pause, the earliest reset is raised as
  `ProviderRateLimitResetError`, which the worker parks without spending a retry,
  so queued work is deferred rather than failed or dropped. Concurrent requests
  read the same per-member pause, so a burst cannot probe past it.
  A long sequence of brief recoveries can keep doubling the failure delay.
  Cap the integer before applying jitter so the fallback remains available
  even after thousands of failures. A sustained recovery resets the delay.
- **Surfaces:** `engine/multi_llm.py`, `engine/providers/codex_llm.py`,
  `tests/test_multi_llm_provider.py`, `tests/test_codex_stream_failure.py`
- **Related upstream:** [#7102](https://github.com/hindsightai/hindsight/pull/7102)
  (earliest reset wins when every member is limited), adopted unchanged in
  release v1.3.1. [#7191](https://github.com/hindsightai/hindsight/pull/7191)
  retries ChatGPT overload failures. Neither enforces a pause for a member that
  is merely sorted last, and upstream `main` has no Codex stream pause parsing,
  checked 2026-12-11.
- **Upstream issue:** None after checked 2026-12-11
- **Upstream PR:** None after checked 2026-12-11
- **Regression:** `uv run --frozen pytest tests/test_multi_llm_provider.py tests/test_codex_stream_failure.py tests/test_codex_quota_reset_defer.py tests/test_provider_quota_reset_defer.py`
- **Rollback:** Revert this scoped change; no data or routing rollback is needed.
- **Retire when:** Released upstream skips a member inside a pause it named and
  parks the caller when all members are paused, and passes the bounded
  cooldown and recovery regressions.

## HINDSIGHT-013: Row-lock order across link insert and document replacement

- **Status:** Adopted from upstream, not a fork patch.
- **Source:** [#7322](https://github.com/hindsightai/hindsight/pull/7322)
  (`dcfd4b767a294291bdbe03141044596fda6ef30a`, closes #7217), released in v1.3.2,
  cherry-picked onto the fork with no adaptation. It takes memory rows in
  ascending id order on the link-insert, document-replace, chunk-delete and
  entity-stat paths, so a graph insert holding `FOR KEY SHARE` on an endpoint
  cannot cycle against a replacement deleting that memory.
- **Regression:** `uv run --frozen pytest tests/test_retain_lock_order_deadlocks.py tests/test_chunk_storage_delete_ordering.py tests/test_memory_links_to_unit_id_concurrent_delete.py`
- **Retire when:** The fork's accepted baseline contains v1.3.2 or later.

## HINDSIGHT-014: Release integration safeguards

- **Status:** Active on the v1.3.2 line. Source: [fork integration](https://github.com/0xble/hindsight/pull/167).
- **Restore and reads:** Verify the restore marker against the locked bank row.
  Do not clear an existing target for a legacy marker. Drop a partial restore's
  namespace before the delete commits and frees the public ID, using that same
  transaction for PostgreSQL file rows. Limit observation sources and IDs on
  single, bulk and recall reads before budgeting source text. Resolve inherited
  entity names only from visible
  same-bank sources in detail, recall and tree reads. Keep the legacy store
  interface callable unchanged. Stores without scoped label hydration omit
  those labels from tagged recall and tree reads. A store without scoped detail
  support returns no scoped single or bulk details. Unscoped detail and offset
  pagination keep the original call signatures.
- **Reporting and routing:** Apply the exclusive end before bucketing memories.
  Route `mental-models/search` without `q` to the model with that ID.
- **Workers:** Only hand off full-bank retries to runnable full-bank operations.
  Merge the processing row's durable refresh tags and manual-drain intent into
  the successor before cancelling it, and carry manual-drain intent through
  normal submission deduplication. Require the complete child set before
  repairing pending parent status and return the repaired timestamps.
- **Consolidation replies:** Normalize only complete stringified containers.
  Keep upstream's complete sibling recovery without letting a prefix of an
  invalid verdict authorize writes. Reject duplicate or conflicting recovered
  keys. Allow bounded correction for missing effects and non-object entries
  in `facts[].existing[]` in both schema modes.
- **Regression:** `uv run --frozen --extra all pytest -n2 tests/test_memories_extension.py::test_legacy_store_detail_reads tests/test_memories_extension.py::test_legacy_store_document_page tests/test_consolidation_schema_correction.py::test_invalid_existing_entry_allows_one_bounded_correction tests/test_bank_restore_retry.py tests/test_bank_stats.py::test_stats_partial_hour tests/test_tag_scope.py::test_nested_source_scope tests/test_pages.py::TestMentalModelSearch tests/test_consolidation_retry_dedup_by_bank.py tests/test_consolidation_multi_round_refresh_3411.py tests/test_operation_status.py tests/test_ollama_num_ctx_transport.py`
- **Rollback:** Hold promotion and use the previous qualified source. No data migration.
- **Retire when:** Assess each safeguard independently against released upstream
  using the matching regression above. Keep any guard whose regression still fails.

## HINDSIGHT-008: Worker shutdown and test-process isolation

- **Status:** Active
- **Surfaces:** `hindsight_api/worker/poller.py`, `hindsight_api/main.py`,
  `tests/test_worker.py`, `tests/test_main_module.py`, and
  `tests/test_async_batch_retain.py`.
- **Behavior:** A poller tracks every executor task from creation through
  shutdown, including the registration window, and cancels/drains those tasks
  before releasing claimed rows. Structural async-retain tests mark their
  deliberately undispatched child rows terminal so another test's poller cannot
  claim them after the fixture engine closes. The CLI restores SIGINT/SIGTERM
  handlers after an in-process `main()` call, preserving the test runner's
  process handlers. Production terminal-write exhaustion still exits the worker
  so task recovery happens on restart.
- **Regression:** `uv run --frozen pytest tests/test_worker.py
  tests/test_main_module.py tests/test_async_batch_retain.py` with the offline
  marker filter; the exact-SHA gate registers all three files.
- **Rollback:** Revert the listed source and test changes together; do not
  disable the terminal-write exit or add retries/timeouts.
- **Retire when:** Upstream owns equivalent worker task-drain and in-process
  signal restoration, and the fork's regression coverage remains green.


Upstream source-edit validation ([PR #4893](https://github.com/vectorize-io/hindsight/pull/4893), addressing issue #4831) now runs within the fork's retried apply
transaction. Source locks keep `ORDER BY id`, and a response computed from edited
facts writes neither observations nor consolidation stamps. Source versions come
from `StoredMemory.updated_at` on both strict and fair fetch paths.

Keep the fork's large-backlog fair selector and its opt-in configuration. The
upstream overfetch selector bounds its window to sixteen rounds, while the fork
examines up to 100,000 candidate facts. Use the upstream store helper as the
fallback without widening the configured scope filter. Lane serialization,
stale-reference recovery, atomic language validation and bounded schema correction
remain intentional divergences. Retain their existing regression suites when
upstream changes consolidation signatures or typed store models.

Append strategy retention is upstream-owned: the append path carries
complete caller item instead of copying individual fields (#4590, implemented by
released PR #4778), covered by upstream's `tests/test_retain_append_mode.py`.
The fork's unmatched-rechunk tail handling was removed because it re-extracted
oversized appends and failed `tests/test_oversized_append_keeps_old_facts.py`.
Own PR #4591 is closed and superseded by #4778. Do not update the obsolete
contribution head.

## Observation Metadata Staleness Fence

Issue [#4831](https://github.com/vectorize-io/hindsight/issues/4831) identified a
separate target-observation race from the released source-edit fence in #4893.
A consolidation UPDATE prepared from a stale recall snapshot could overwrite tags
added to the target observation while the LLM was running, even though source IDs
and text were unchanged. The lane validation now locks and compares target tags,
and the UPDATE reads current tags inside its write transaction before merging
source tags. This preserves concurrent metadata changes without inventing a tag
replacement operation. The regression is in
`tests/test_consolidation_temporal_merge.py` and must remain in the patch gate.
Retire this correction only when a released upstream equivalent fences target
observation metadata and passes the regression. Rollback is source-only and must
not rewrite existing observation tags.

Released [PR #4897](https://github.com/vectorize-io/hindsight/pull/4897) owns the
transactional read of current target tags before merging. Preserve that released
store path rather than duplicating it. The fork's lane target-snapshot comparison
remains a residual divergence, not an upstream-owned guarantee.


## Provider Deadlines

The v1.2.0 deadline regressions invoke tool turns through `LLMProvider`, whose
schema-backed `call_with_tools` replaced the removed provider-level methods.
Keep OpenAI and Anthropic tool turns plus the native text/structured cases in
`test_llm_wall_clock_timeout.py`, registered in the exact-SHA fork gate. Every
case must observe the provider's elapsed deadline before the test safety net.

## Exact CREATE Fold Fallback And Dialect Boundary

The fork lane exact-fold snapshot can become stale after an earlier CREATE in the same response semantically rewrites its twin. A failed text CAS must fall through to the normal fold/create path; it is not durable coverage for stamping sources. Shown/reply twins and serialized exact probes must also respect the PostgreSQL-only fold SQL boundary. Exact folding stays enabled on PostgreSQL even when the semantic threshold is 1.0; Oracle preserves CREATE sources through insertion instead.

- **Surfaces:** `engine/consolidation/consolidator.py` and `tests/test_consolidation_fold_fallback.py`.
- **Provenance:** Fork lane snapshot behavior `d7024db7df`; shown/reply preparation `3a44d762c8` and `7fe8846125`.
- **Regression:** `uv run --frozen --extra all pytest tests/test_consolidation_fold_fallback.py tests/test_consolidation_scope_parallelism.py tests/test_consolidation_dedup.py` in a disposable PostgreSQL database. The Oracle case verifies dialect routing, not live Oracle execution.
- **Retire when:** Released upstream provides equivalent exact-fold fallback, dialect routing, and source-coverage guarantees.

## Lane Accounting And Regression Reliability

- **Disposition:** Fork-only correction and regression hardening, compared with upstream release `v0.10.2` (`5fc4ce20917b916240cef27c212c387a177f115b`) and pinned upstream main `d863f78aa24408583d69bbc32203649fc6fc230a`. Neither has the fork's stale-reference retries, pending-conflict counters, within-scope lane dispatcher, or these lane regressions. Do not report these findings as upstream defects.
- **Preflight:** Read upstream `AGENTS.md`, `CLAUDE.md`, `CONTRIBUTING.md` and `.claude/skills/code-review/SKILL.md` at the pinned revision. The initial proposal was to preserve committed DELETE totals and pending-leaf counts, then replace entry/sleep-based race probes with completed-read/event barriers and guaranteed task cleanup, without changing dispatch or retry policy.
- **Related upstream design:** [Issue #4063](https://github.com/vectorize-io/hindsight/issues/4063#issuecomment-5537536098) explicitly keeps same-scope calls serial for an up-to-date observation view. The fork's opt-in lanes remain an intentional throughput/safety tradeoff, with ordered apply, snapshot validation and bounded stale retries; this patch does not relax those fences. Adopted upstream [PR #4893](https://github.com/vectorize-io/hindsight/pull/4893) (`ff7f96ce23dd1c40359b95ad3242e2f4539bcef0`, already in `v0.10.2`) validates edited source facts, not observation snapshots or pending-conflict accounting. It is related prior art, not a replacement. No new upstream contribution is made: the smallest correction belongs to the existing fork lane owner, not a new upstream scheduler.
- **L1 provenance and behavior:** The exhaustion `continue` in `d145ee52c9` bypassed DELETE accumulation; `39ebfb19ff` retained earlier-scope action results but not their DELETE totals. Deferred-count initialization came from `1514828518`. Preserve committed deletions once and count distinct pending conflict IDs without stamping or failing them. The new multi-scope regression deletes a real row, exhausts three stale attempts on the later scope, and expects deleted=1/deferred=1/processed=0/failed=0 with the source still pending. RED: two counter assertions failed and the invalid-content control passed; GREEN: all three pass.
- **L3 provenance and behavior:** `d7024db7df` marked the bounded lane probe `slow`, excluding both cases from the offline gate. Keep its measurements and correctness assertions, remove that mark, and accept the current recall `config` argument. RED under the gate's marker filter: two deselected/zero selected; after inclusion, both exposed a stale callback signature. GREEN: both cases pass, taking about three seconds each in the focused qualification run.
- **L4 provenance and behavior:** Early stale-read barriers originated in `d145ee52c9` and `df8c419f27`; timing-based overlap in the fair selector came from `77c005423c`. Release recall barriers only after both/all three SQL snapshots finish, capture each call's ordinal before awaiting, and assert the original snapshots and fresh retry. Replace failed-preparation and fair-selection sleeps with event rendezvous. Drain cancelled jobs inside the patch lifetime and again before bank teardown, including injected setup failure. RED: two prematurely released read barriers fail; setup-interruption without cleanup fails; unconditional successor release fails the ordered-apply probe. GREEN: completed-read, interrupted-cleanup, ordered-apply and fair-overlap cases pass.
- **L5 provenance and behavior:** `120d5d0822` supplied the apply-time capacity guard and its insufficiently synchronized regression. Force both completed preparation counts to be zero before either batch may apply. RED with only the apply-time guard disabled: two observations exceed the cap of one. GREEN with the real guard: one observation, both sources stamped. This is stronger proof of an existing fence, not another production scheduling change.
- **Regression:** From `hindsight-api-slim`, use a disposable PostgreSQL database and run `tests/test_consolidation_scope_parallelism.py`, `tests/test_consolidation_fair_selection.py` and `tests/test_consolidation_lane_benchmark.py` with the offline gate's marker filter, plus the atomicity, fold-fallback, schema-correction, retry-budget, failure-isolation, prompt-budget, deadlock and dedup suites. Qualification used worker-isolated `pg0://qualify-r2-consolidation`, offline local models and synthetic LLM responses; the expanded run passed 206 tests. These measurements prove mechanics, not live-provider throughput or live Oracle behavior. CI wiring belongs to `maintenance/ci.md` and must continue selecting these non-slow cases.
- **Client parity:** Keep lane parallelism, fair group selection, the round correction budget, and the pre-call context budget in the TypeScript `updateBankConfig` wrapper as well as the Python wrapper and generated schema. The same wrapper must forward the [original-file deletion setting](file-preservation.md) and [generated-language policy](language-integrity.md). Verify the outgoing payload with `hindsight-clients/typescript/tests/bank_config_full_surface_mapping.test.ts`. The upstream client does not define these fork settings.
- **Update/retire:** Reconcile this correction with any future lane, stale-snapshot or counter change together with [bounded schema correction](schema-correction.md). Retire only when released upstream supplies equivalent behavior and passes the completed-read, cancellation, counter and apply-capacity regressions. Rollback is source-only; never reset pending facts or replay earlier committed scope writes. Fork publication and independent review remain the integrating parent's responsibility.

## Offline Normalized-Index SQL

The fork-only normalized-observation index revision `e6f7a8b9c0d1` was introduced by `621dda7e65`; it is absent from release `5fc4ce20917b916240cef27c212c387a177f115b`. Its invalid-index catalog probe returned no result in offline Alembic mode and aborted SQL emission. Skip only that catalog probe during `--sql` generation; retain online interrupted-index recovery and concurrent/idempotent index DDL. `tests/test_alembic_dag.py` renders the real upgrade/downgrade using offline PostgreSQL operations for default and tenant schemas, without opening a connection. Existing online normalized-index regressions preserve recovery coverage. Upstream guidance was pinned at `d863f78aa24408583d69bbc32203649fc6fc230a`; targeted Alembic-offline search found no equivalent fix. Retire this divergence with the owning exact-CREATE fold behavior, not merely an upstream migration rename.

## HINDSIGHT-010: Total OpenAI-compatible request deadline

- **Status:** Active on a branch based on deployed `ad4f7587931eec0b39607e9a4736acd09b6c63db`; source publication is not activation.
- **Behavior:** Keep the resolved per-request timeout as a wall-clock cap for structured, free-form, tool, and native Ollama requests, even when the upstream sends keepalive bytes. SDK deadline expiration remains `APITimeoutError`, so existing retry counts, backoff, and error classification do not change.
- **Adopted source:** Related upstream [#4784](https://github.com/vectorize-io/hindsight/pull/4784), merged as `878f43998dfc0e95257f8f09893d945d3da045b7`. The fork narrows that solution to the OpenAI-compatible provider and retains SDK timeout classification rather than exposing a new bare `TimeoutError` on the SDK path. No upstream publication is authorized for this delivery.
- **Configuration:** Dedup already wraps the consolidation provider via `with_config`; its distinct trace label does not select a global timeout. Preserve the regression proving consolidation `300` wins over global `120`.
- **Regression:** `tests/test_openai_total_deadline.py`, `tests/test_llm_timeout_propagation.py`, `tests/test_llm_transport_diagnostics.py`, and `tests/test_consolidation_dedup.py`.
- **Retire when:** A released upstream implementation adopted by the fork passes these regressions while preserving timeout classification and retry semantics. Do not duplicate the deadline if that implementation is reconciled.
- **Rollback:** Revert this scoped provider change and tests; no data rollback or runtime activation is part of source rollback.

## Worker Nonterminal-Write Recovery Qualification

- **Provider-batch rescue (v1.2.0 review):** Normal own-task recovery intentionally
  skips `result_metadata.batch_id`. After a retry/defer write fails, explicitly
  reset only that stopped task's owned, processing, payload-backed provider-batch
  row to pending. Preserve its payload, provider metadata and retry count; do not
  run the broad startup batch sweep against other live work. Read the exact row
  back before treating rescue as landed: an owned processing row still present
  retries through the existing write deadline/exit boundary. A normal recovery
  UPDATE's positive row count already proves its handoff: stop there so a newly
  claimed execution cannot be mistaken for the old provider batch. Verify batch
  handoff inside its update transaction before another claimant can race it.
  Disposable pg0
  regressions cover both retry and defer, sixth-attempt recovery and deadline
  exit/startup recovery, cancelled/reassigned rows, unrelated same/other-worker
  claims, exhausted normal retry budgets and a missing-payload no-op. The latter
  must exit rather than silently forget an unrecoverable row.

- **Disposition:** Fork-only integration repair at upstream release `v0.10.3`
  (`eb6df499d35300e5b2f3f029b2e6adda04ed90f8`). The fork's retry/defer
  reconciliation stopped after five failed reclaim attempts, leaving a live
  worker's forgotten row `processing`. Reuse `_write_terminal` for reclaim:
  bounded backoff for the existing 300-second deadline, then `_exit_process`
  for same-worker startup recovery. Remove the separate short retry ceiling.
- **Contracts:** Keep pending/retry-count reconciliation and cooperative
  cancellation fences; never convert retry or deferral into terminal failure
  or record a terminal metric. Keep operation-targeted reclamation and stop
  after a returned exit boundary rather than continuing to later rows.
- **v1.1.0 adoption:** Released [#5813](https://github.com/vectorize-io/hindsight/pull/5813)
  stops terminal-write retries when the operations table was dropped. Keep that
  missing-relation proof on the shared write primitive used by fork reclamation,
  without treating transient outages as deletion or changing retry/defer metrics.
  Qualify `tests/test_worker.py::TestTerminalWriteToADroppedSchema` with the
  reclaim-outage regressions above.
- **Upstream guidance:** Read `AGENTS.md`, `CLAUDE.md`, `CONTRIBUTING.md` and
  code-review guidance at the frozen release; the independent proposal preceded
  the upstream tracker search.
  Adopted [#5380](https://github.com/vectorize-io/hindsight/pull/5380), resolving
  [#5377](https://github.com/vectorize-io/hindsight/issues/5377), supplies the
  deadline/exit primitive; retain it rather than adding another retry engine.
  This integration bug does not require a new upstream issue or PR.
- **Regression:** `tests/test_worker.py::TestTaskReleaseOnStop`, especially
  `test_retry_defer_reclaim_outage_cannot_strand_live_worker`. Both retry and
  defer paths use real disposable PostgreSQL claims. A sixth-attempt recovery
  passes the old ceiling; permanent outage patches `_exit_process` and proves
  same-worker recovery returns the claim to pending with retry count preserved.
  No test kills its interpreter. Keep the existing transient and terminal-write,
  shutdown, parent-status and cancellation regressions.
- **Qualification evidence:** All four outage cases fail on the `aa7d9724f`
  worker path and pass in the current 190-test focused API run. The tests use a
  named disposable pg0 on free port 5598 and no skips or expected failures.
  The deadline exit can stop an embedded API too, as upstream specifies;
  restart recovery requires the same worker ID (replacement identities retain
  the existing decommission-worker recovery contract). Final exact-candidate
  nightly qualification and any runtime adoption remain parent-owned.
- **Retire/rollback:** Reconcile with upstream nonterminal-write adoption only
  when these fork retry/cancellation contracts still pass. Rollback is source
  only, never a database status reset or runtime restart.

Run the API-local regression commands from `hindsight-api-slim`.


## v1.1.0 Decision And Provider Boundaries

The delta-refresh decision gate must AND the current caller's forced tag groups
with the stored page filter before listing candidates. Neither decision-model
input nor dry-run `based_on` may contain evidence outside that intersection.
The gate keeps its existing opt-out, cap and decision-failure fallback to reflect.
Reflect round consumers must use native `_TimedToolResult` objects, retaining
`duration_ms` during pruning and lower-layer hiding, and passing through errors
and failed-pruning results unchanged.

The LLM request extension applies its existing credential-header policy to
configured headers in `extra_body` as well as provider defaults. LiteLLM promotes
`extra_headers` and `headers` into effective request headers. Credential-bearing
`headers` must be refused with a tenant key because that alias is not rebound by
the provider's per-request `extra_headers` override. Harmless headers remain valid,
and refusal messages contain header names only.

Failed delta edits use `_preserve_and_fail`, `update_mental_model`, and the
existing failure-history writer. Keep persistence assertions for both
`refresh_skipped` and `outcome`, with previous content and refresh watermarks
preserved. No public schema changes are needed for these adaptations.

From `hindsight-api-slim`, run:

```bash
uv run --frozen --extra all pytest -n 1 tests/test_mental_model_delta_gate.py tests/test_reflect_decision_orchestrated.py tests/test_refresh_outcome_metadata.py tests/test_llm_request_extension.py
```

The single xdist worker owns a uniquely named disposable pg0 instance, selects
a free port and drops the instance at teardown.
Source probes do not replace this test boundary or authorize runtime adoption.

The retained-label no-op regression uses the engine's database adapter pool for
store calls, not the legacy raw asyncpg pool. Preserve its tag and `updated_at`
assertions, including the real relabel operation, when adopting store interfaces.
