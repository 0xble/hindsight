# Fork CI governance

Part of the root [maintenance contract](../MAINTENANCE.md).

Keep the fork-owned CI boundary across upstream synchronization. This is
intentional fork infrastructure policy, not upstream deployment ownership.

## HINDSIGHT-003: Fork-owned CI governance

- **Status:** Active
- **Stable provenance:** `0ac5ba463940618d25781a7ac765bdeec64a9f33`
  (`ci: replace inherited workflows with fork checks (#1)`),
  `d5dafa7e938793bd4474e947cde4f59e2ad4eb68`
  (`ci: preserve fork workflow boundary after upstream sync`),
  `b2e1776828c13cbaf0a58513299de73b1d8e557e`
  (`ci: run language integrity regressions`), and
  `d4060b4a6f4f3faa0b043adf9157af332b0b94a1`
  (`Guard upstream recovery paths in fork CI (#9)`).
- **Surfaces:** `.github/workflows/`, `scripts/ci/validate_fork_workflows.py`,
  `bin/ci`, `.githooks/pre-push`
- **Behavior:** The exact six-workflow inventory uses standard runners and a
  fail-closed capability boundary as the authoritative publish ban. Every
  workflow requires an explicit top-level `permissions` mapping containing only
  `read` or `none`; every authored job-level block has the same rule. Jobs without
  a block inherit the workflow permissions. Missing workflow blocks, nulls,
  non-mappings, `read-all`, `write-all`, and every scope with `write` are rejected,
  including `packages` and `id-token`. There are no write exceptions.
  The only permitted secret reference is literal `secrets.GITHUB_TOKEN`, whose
  authority is read-only under this rule. Every other secret, dynamic
  `secrets[...]`, whole-context access such as `toJSON(secrets)`, and authored
  `secrets` blocks (including `inherit`) are rejected. Deployment environments
  remain forbidden. The positive step-action allowlist rejects known publishing
  actions and every unreviewed/local action, regardless of version or inputs;
  all reusable workflow calls are forbidden, even to a governed workflow. There
  are no credential or reusable-workflow exceptions. All six workflows use
  read-only permissions. The gate also reads actions and pull requests for
  qualification and nightly health, without write scope or reusable-workflow calls.
  With no write permission, no publishing credentials beyond a read-only
  GITHUB_TOKEN, no OIDC token, and no publishing actions, publication using the
  governed workflow's credentials cannot succeed however command text is written.
  Command-text checks are best-effort defense in depth, not the authoritative
  guarantee or a complete shell parser. Bypasses of that layer alone are not
  policy failures. They cover step `run`, step `shell`, and workflow/job
  `defaults.run.shell`, including authored defaults overridden by a safer shell.
  Automatic CI covers active patch regressions, lint, types, and package/import
  smoke tests; Windows and performance checks are manual-only.
  The repository CI contract lives in `bin/ci`: `gate.yml` runs `./bin/ci gate`
  on the exact PR head and its `qualification` job is the only required status
  check on `main`; `nightly.yml` runs `./bin/ci nightly` (the full offline suite)
  on a fixed daily schedule; `.githooks/pre-push` runs the bypassable
  `./bin/ci preflight`. The validator pins both trigger sets exactly, permitting
  only the legacy PR trigger or the explicit opened/synchronize/reopened/
  ready-for-review PR event set for a subsequent draft-until-ready queue rollout.
  The compatibility policy must land before that workflow change so the trusted
  default-branch validator can approve it; no push trigger or path filter is added.
  Mergify's `.mergify.yml` queue is source-controlled merge policy for this
  public fork. Its admission, merge, and auto-merge condition sets all require
  `base = main`, `-draft`, no `hold` or `do-not-merge` label (including
  slash-prefixed sublabels), both `qualification` and trusted `policy`,
  `author = 0xble`, and `head-repo-full-name = 0xble/hindsight`. Automatic
  admission applies only to PRs numbered above 177. Earlier PRs require an
  explicit queue request. The author and source repository
  conditions restrict automatic queueing and fast-forwarding to the owner's
  branches; outside contributors still need explicit human review and a
  separately authorized merge path. `check-success = policy` is a bare
  check-name match, so this owner/head-repository restriction removes the
  outside-PR path rather than pretending the check name identifies its publisher.
  A candidate may instead delegate that policy with one-level
  `extends: mergify-config`, which resolves to the owner's shared config
  repository in the same organization. A delegating file may carry only
  `defaults.queue_rule` batching and retry keys and the `merge_queue` keys that
  set parallelism, labels, and comments. Both merge methods, every condition,
  every queue rule, and the merge protections stay in the shared config, which
  keeps its conditions in `queue_rules` because Mergify replaces a repeated
  condition list rather than appending to it.
  The queue folds up to five eligible PRs into a draft batch and fast-forwards
  `main` only after that exact batch head passes both `qualification` and the
  trusted `policy` check. Ordinary drafts skip the full gate and fail
  qualification; only draft PRs authored by `mergify[bot]` with a
  `mergify/merge-queue/` head branch run it. Preserve that conjunction, exact-head
  checkout, six-workflow inventory, and the capability boundary below.
  The patch-regression gate includes refresh-outcome and bank-template
  roundtrip tests alongside the other active service-hardening suites. The lane
  benchmark's deterministic bounded-concurrency cases are non-slow, so the gate's
  offline marker filter executes them; do not register only deselected tests.
  Qualification repair removes the repeated `test_hierarchical_config.py` entry
  from `PATCH_REGRESSIONS` and registers `test_graph_maintenance_dialect.py` and
  `test_curation_batch_authorization.py`. The shared consolidation deadlock suite
  also covers Oracle/native-store source fences and strict scope counts.
  Each patch-list entry is unique. The v1.1.0 integration keeps the released
  trace regressions registered once alongside the retained private-read sink cases.
  The v1.2.0 gate also retains the OpenAI total-deadline, timeout-propagation and
  transport-diagnostic regressions. Released fact-format, delete-schema,
  observation-search-vector, operation-run and model-call-extension suites run
  once beside the fact-verdict contract and shared answer-fixture checks.
  Real-server stories include PDF OCR and guarded-update provenance alongside
  original-file, curation, bank-config and private-read coverage. These remain
  native qualification stages, not substitutes for live-provider efficacy proof.
  The released template extraction moved `BankTemplateConfig` from HTTP into
  `engine/bank_templates.py`; preserve the six retained optional configuration
  fields at that source owner, then regenerate OpenAPI, bank schema and clients.
  Missing fields in generated output indicate source drift, not a reason to edit
  SDK artifacts by hand. OpenAI deadline tool-turn cases follow the released
  `tools_via_schema` transport while retaining real SDK/local-HTTP deadline,
  request-count and retry assertions. Coding-agent startup coverage retains
  immediate retrieval for an empty roster and once-per-session injection: a
  second prompt must not replay the first answer or make another synthesis call.
  Rust client coverage also runs
  `operation_enum_collisions` beside `curation_fields`, then compiles the CLI
  against the same generated client. Inline enum collision scoping renames
  ambiguous `Status`/`Kind` types to `OperationStatusResponseStatus` and
  `KnowledgeNodeKind`; preserve these typed CLI consumers rather than undoing
  generator disambiguation or hand-editing generated artifacts. No workflow/action
  versions, permissions, protections or deployment capabilities change. Mutable
  action major tags remain inherited generic hardening, not a new policy
  requirement for this run.
  The Go client selector includes all `TestOperationResponseDetails` cases,
  including direct-null and invalid-discriminator coverage.
  Released store fixtures construct `PostgresMemories` with its configuration and
  use the backend connection adapter for store scans requiring `parse_json`.
  Coding-agent Git-log fixtures disable inherited hooks only in their disposable
  repositories, preserving production hooks and bounded-log assertions.
  Test sessions and every `bin/ci` profile refuse production port 5436 and
  protected test port 5556 before native migrations or connections, including
  Unix-domain PostgreSQL socket paths. Preserve `scripts/ci/test_db_guard.py`,
  the root/API pytest boundaries, and both database-safety regression suites.
  Serial tests default to disposable pg0 port 5557 (`HINDSIGHT_TEST_PG_PORT`
  can select another safe port); xdist workers explicitly select ephemeral
  ports under the startup lock rather than pg0's 5432-based allocator.
  Runtime refusals must report ordinary pytest errors, never exit workers.
  Validate inherited `PGPORT`/`PGHOST` fallback settings before engine startup
  and migration-child dispatch, even without a `db_url` or API URL override.
  Refuse libpq service settings/files rather than trusting hidden endpoints.
  The root and direct-API pytest scopes share driver guards: validate native
  psycopg2 DSNs/kwargs and asyncpg DSNs/kwargs before libpq/resolver work. Socket
  audit hooks inspect only the actual endpoint; never monkeypatch sockets or
  apply database-environment policy to unrelated xdist IPC.
  `fork-policy.yml` uses `pull_request_target` only to run default-branch policy
  code against an immutable candidate checkout, without persisted credentials or
  candidate actions, scripts, manifests, or hooks. `qualification` is the sole
  branch-protection required check. The gate's qualification also queries the
  latest completed `Repository nightly` run on `main` with the read-only Actions
  token and fails closed when that run is red or either API query cannot be
  verified. A PR carrying the `nightly-repair` label is the deliberate escape
  hatch so a nightly repair can merge; only users with write access can apply
  that label. This is an accepted residual of the qualification-only protection
  boundary. Labels are read live from the API, so after labelling, rerun the
  `qualification` job (labelling alone does not start a run: the trusted policy
  validator pins the gate trigger exactly). The guard depends on at least one
  completed nightly run; between nightly runs, merges rely on the exact-SHA gate.
  After a repair merges, dispatch `gh workflow run nightly.yml --ref main` so the
  guard sees a fresh result instead of waiting for the next scheduled run.
  The trusted `Fork Workflow Policy` `policy` check must still succeed for the
  exact PR head SHA before every merge. A manual merge could omit that check: this
  is an accepted residual risk of the qualification-only protection boundary, not
  a claim that branch protection independently enforces the trusted policy.
- **Upstream issue:** None for the fork publisher-policy bypasses after checked 2026-10-01.
- **Upstream PR:** None for the fork publisher-policy bypasses after checked 2026-10-01.
- **Regression:** `uv run --directory hindsight-api-slim --frozen python ../tests/ci/test_validate_fork_workflows.py && uv run --directory hindsight-api-slim --frozen python ../scripts/ci/validate_fork_workflows.py`
- **Rollback:** Restore only the HINDSIGHT-003 surfaces to the vetted fork-only
  workflow set established by `0ac5ba463940618d25781a7ac765bdeec64a9f33`, then
  preserve or reapply the later listed fork-boundary, language-regression, and
  upstream-recovery guards required for the validator to pass. Do not revert to
  inherited upstream workflow files or enable deployment, signing, release, or
  publishing. Run the HINDSIGHT-003 regression after the source-only rollback.
- **Retire when:** This repository is no longer a maintained fork or assumes
  explicit ownership of deployment and publication infrastructure.

### Publisher-policy hardening: M4 and M5

- **Origin:** Both defects are fork-owned, not regressions in unmodified upstream
  `v0.10.2` (`5fc4ce20917b916240cef27c212c387a177f115b`). The validator and its
  tests are absent there and at pinned upstream `main`
  `d863f78aa24408583d69bbc32203649fc6fc230a`. The affected literal publisher
  matching and buildx `--push` check came from fork commit
  `7e49366f2fc5123de01392a0c59738300bce6321`; both bypasses reproduce at
  `d7554cfd1f79cd000b64ea2e1565fae629f73779`.
- **Guidance and independent proposal:** Read upstream `AGENTS.md`, `CLAUDE.md`,
  `CONTRIBUTING.md`, and the referenced code-review standards at the pinned main
  revision. Before searching related work, propose extending the existing static
  validator: reject unresolved publisher subcommands and parse buildx exporters,
  while retaining build/test data arguments. Do not execute candidate commands
  or add a second workflow-policy owner.
- **Related upstream work:** Searches across open/closed issues and PRs for
  `validate_fork_workflows`, workflow policy, buildx, and CI publishing found no
  equivalent fork restriction. Merged [#1495](https://github.com/vectorize-io/hindsight/pull/1495)
  owns upstream image signing, and merged [#1491](https://github.com/vectorize-io/hindsight/pull/1491)
  adds npm publication provenance. Their discussions and diffs concern authorized
  upstream publication, not forbidding it in this fork; neither supersedes this
  patch. Keep the independent proposal as intentional fork infrastructure and do
  not submit an upstream bug fix for code upstream does not have.
- **M4 disposition:** Reject parameter, positional, array, Actions-expression,
  concatenated, and glob expansions in known publisher command paths. Recognize
  reviewed option operands before selecting a subcommand; ambiguous option arity
  with remaining expansions fails closed. Resolve wrapper executable positions
  rather than rejecting every variable argument. Literal test verbs and data
  such as `env pytest "$TESTS"` remain allowed. Extend the reviewed option sets
  alongside regression evidence when adopting new CLI syntax.
- **M5 disposition:** Inspect long and short buildx output options, including
  attached values, repeated exporters, CSV-quoted fields, and the `buildx b`
  alias. Registry outputs and enabled image push attributes are forbidden even
  with `--push=false`. Reject dynamic exporter values anywhere: a variable name
  or destination can inject CSV attributes. This conservative restriction does
  not ban variable tags, build arguments, or contexts with literal local outputs.
  [Docker's exporter contract](https://docs.docker.com/build/exporters/image-registry/)
  defines registry output as implicit `push=true` and image push-by-digest as
  publication; literal local/archive/image-without-push outputs remain available.
- **Follow-up M-a/M-b disposition:** Fail closed on the class of unquoted shell
  expansion or metacharacter syntax in every executable and known publisher
  subcommand position, not just variable wrapper commands: `$`, backticks,
  `*`, `?`, `[`, `{`, `}`, leading `~`, backslash escapes, and process
  substitutions. Preserve authored quote provenance through the existing shlex
  tokenizer rather than matching only its decoded words. The fail-closed
  backstop below supersedes the earlier exception for continuations between words.
  Parenthesized command groups and conditional/loop introducers cannot hide the
  executable position; fixed shell test syntax remains syntax, not expansion.
  Double-quoted parameter
  substitutions still expand and are forbidden; quoted literal command words
  remain subject to the publication denylist. Apply the same rule to every
  `--output`/`-o` exporter value, including attached and repeated options, Docker
  build/buildx/builder spellings and standalone buildx. Literal `type=docker`,
  `type=local,dest=out`, and `-o out` remain allowed, as do quoted literal local
  destinations containing metacharacters. Do not whitelist individual brace
  expansion forms: shell expansion in these authority-bearing positions is
  unprovable, even when an example happens to resolve to a safe verb. Ordinary
  data operands after a literal safe verb retain the existing exemptions.
  The expansion/provenance regressions exposed the class before repair. The
  owning workflow-boundary test covers all six reported brace bypasses plus
  escapes, tilde and backticks.
- **Best-effort text backstop (follow-up H):** Three reviews found shell-parser
  mismatches, most recently double-quoted split spellings of `uv`, `publish`,
  and `type=registry`. Stop relying on exact shell emulation: reject a backslash
  immediately followed by LF or CRLF in every `run`, step `shell`, and
  workflow/job `defaults.run.shell`, regardless of quoting, comments, or command.
  Use YAML multiline block scalars or shell arrays without continuations instead.
  In addition to all existing precise checks, remove quote characters,
  backslashes, dollar signs, braces, brackets, and glob characters, then collapse
  whitespace and scan the entire normalized text for registered publisher/deployer token
  sequences, `buildx ... --push`, `type=registry`, and enabled push attributes.
  A bare `publish`/`push` adjacent to a registered tool in either order also
  rejects. Comments and quoted data intentionally have no exemption from this
  coarse scan, even when they merely describe forbidden commands; rewrite that
  prose rather than weakening the rule. Ordinary build/test verbs, local
  exporters, and `--push=false` retain coverage. All six repository workflows
  pass unchanged; none uses continuations and no exemption was needed.
- **Mid-word hash and dollar quoting (follow-up H/M/L):** Mask `#` comments only
  at word boundaries before shlex tokenization; a mid-word `#` is literal as in
  Bash. Scan the whole raw word for expansion evidence, including text after
  `#`. The normalized backstop removes `$` so `$'...'` and `$"..."` cannot hide
  registered literal sequences. Preserve ordinary comments, quoted hashes, safe
  build/test verbs, and literal local exporters. These repairs improve the
  best-effort layer without making it a complete shell parser.
- **Proof and limits:** The 58-test suite at `cc2f069` preceded the capability
  amendment. Its six mid-word-hash/dollar-quote reviewer repros were accepted;
  all now reject. The expanded 70-test suite covers write at workflow/job levels
  for every permission scope (and a future-scope control), explicit mapping
  requirements, read/none and inherited-job controls, credential forms, publishing
  actions at version/branch/SHA refs, and local/remote reusable calls. Opaque
  script controls show capability rejection does not depend on shell matching.
  Normalization grids exercise `$'...'` and `$"..."` independently across
  registered tools/verbs, alongside quoted-continuation LF/CRLF and shell-scope
  coverage. All six repository workflows pass both the candidate validator and
  the trusted `origin/main` validator with zero false positives; workflow bytes,
  including trusted policy configuration and the perf fingerprint, are unchanged.
  The validator is not a sandbox for arbitrary candidate scripts or hard-coded,
  externally obtained credentials. Keep the qualification-only protection and
  exact-head trusted-policy pre-merge requirement above; the parent checks that
  policy result. Manual merges that skip it remain the explicitly accepted
  residual risk. This repair changes no workflows, protection settings, or
  runtime behavior.



The v1.1.0 repair also registers `test_mental_model_delta_gate.py` and
`test_reflect_decision_orchestrated.py` in the retained-patch gate. Keep the
config-reader and store-table architecture guards registered alongside private
reads. Their intended boundaries remain unchanged: dynamic extension namespace
reads belong to the loader, and built-in SQL retriever type checks belong to the
Postgres store. Do not exempt the generic callers to silence these guards.

### v1.2.0 Source Qualification

Keep the fork's six-workflow, read-only execution boundary; do not restore the
release's publisher workflows or scheduled upstream performance entrypoint.
The generated control-center bundle contains an intentional trailing space in
a Preact diagnostic string; its narrow generated-asset whitespace attribute
preserves the released string rather than hand-editing generated JavaScript.
OCR system stories use their own disposable PostgreSQL queue because the
ordinary server's OCR-disabled worker can otherwise claim their conversion
tasks. Keep both real workers enabled and preserve every public-client byte,
failure and operation assertion. The harness owns and drops only that uniquely
allocated instance, including startup failure cleanup.

### UI Time Presets

Keep `hindsight-control-plane/src/lib/date-range-preset.ts` presets as elapsed
intervals, including the named 24-hour preset, across daylight-saving changes.
The released local-calendar setters can shift a bound by 1 hour. Do not hide
that source defect by running the existing fixed-instant assertions only in UTC.
The native `tests/lib/date-range-preset.test.ts` covers UTC and
`America/Los_Angeles`, spring-forward and fall-back intervals, unchanged inputs,
unknown presets, and the separate local-time semantics of custom inputs.

Run `npm test --workspace @vectorize-io/hindsight-control-plane` when qualifying
this source. Retire the elapsed-interval adjustment only when a selected stable
upstream release passes these same regressions in both zones. The introducing
[upstream contribution](https://github.com/vectorize-io/hindsight/pull/4515) is
merged, closed, and owned by an upstream maintainer, so it is not an authorized
contributor head for this job to update.
