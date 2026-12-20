# OCR evidence admission and terminal failures

Part of the root [maintenance contract](../MAINTENANCE.md).

Reject unusable OCR without discarding useful sparse, multilingual, or partially
uncertain evidence or parser fallback. Admission and typed terminal status must
remain compatible for callers.

## Raster metadata admission (v1.2.0 review)

MarkItDown's raster ImageConverter normally prepends ExifTool metadata and a
`# Description:` wrapper. Its OCR-enabled registration now returns only the raw
provider description in the existing string result. Metadata must not turn
`No visible text`, refusal, an empty response, or a missing response into admitted
evidence. Keep the registry's existing quality check, typed no-text/refusal
outcomes and fallback ordering. The regression in `test_markitdown_parser.py`
uses the real converter selection with a metadata-producing ExifTool boundary
and synthetic description boundary, verifies fallback after both no-text and
refusal, and preserves valid image text without metadata. Text/document parsing,
configured OCR endpoint/model/prompt and the separate PDF path are unchanged.

## HINDSIGHT-001: OCR evidence admission

- **Status:** Active
- **Commits:** `2fa19ab`, `83d7ad3`, `8c107c6`, `19357a9`, `b684912`, `60128d9`, `3068ac09`
- **Surfaces:** `engine/parsers/{__init__,ocr_quality}.py`, `tests/test_ocr_quality.py`
- **Upstream issue:** https://github.com/vectorize-io/hindsight/issues/3897
  is closed. The maintainer requests an actual sanitized input and model reply
  before reopening. Retain the fork divergence rather than reopening the issue
  without that evidence.
- **Upstream PR:** [#4047](https://github.com/vectorize-io/hindsight/pull/4047),
  closed unmerged: the maintainer preferred explicit MarkItDown flags over heuristics.
  The admission policy remains an intentional fork divergence.
- **Mixed-chain precedence (M1):** Relative to released base
  `5fc4ce20917b916240cef27c212c387a177f115b`, this is fork-owned: OCR rejection
  entered in `996c59b9268f58f3e2059079b563adfa5f467b59`; the `nonempty_error`
  slot in `27fcb7b95013afaf4fb4253927b4dcca390921ba` still let a later OCR
  rejection hide a provider/transport failure. Preserve an unclassified error
  separately, in either parser order, rather than settling a retryable mixed
  chain as `low_quality_ocr`. Unsupported file types are deterministic: they
  must not outrank a capable parser's OCR rejection, even with trailing empty
  results. Keep OCR errors separately from unsupported-type errors; only
  transient/unclassified failures take priority. Exhaust fallback first; a useful
  result still succeeds and low-quality-only or low-quality/unsupported chains
  still have typed OCR details.
  `tests/test_ocr_quality.py` checks the raised error and failure metadata,
  including wrapped errors and a trailing empty parser.
- **Fence/sparse-text provenance:** The optional-newline wrapper bug originated
  in fork commit `f7a140b6ad68e5ab9e56fcc6ef7bddb0c572bd2a`; unconditional
  UI-only rejection originated in `08de007103ba1de80a805301ded41847de8e8f11`.
  Preserve single-line fenced transcriptions. UI rejection requires distinct
  corroborating cues including a control; a lone label or timestamps alone
  are not sufficient evidence of unusable OCR.
- **No-text distinction:** An explicit raster-image response such as `No visible text` sets an internal confirmed-no-text flag and may become the typed `no_extractable_text` outcome through parser fallback. Provider refusals remain `low_quality_ocr` with `refusal_or_no_text_response`; symbols-only output, PDFs and other `no_meaningful_text` results remain low-quality OCR. This intentionally narrows the reclassification to confirmed raster-image absence rather than every empty-looking OCR response.
- **Regression:** `uv run --frozen pytest tests/test_ocr_quality.py`
- **Rollback:** Revert the listed commits in reverse order and rerun the regression.
- **Retire when:** A released upstream build provides equivalent admission,
  fallback, privacy, sparse-text, and multilingual behavior and passes this test.

## Transient OCR transport recovery

- **Status:** Active fork repair; no runtime activation or failed-operation replay.
- **Problem:** `file_convert_retain` previously settled every conversion error as
  terminal, including TLS bad-record-MAC/connection failures from image OCR.
- **Behavior:** Classify OpenAI connection/timeout errors, HTTPX transport errors,
  SSL errors and their parser cause/context chains as retryable. Inspect
  MarkItDown's `attempts[].exc_info` because that aggregate need not chain the
  original exception. Use the existing worker retry limit and backoff; preserve
  deterministic parse/unsupported/empty/low-quality outcomes as terminal.
- **Transport identity:** PDF OCR applies the released shared OpenAI-compatible
  User-Agent helper inside its disposable worker. Canonicalize operator header
  casing in that helper so the SDK does not emit its default alongside an
  operator override. `tests/test_pdf_ocr.py` checks actual wire headers and
  preserved custom headers; `tests/test_openai_client_user_agent.py` remains
  registered in the gate beside the OCR regressions.
- **Provider budget:** Image and PDF OCR use existing `HINDSIGHT_API_LLM_MAX_RETRIES`
  (default 3). PDF retries remain inside the existing request/document elapsed
  deadlines and transport classification crosses its process boundary without
  provider text or credentials. Whole-document deadline exhaustion remains
  terminal; only provider per-request timeouts are retryable. Certificate
  verification failures (including wrapped SDK errors) remain terminal at the
  worker boundary. Other SSL failures include deterministic misconfiguration
  such as `WRONG_VERSION_NUMBER`; these consume the bounded SDK/worker retry
  budgets before failing rather than being diagnosed as configuration errors.
  Retain/consolidation already use the resolved
  global/per-operation LLM retry configuration; retain SDK `max_retries=0` there
  to avoid multiplying retries or violating bounded single-completion corrections.
- **Verification:** `tests/test_file_transport_retry.py` covers worker cap/backoff,
  direct/wrapped/aggregated errors, deterministic terminal controls, cycle safety,
  PDF worker sanitization and actual fresh socket recovery for OCR/PDF/retain/
  consolidation. It is registered in `bin/ci` beside existing OCR regressions.
- **Upstream preflight:** Read guidance and code-review rules at
  `30d547ba00989297057a9679f2d59f30a554b240`. Independent proposal: classify
  only transport failures and reuse existing worker/SDK retry policies. Tracker
  searches found no bad-record-MAC fix; issue [#5498](https://github.com/vectorize-io/hindsight/issues/5498)
  discusses manual file retry and explicitly distinguishes transient conversion
  failures from missing OCR capability. This patch is automatic transport-only
  recovery, not a manual replay API or a new retry engine.
- **Retire/rollback:** Reconcile when a released upstream build passes these
  regressions with bounded retries and terminal evidence exclusions intact.
  Rollback only these source changes; never reset operation state or restart the
  service as part of rollback.

The PDF real-client story resolves the released `F1`-style source id from the
matching user-batch fact rather than scanning for historical UUID prompt lines.
Retain its real worker, original-byte readback and observation-lineage assertions.

## HINDSIGHT-004: Structured OCR terminal failures

- **Status:** Active
- **Commits:** `1fe5fce`, `f405858`, `fd7fca5`
- **Surfaces:** API operation-detail models/status persistence, checked-in OpenAPI
  contracts, generated Python/TypeScript/Go/Rust clients, `hindsight-clients/rust/build.rs`,
  and `scripts/generate-clients.sh`
- **Behavior:** Failed `file_convert_retain` operations expose a stable, discriminated
  `low_quality_ocr` detail with the OCR quality reason, so callers can settle
  deterministic evidence exclusions without parsing error prose. Retries clear
  stale terminal details, and generated clients accept both supported detail types,
  including raw dictionary and JSON Pydantic validation nested in operation responses.
- **Image skips:** Exhausted empty extraction or OCR with no meaningful text or
  excessive uncertainty on image inputs records terminal `skipped` with
  `failure_class=no_text_image`. Provider refusals and non-image conversion
  failures remain actionable. Skipped jobs are retained for the operation
  retention window and cannot be retried in place.
- **Metadata fixture ownership:** The PostgreSQL operation-metadata fixture patches
  `engine/schema.py`, the released `fq_table` resolver, so its temporary table
  receives the native updates. Preserve metadata, rollback and terminal-state
  assertions when schema ownership changes.
- **Nullable discriminator correction (L7):** The Python/Go oneOf wrappers were
  introduced by fork `fded26c852a11c2ffc2b99a106544c4ce3ec3979` after released
  base `5fc4ce20917b916240cef27c212c387a177f115b`; upstream's single refresh
  detail had no such union. Python trial decoding counted JSON null as two
  matches; Go chose a shape even when `operation_type` named another variant.
  Keep `scripts/patch-operation-details-client.py` as the source owner for both
  generated wrappers. Run its language-specific hook after each language's
  generation; null represents no actual instance, unknown/missing discriminators
  and mismatched shapes are rejected, and parents retain absent/explicit-null
  semantics. Reapplying the patch must be byte-idempotent and changed generator
  boundaries must fail without rewriting the target.
- **Rust inline-enum qualification (v0.10.3):** `hindsight-clients/rust/build.rs` detects normalized enum titles reused with different wire values and scopes only colliding inline enums by schema/property path before Progenitor generation. This prevents receipt `applied|reverted` from aliasing operation status `pending` and prevents OCR reasons from replacing refresh reason `delta_not_applied`. Keep shared identical enums and referenced component names compatible; preserve canonical OpenAPI and wire values. This is a generator-source repair, not a checked-in output patch. `tests/operation_enum_collisions.rs` roundtrips all operation/receipt states and refresh/OCR failure reasons. Run `cargo test --manifest-path hindsight-clients/rust/Cargo.toml` from the repository root with `HINDSIGHT_API_URL` pointing at a disposable API: the lifecycle test creates, retains and recalls a real bank and is not an offline unit test. Use the existing system-test API/provider-stub harness and a separately named pg0 test instance; never a live service. The full suite includes existing nullable curation and readable-409 regressions, plus the corrected compile-only `list_banks` documentation example. Upstream tracker searches after the independent proposal found no matching enum-collision issue; retain as a fork client integration repair with no new publication.
- **Migration lineage:** `4e006937d7e8` joins the released consolidation outage revision and the fork skipped-status revision without replaying either. `a3c5e7f9b1d4` joins that revision with the released sessions lineage (`987888d4c7fa`, which also descends from the outage revision), again without replaying either. The separately installed curation-capsule lineage remains a distinct head. Keep the skipped-status revision ID unchanged for existing installations.
- **Rust qualification evidence:** Both enum regressions fail against the `aa7d9724f` generator (`pending` is mistaken for receipt status; refresh reasons are mistaken for OCR reasons). The full baseline suite also fails its lifecycle test without an API. On the repaired source, all eight Rust tests pass, including that lifecycle against the existing real disposable system-test API and named pg0 on port 5599, with provider stubs only. No test is filtered or ignored. No canonical OpenAPI, generated checked-in artifact, dependency or wire contract changed.
- **Empty-detail wire contract:** `engine/memory_engine.py::_operation_details`
  returns a validated, discriminated model dump or `None`, never `{}` or `""`;
  both list/get operation readers use that projection. `api/http.py` response
  models and checked-in OpenAPI permit only the typed union or null. Malformed,
  missing, legacy, or unreported metadata resolves to null. Preserve strict
  Go/Python rejection of empty non-null details rather than accepting a wire
  shape the server cannot emit. `tests/test_operation_status.py` guards the
  projection and server-model boundary; client null/discriminator and generator
  idempotence tests remain required.
- **Qualification preflight:** Read upstream `AGENTS.md`, `CONTRIBUTING.md`,
  `CLAUDE.md` and code-review guidance at pinned
  `d863f78aa24408583d69bbc32203649fc6fc230a`. Independent proposal: retain
  non-terminal parser failures separately and decode nullable unions once by
  `operation_type` through the existing generation patch. Related upstream
  [#4047](https://github.com/vectorize-io/hindsight/pull/4047) remains closed
  unmerged (explicit MarkItDown flags preferred); merged
  [#3609](https://github.com/vectorize-io/hindsight/pull/3609) establishes null
  details for older/in-flight/unreporting operations, but not the fork's OCR
  union. Neither replaces these corrections. Both findings are fixed as retained
  fork divergences; no upstream write or new contribution is part of this work.
- **Generation proof:** OpenAPI Generator 7.10.0 was run for Python and Go against
  the checked-in spec/config in isolated scratch using Java, then the maintained
  patch and Go value-receiver/formatting postprocessing were applied. Both
  operation-detail wrappers matched the checked-in candidate byte-for-byte;
  two subsequent patch/format passes were unchanged. The full multi-language
  Docker/Rust/TypeScript generation script is not needed for these two wrappers.
  `hindsight-clients/python/tests/test_operation_details.py` also verifies patch
  idempotency and fail-closed behavior for both languages.
- **Oracle adaptation:** Brian Le's retry-clear change
  `c343c30c202466a636f4d4560d09954e3c618362` introduced CASE/chained JSONB merges
  the Oracle adapter cannot translate. Keep native CLOB `JSON_MERGEPATCH` in the
  existing failure/retry methods without changing PostgreSQL merges or atomic status
  guards. Oracle removes null-valued failure keys; PostgreSQL keeps nulls. Both
  suppress stale details without clearing unrelated metadata.
- **Upstream disposition:** Fork-only correction; no contribution opened. Guidance
  checked at `752fcf512d44a47bd0f2876e8c308074da5abb4e` (`AGENTS.md` → `CLAUDE.md`).
  Related [#4628](https://github.com/vectorize-io/hindsight/pull/4628) requires CLOB
  merge results; [#5040](https://github.com/vectorize-io/hindsight/pull/5040) fixes a
  different operation checkpoint. Neither replaces the typed-failure contract.
- **Upstream issue:** None after checked 2026-09-11
- **Upstream PR:** None after checked 2026-09-11
- **Regression:** `uv run --frozen pytest tests/test_operation_status.py tests/test_operation_metadata_sql.py`;
  the latter captures actual engine statements through Oracle rewriting and checks
  PostgreSQL merge/status/rollback behavior. Oracle coverage is translator-only,
  not live-database execution. Generated
  client discriminator tests in `hindsight-clients/{python,go}`; and a successful
  `./scripts/generate-openapi.sh && ./scripts/generate-clients.sh` run.
- **Rollback:** Revert the HINDSIGHT-004 commits and restore callers to treating
  all file-conversion failures as non-terminal.
- **Retire when:** A released upstream build exposes an equivalent stable typed
  terminal failure contract for low-quality OCR.

## HINDSIGHT-006: Typed no-extractable-text failures

- **Status:** Active
- **Commits:** `27fcb7b`, `3068ac09`
- **Surfaces:** `engine/parsers/{__init__,base,markitdown,iris,llama_parse,ocr_quality}.py`, `engine/memory_engine.py`,
  `engine/operation_details.py`, checked-in OpenAPI contracts, generated
  Python/TypeScript/Go clients, `tests/{test_no_extractable_text,test_ocr_quality,test_operation_status}.py`,
  and `maintenance/ocr.md`
- **Behavior:** When every parser in the chain returns empty content, or a raster-image OCR parser explicitly confirms that the image contains no text, the failed
  `file_convert_retain` operation exposes `failure_class=no_extractable_text`,
  `failure_reason=empty_content`, and the ordered `parsers` chain it tried. Provider
  refusals and other low-quality OCR remain failures. Mixed chains and transient errors
  stay unclassified. Callers can settle image-only PDFs without resubmitting them, and
  re-probe when the parser chain changes.
- **Adapter integration:** Empty-success `RuntimeError` paths originated upstream
  in Iris `7eafba661e15fa1f6c35f827099b215dc10fbfbe` and LlamaParse
  `91106f30ef8eb2e192664acf33dad986569bd731`, before the released base
  `5fc4ce20917b916240cef27c212c387a177f115b`. The fork typed-chain contract
  introduced by `27fcb7b95013afaf4fb4253927b4dcca390921ba` requires adapting
  successful null/empty/whitespace results to `NoExtractableContentError`.
  Keep provider, transport, and job failures unclassified; do not infer no-text
  from arbitrary exception messages. Preserve unclassified failures separately
  from OCR rejection so either ordering of a mixed chain remains unclassified.
- **v1.1.0 parser-chain fixture (2026-10-30):** Released `e92bf3543`
  adopts LlamaParse v2: poll nested `job.status=COMPLETED`, then request
  `?expand=markdown_full` and read `markdown_full`. Use those shapes in the
  null/empty/whitespace chain matrix and assert both exact GET paths and the
  original 2-request count. Bound the local parser timeout at 2 seconds so a
  stale status cannot spin for the production 300-second deadline. Preserve
  typed all-empty results and unclassified mixed transient failures in either
  order. Continued polling with a v2-shaped stub would falsify fixture drift
  as the cause. No live provider calls or parser implementation changes.
- **Upstream issue:** https://github.com/vectorize-io/hindsight/issues/3255 (scanned
  PDFs; the typed failure is fork-only)
- **Upstream PR:** None. Upstream closed PDF OCR in #3442 pending a better parser.
- **Regression:** `uv run --frozen pytest tests/test_no_extractable_text.py tests/test_ocr_quality.py tests/test_operation_status.py`
  `tests/test_iris_parser_stub.py tests/test_llama_parse_parser.py tests/test_parser_empty_output.py`
  and the generated client discriminator tests in `hindsight-clients/{python,go}`.
- **Rollback:** Revert the listed commit; callers fall back to treating the failure
  as transient.
- **Retire when:** A released upstream build extracts image-only PDFs or exposes an
  equivalent typed empty-content failure.

The terminal `failure_reason` remains a scalar string on the wire. Its OpenAPI
schema flattens OCR reasons and `empty_content` into one string enum while the
API retains the typed union and failure-class validation. An `anyOf(enum,
const)` emitted a generated Python wrapper that rejected raw nested reason
strings. The generated operation-detail regression checks raw dictionary/JSON
validation and preserves the reason value through serialization.


## HINDSIGHT-009: Bounded Scanned PDF OCR

- **Status:** Maintained fork divergence, 2026-10-01.
- **Surfaces:** `engine/parsers/{markitdown,pdf_ocr}.py`,
  `tests/{test_pdf_ocr,pdf_ocr_fixtures}.py`,
  `hindsight-system-tests/tests/test_91_pdf_ocr.py`, and explicit package pins for
  the existing `pypdfium2==5.4.0` and added `psutil==7.2.2`.
- **Behavior:** With existing MarkItDown OCR enabled, PDF pages lacking extracted
  text render sequentially and use the same configured image OCR endpoint,
  model, headers and prompt. Text-only conversion preserves the existing
  whole-document converter. Mixed documents preserve text and scanned-page order.
  Every OCR page passes existing evidence admission before any result returns.
  Only the provider description is admitted and retained, not ImageConverter
  metadata or its Markdown wrapper. Internally rendered PNGs explicitly disable
  ExifTool, independent of installation or `EXIFTOOL_PATH`. A failed, refused or
  unusable page rejects the whole conversion. Invalid or
  encrypted PDFs do not become scans. Disabled OCR invokes no provider.
- **Bounds:** Scanned and mixed PDFs have a 32 MiB input, 20-page, 10-million-pixel page,
  50-million-pixel rendered total, 16 MiB rendered page, 64 MiB rendered total,
  and 1 MiB extracted-output ceiling, applied after native text-layer
  classification and before OCR. Text-only PDFs use the original whole-document
  converter without these input, page or output caps. Rendering uses scale 2. All
  OCR-enabled PDF conversions, including text-only classification/extraction,
  remain process-isolated with CPU, scratch-write and sampled RSS protection. The document
  deadline is 120 seconds. Individual requests have a 30-second elapsed-time
  deadline around an async SDK call; configured SDK retries run inside that
  per-request elapsed deadline. The request
  deadline starts after client construction and after the SDK's lazy
  `client.chat` resource import, which takes hundreds of milliseconds in a cold
  worker and much longer on a loaded host; that local setup stays under the
  document deadline only. Deadline expiry
  cancels the HTTP read and closes its connection, including slow-trickle
  responses that do not trigger an inactivity timeout. The independent document
  watchdog still covers native work and process startup. Parent polling every
  50 ms samples a 1 GiB RSS ceiling. This is sampled
  protection, with possible between-sample overshoot, not an OS hard memory cap.
  Unavailable RSS measurement fails closed. Both Linux and Darwin use the sampled
  RSS watchdog, with no virtual-address-space limit. POSIX CPU (60 seconds) and
  scratch-write (64 MiB per file, including the result transport) limits apply
  where available. Darwin is the exercised platform, Linux is not validated here.
- **Isolation:** A disposable spawned process owns PDFium, whose documented
  thread-safety contract forbids concurrent PDFium calls across threads. Parent
  termination, kill and join on timeout, cancellation or RSS rejection precede
  cleanup of protected scratch. No live client object is pickled. Already
  configured OCR settings travel only through multiprocessing's in-memory
  bootstrap pipe, never argv or scratch files. Child error transport includes
  type names or non-content admission measurements, not provider error text.
- **Preservation:** No upload, task payload, storage key or original bytes are
  replaced. Existing file-conversion handling forwards source metadata and date
  to a separate retain operation. The system story explicitly uses
  `HINDSIGHT_API_FILE_DELETE_AFTER_RETAIN=false`. The shipped default remains true
  and still deletes storage after queuing downstream retain, before its success
  is proven. Source preservation is a separate runtime-owner prerequisite before
  any recovery retry. Protected backup copies alone do not prove the original
  database file association survives. This patch adds no per-file preservation
  override and changes no live profile, worker, provider, model or routing.
- **Upstream:** Preflight pinned `ec39e10900c6a971f1a73cd37402228d5cccaa25`.
  [Issue #3255](https://github.com/vectorize-io/hindsight/issues/3255) is open.
  [PR #3442](https://github.com/vectorize-io/hindsight/pull/3442) is closed,
  unmerged, with dissent preferring a more complete separate provider. This fork
  intentionally keeps the existing provider route and rejects partial-page
  success. It does not claim upstream acceptance. MarkItDown OCR plugin changes
  are not part of this patch.
- **Regression:** `uv run --frozen pytest -n 0 tests/test_pdf_ocr.py
  tests/test_markitdown_parser.py tests/test_ocr_quality.py
  tests/test_no_extractable_text.py`. Run the blackbox story from
  `hindsight-system-tests` with its isolated pg0 database. Tests use real PDF,
  HTTP and process mechanics with synthetic provider output. They do not prove
  real-model OCR fidelity. Both scan and valid encrypted fixtures are generated
  transparently at runtime, with no added binary files or generator dependency.
  Text compatibility regressions use actual 21-page and greater-than-32-MiB PDFs,
  and a transparent Unicode font mapping producing greater-than-1-MiB extracted
  text. Their full outputs must match the OCR-disabled original converter with
  zero provider calls. Mixed-PDF input/page/output rejection remains covered.
  The successful public-API story lets ordinary background consolidation run,
  verifies its completed operation and observation evidence link, and preserves
  the original uploaded bytes. No observation/consolidation enablement is disabled
  to make the story deterministic. Metadata-prefix regressions exercise the
  real ImageConverter with synthetic ExifTool metadata and refused, empty and
  usable descriptions. OCR constructor/header tests in `test_file_retain.py`
  verify the native MarkItDown converter registration contract with recording
  doubles. Preserve their lazy initialization, model, prompt, client and header
  assertions. The exact-head gate includes that complete file-retain suite so
  converter-registration changes cannot first fail in nightly qualification.
  Local HTTP slow-trickle tests require elapsed expiry,
  socket closure, no further provider call after the request elapsed deadline,
  whole-document rejection and worker/scratch cleanup. SDK connection retries
  before that deadline remain bounded by the configured budget.
- **Review-fix preflight:** Governing upstream guidance checked at
  `0be6c02b2aafc2b6bdb188ef1842ac507e0cfa2b`. Independent proposal: admit the
  raw provider description and adapt the existing image hook to a cancellable
  async SDK request. Issue #3255 and closed-unmerged PR #3442 still describe
  the scanned-PDF gap and preference for a separate provider; neither replaces
  this fork-owned metadata/deadline correction. No upstream write is included.
- **Rollback:** Revert this extension and its dependency pins. Existing raster
  OCR, parser fallback and no-extractable-text behavior remain available.
- **Retire when:** A released upstream parser provides equivalent bounded,
  cancellation-safe scanned-page extraction, per-page admission, atomic failure
  and original-file provenance through the same configured route.

Run API-local pytest commands from `hindsight-api-slim`; run generation from
the repository root.
## Linux Worker Import Boundary

The PDF fallback's first hosted qualification failed before provider readiness in
two timing cases and at its sampled RSS limit in a conversion story. A spawned
parser import eagerly loaded engine exports, default configuration and the local
machine-learning stack. Engine exports now resolve on access with their original
identities, keeping a parser-only subprocess independent of application startup.
The document deadline, RSS, CPU, cancellation and scratch limits are unchanged.

Fresh-process import measurements on Linux ARM64 fell from 14.6 seconds and
555 MiB to 0.295 seconds and 57.1 MiB. An emulated AMD64 baseline reproduced
four provider-readiness/deadline failures and imported in 64.7 seconds with
745 MiB, while the repaired import took 2.70 seconds and 98 MiB. These are
isolated measurements, not native hosted or private-original fidelity proof.

Regressions verify parser-only subprocess imports and all 24 public engine
exports, their identity, cache, directory listing and missing-attribute behavior.
The original OCR implementation rebased cleanly onto the qualified upstream sync.
Keep prior compatibility review separate from the targeted import/base-interaction
review and require a new exact gate before publication of the repaired head.
