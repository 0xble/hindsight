# Generated-language integrity

Part of the root [maintenance contract](../MAINTENANCE.md).

Keep generated-language enforcement distinct from OCR evidence admission;
use the configurable policy below without destructive changes to source facts.

## HINDSIGHT-005: Generated-language integrity

- **Status:** Active
- **Commits:** `ac28c9a`, `662064e`, `9f9130d`, `01fe0e5`, `e937bd6`, `c695c32`,
  and the source-relative prevention stack `bfc0475`, `90e7f6d`, `01072d5`,
  `276e9a1`, `e91576b`, `7a97026`
- **Surfaces:** generated-language source profiling, retain extraction,
  consolidation, configuration, metrics, multilingual documentation, and focused
  language-integrity tests. The prevention stack adds
  `engine/language_integrity.py` per-output verdicts and code-span exemptions,
  `engine/consolidation/consolidator.py` original-chunk retrieval and pre-write
  dedup checks, `engine/retain/fact_extraction.py` per-dimension validation, and
  the `tests/test_language_prevention*`, `tests/test_language_code_spans.py`, and
  `tests/test_consolidation_language_sources.py` suites.
- **Behavior:** Conservatively profile source language once outside async hot paths,
  detect confident generated drift with maintained `py3langid`, and emit bounded
  metrics in the default `observe` mode. Operators may select `retry` to add generic
  source-language guidance, regenerate once, and then preserve availability by
  accepting a persistent mismatch. Explicit fail-closed `reject` leaves source facts
  unmodified and eligible for an operator-controlled retry. `off` disables the guard.
  Retain Batch API remains available in `off` and `observe`; `retry` and `reject`
  route through the live provider path so enforcement cannot be bypassed by batch results.
  The guard abstains on short, ambiguous, materially multilingual, and unsupported
  same-script inputs. Before aggregate generated-language abstention, a dependency-free,
  source-relative script check catches substantial unquoted non-Latin prose absent from
  a source with minimum Latin evidence while preserving copied quotations, literal code,
  short names, and legitimate non-English sources. Source code literals remain
  available as evidence when a generated fact restates their values in prose.
  Bounded source-backed affix matching preserves word-script name inflections
  without raising the prose threshold or applying stem matching to CJK.
  Substantive semicolon-delimited foreign-language clauses also contribute
  source evidence when the whole document has a confident primary language;
  same-script clauses require independent marker corroboration to avoid
  admitting classifier noise from technical prose. Short independently
  classified segments retain their evidence when the aggregate is ambiguous.
  The source-relative prevention stack replaces aggregate checked/abstained
  counters with per-output `copied`/`preserved`/`mismatch`/`unchecked` verdicts,
  fails closed on detector failure, checks retain dimensions separately from
  deterministic `When:`/`Involving:` labels, and checks consolidation output
  (including final dedup merges against the update anchor and nearest twin)
  against bank-scoped original chunks rather than already-generated fact text,
  before any batch write. Recognizable fenced or inline code and
  source-evidenced quotations stay exempt. `tests/LANGUAGE_PREVENTION.md` holds
  the full contract and the rollout and recovery procedure.
- **Log volume:** Every per-output verdict is counted by the `language_integrity`
  metric. Only `mismatch` verdicts log at INFO, and each corrective retry
  (retain, consolidation, consolidation dedup) logs a
  `generated_language_mismatch` warning. `copied`, `preserved` and `unchecked`
  verdicts log at DEBUG, because one INFO line per generated field made up
  about 39% of server stdout. Keep this split when adopting upstream logging
  changes. `test_safe_evaluation_logs_only_mismatch_verdicts_at_info` owns it.
- **v1.2.0 persisted dimensions:** Upstream now stores `where` in fact text.
  Include it in the per-dimension language check and malformed-string guard,
  alongside `when`, `who`, and `why`. Foreign-language `where` prose must trigger
  the same bounded correction in retry/reject modes. Structured values must
  never be stringified into persisted text or bypass the language check.
  `tests/test_language_integrity_retain.py` owns these regressions.
- **v1.1.0 test adaptation (2026-10-30):** The released consolidation path
  copies Pydantic responses before reference and language validation. Use the
  response model's `model_construct` in malformed-reference fixtures instead
  of `SimpleNamespace` response containers. Keep the original-chunk authority,
  prior-source union, bank isolation and pending-source assertions unchanged.
  A typed response still failing those assertions would falsify the stale-double
  diagnosis and require a source correction. Operation-boundary engine doubles
  also supply the backend used by released document-history finalization.
- **Fence provenance:** Fork commit `7a970264dab927b53df9e2faa3efe0f07cd28dc9`
  still dropped any newline-terminated opening text, even prose. Strip an opening
  line only when empty or a syntactic language tag; retain prose before the first
  newline for classification, including when followed by genuine code. This is
  fork-owned and covered by `tests/test_language_code_spans.py`.
- **Minority-language authority (round-2 M2):** Fork-owned, not a regression in
  upstream release `v0.10.2` (`5fc4ce20917b916240cef27c212c387a177f115b`), which
  has no `engine/language_integrity.py`. The early script veto comes from
  `bfc0475a122164cfe3bfad7a34cd850a2137f1c8`; qualification commit
  `eca183958baf91776e49036574aecbfd1d239da2` also applied same-script lexical
  confirmation to cross-script source clauses. Keep accepted source-language
  and script evidence together: a substantive minority clause can authorize
  paraphrases below the aggregate mixed-language share. Quoted/code-only source
  text cannot confer that authority, nor can an uncited source. Supported scripts
  do not license unsupported languages or a third script. The owning regressions
  are in `tests/test_language_prevention_review.py`.
- **Code-literal recognition (round-2 M3):** Fork-owned line allowlist from
  `276e9a13ac97357d553faa07f903aefe92d9061b`, also absent from that release.
  Syntax-validated Python statements/suites and JSON containers supplement the
  existing line recognizer; never execute code or trust a fence tag alone.
  Keep the fallback's residual prose visible, including bare quoted expression
  statements beside calls. `tests/test_language_code_spans.py` owns the calls,
  loop, JSON-string, and foreign-prose counterexamples. Python accepts Unicode
  identifiers: do not use syntax validity to exempt non-ASCII letters in AST
  identifier fields (including annotation/assignment names, calls, attributes,
  arguments, imports, and pattern bindings). Keep literal string values exempt,
  including Chinese JSON strings. The three CJK/Japanese annotated-assignment
  and call-shaped prose cases are `mismatch` at `d7554cf` but incorrectly
  `preserved` at `92d44c8`; the identifier guard restores `mismatch` without
  changing the await/call/loop/JSON controls. These corrections use
  verdict policy `source-spans-v4`; they do not change enforcement modes.
- **Regex identifier parity (v1.2.0 review):** A syntax-rejected Unicode identifier must not become code through the regex fallback. Use ASCII regex identifiers and inspect fallback NAME tokens, including arguments in permissive regex groups, while preserving quoted string data. Inline/fenced `return`/`raise`/`yield`, assignment, JS declaration and argument-shaped CJK prose retain their full residue and REJECT verdict. `test_reject_mode_rejects_unicode_return_prose_after_correction` exercises real retain extraction and its bounded corrective retry. The old JS string-data control now uses an ASCII `label` identifier; Unicode identifier exemption is intentionally disallowed on both recognition paths. No enforcement mode or provider routing changes.
- **Backtick string data (v1.2.0 review follow-up):** Mask complete, non-interpolated
  JS backtick strings only for the fallback's Python NAME-token check; recognize
  code and retain residual prose against the original text. Python tokenization
  otherwise mistakes foreign string contents for Unicode identifiers. Backticks
  inside other strings or comments must not hide adjacent Unicode names; leave
  template interpolations visible because they can contain identifiers. Unparsed
  slash/regexp syntax stays conservative rather than trusting a partial JS lexer. Fenced
  Spanish, French and CJK string data remain exempt, while same-line/next-line
  foreign prose and Unicode declaration/interpolation names remain REJECT controls
  in `tests/test_language_code_spans.py`. No enforcement or routing changes.
- **String-literal exemption (follow-up L):** Deliberately preserve string-literal
  contents as code data, including `note("<Spanish sentence>")` inside backticks
  or a `python` fence, just as Chinese values in fenced JSON containers stay
  exempt. This widens the older `d7554cf` line allowlist by design, not by
  treating foreign prose as an ASCII identifier. Python syntax-exemption
  identifiers must be ASCII; string-literal data does not confer identifier or
  source-language authority. A bare top-level string statement remains prose,
  including one after a call: it has no enclosing call argument, assignment, or
  JSON container to establish a data role. The existing nested-expression guard
  applies that distinction throughout a Python suite; adjacent prose remains
  subject to REJECT. `test_foreign_string_call_arguments_are_deliberately_exempt_data`
  asserts the `preserved` verdict in both wrappers; the bare-string-after-call,
  JSON-scalar and Unicode-identifier counterexamples remain rejection controls.
  No language-integrity implementation or enforcement mode changes in this repair.
- **Python comments (follow-up M):** Comments are prose, not code data. The
  syntax recognizer's AST discards them, so tokenize every span it accepts and
  return COMMENT token text to the classified residue. This applies to inline
  call/assignment comments and comment-only lines inside accepted Python suites.
  Keep executable syntax and string literals exempt, including `#` within a
  literal. If tokenization fails, keep the original span visible rather than
  erasing unproven text. The three Spanish reviewer reproductions are
  `preserved` without REJECT failures at `fcbb8cf` and now `mismatch` with REJECT
  failures against an English source; English-comment controls pass. The
  `test_language_code_spans.py` suite has 59 passing cases, including existing
  string-data, JSON, bare-string, and Unicode-identifier controls. This changes
  code-span residue only, not enforcement modes or the string-data decision.
- **Round-2 upstream alignment:** Guidance pinned at
  `d863f78aa24408583d69bbc32203649fc6fc230a`: `AGENTS.md` delegates to `CLAUDE.md`;
  `CONTRIBUTING.md` and the referenced code-review standards were also examined.
  After proposing source-evidence/script reconciliation and syntax recognition,
  searches for language integrity, multilingual behavior, and the affected symbol
  found no upstream equivalent for M2/M3. Checked 2026-10-01: #4016 remains closed
  as not planned; #4018 and bank-policy proposal #5029 remain closed unmerged.
  [The human review of #4018](https://github.com/vectorize-io/hindsight/pull/4018#issuecomment-5510660919)
  rejected `langdetect`, synchronous/repeated profiling, false rejections, and
  an unconfigurable fail-closed boundary, preferring prompt fixes. Merged
  [#4410](https://github.com/vectorize-io/hindsight/pull/4410),
  [#4432](https://github.com/vectorize-io/hindsight/pull/4432), and
  [#4447](https://github.com/vectorize-io/hindsight/pull/4447) change retain prompts,
  language evals, and real-model test budgets, not this validator. Keep this
  opt-in fail-closed enforcement and off-loop profiling as intentional fork
  divergence; the proposal remains valid without adding a dependency, changing
  prompts, or adopting bank policy.
- **Enforcement gate:** prevention is only in effect with
  effective bank-resolved `llm_language_integrity=reject` and process-level
  `HINDSIGHT_API_LLM_OUTPUT_LANGUAGE` unset. The shipped default stays `observe`,
  which records verdicts and accepts mismatched output. `retry` corrects once and
  then accepts. The mode resolves through global, tenant, bank and retain-strategy
  overrides.
  Output language remains process-scoped. A bank-only mode update leaves other
  banks inheriting their existing policy.
  Changing the mode on a running service is a separate authorized rollout, not
  part of landing or installing this source.
- **Upstream issue:** [#4016](https://github.com/vectorize-io/hindsight/issues/4016),
  closed as not planned after checked 2026-09-04
- **Upstream PR:** Direct predecessor
  [#4018](https://github.com/vectorize-io/hindsight/pull/4018), closed unmerged after
  maintainer review; this implementation replaces rather than extends that design
- **Regression:** from `hindsight-api-slim`, with an isolated test database,
  `HINDSIGHT_API_DATABASE_URL=pg0://language-prevention-review:55783 HF_HUB_OFFLINE=1`
  `uv run --frozen --extra all pytest -n 0 tests/test_language_integrity.py`
  `tests/test_language_integrity_retain.py tests/test_consolidation_retry_budget.py`
  `tests/test_fact_extraction_retry.py tests/test_language_prevention.py`
  `tests/test_language_prevention_atomicity.py tests/test_language_prevention_dedup.py`
  `tests/test_language_prevention_review.py tests/test_language_code_spans.py`
  `tests/test_consolidation_language_sources.py tests/test_consolidation_batch_atomicity.py`
  `tests/test_consolidation_dedup.py tests/test_worker_retry_knobs.py`. The `all`
  extra is required: the atomicity and dedup suites need the embedded `pg0`.
  `tests/test_consolidation_output_language.py` and
  `tests/test_retain_reflect_output_language.py` use live-provider fixtures and
  stay out of this offline run.
- **Rollback:** Set the effective policy to `off` at the affected bank and
  strategy scopes, or at process level if no overrides exist. A process-level
  `off` does not override a bank-level `reject`. Then revert the HINDSIGHT-005
  patch stack and remove `py3langid` from the lockfile.
- **Retire when:** A released upstream build enforces an equivalent configurable,
  non-destructive-by-default language-integrity policy and passes these focused
  regressions.


## HINDSIGHT-008: Bank-Scoped Language Policy

- **Status:** Maintained fork divergence, 2026-10-01.
- **Source:** `hindsight_api/config.py`, `hindsight_api/config_resolver.py` and
  `tests/test_bank_language_integrity.py`.
- **Behavior:** Expose the existing `llm_language_integrity` through the current
  BankConfig API, without changing the process default or static output language.
  The mode follows global, tenant, bank and retain-strategy resolution. API writes
  validate the four declared modes. Invalid legacy bank or tenant values inherit
  rather than reaching the operation. Null modes inherit at every override layer,
  including strategies, so a null cannot silently turn an inherited reject into
  observe. Other nullable strategy fields preserve their existing behavior.
  Retain and consolidation read the enforcement policy uncached at operation
  boundaries, then overlay only `llm_language_integrity` onto the otherwise cached
  configuration. Retain's policy read also resolves current explicit/default
  strategy overrides uncached, so stale strategy modes or a changed default cannot
  bypass a newer reject. Remote edits affect the next operation without waiting
  for the worker's bank-info TTL; they do not change an already-running operation.
  If that fresh bank-config read fails, the error is propagated and the operation
  fails closed rather than silently inheriting the global mode; the failure is not
  cached. Ordinary cached reads retain their existing empty-on-read-error behavior.
- **Upstream:** Pinned preflight at `ec39e10900c6a971f1a73cd37402228d5cccaa25`.
  [Issue #4016](https://github.com/vectorize-io/hindsight/issues/4016) and the
  [unmerged predecessor #4018](https://github.com/vectorize-io/hindsight/pull/4018)
  supply historical context, not upstream acceptance of this scoped extension.
- **Configuration exposure regression (v1.1.0):** The public bank config has
  grown past the old 60-field heuristic. Assert exact configurable-field
  membership and disjointness from all static and credential fields, retaining
  the explicit sensitive-field exclusions. Increasing a field-count bound is
  not proof of the no-secret/static-field-leak contract.
- **Python convenience client:** Preserve `llm_language_integrity` across the sync and async bank-config methods, forwarding and HTTP payload. The wrapper defaults to `None` to leave overrides unchanged, not the server's `observe` default. Keep bank-config coverage, HTTP payload tests, async/sync parity and the public-client bank-configuration story in the native gate when adopting wrapper changes. Generated BankConfig calls remain the explicit-null boundary for restoring inheritance.
- **Regression:** `uv run --frozen pytest -n 0 tests/test_bank_language_integrity.py
  tests/test_bank_config_value_types.py tests/test_language_integrity_retain.py`.
  The blackbox `hindsight-system-tests/tests/test_50_banks_and_config.py` story
  checks actual API isolation, invalid-write rejection, null and full reset.
  These tests prove configuration and enforcement mechanics with scripted output,
  not semantic quality with a real model.
- **Rollout:** Independently review and qualify the source, then deploy between
  consolidation rounds. Read back the target bank's effective mode and overrides.
  BankConfig updates need no schema migration. This patch introduces no model,
  provider, consolidation-routing or output-language change.
- **Rollback:** Restore the logged bank/strategy mode overrides through BankConfig
  before reverting the allowlist extension. A null bank mode inherits its tenant
  or process policy and is not necessarily off.
- **Retire when:** Upstream supplies bank-scoped validated language policy and the
  focused regressions pass.

Run the API-local regression commands from `hindsight-api-slim`.
