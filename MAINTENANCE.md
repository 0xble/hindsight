# Maintenance

## Background

Maintained fork: `0xble/hindsight` of `vectorize-io/hindsight`, branch `main`.
Canonical checkout: `/Users/brianle/Repos/hindsight`. Accepted upstream baseline:
`acfd15776469c6e5586cc7384830729138bcb0a8`. Publish only to `origin`; never
push to `upstream`. Source synchronization, publication, installation, and
runtime activation are separate stages.

The 2026-09-30 baseline is a human-authorized, one-run checkpoint beyond
`v0.10.2`, before the subsequent memories-store refactor. Recurring maintenance
continues to use the stable-release rule below. Do not roll back this accepted
baseline merely because its code is newer than the latest release tag.

## Preserve

Keep evidence admission, generated-language policy, operation status, and retained
service hardening compatible across the API and clients. Fork CI must cover the
retained patches and upstream recovery without enabling upstream deployment,
signing, release, or publishing. Source inclusion never implies runtime adoption.

## Required maintenance support

Evaluate these support units every maintenance run, including no-change
runs; these extend this sole enrollment and scheduling unit:

- [OCR admission and typed failures](maintenance/ocr.md): HINDSIGHT-001, HINDSIGHT-004, HINDSIGHT-006 and HINDSIGHT-009.
- [Service hardening](maintenance/service-hardening.md): HINDSIGHT-002, HINDSIGHT-007, HINDSIGHT-010, HINDSIGHT-012 and HINDSIGHT-013.
- [Fork CI governance](maintenance/ci.md): HINDSIGHT-003.
- [Generated-language integrity](maintenance/language-integrity.md): HINDSIGHT-005 and HINDSIGHT-008.
- [Bounded consolidation schema correction](maintenance/schema-correction.md): consolidation-only divergence.
- [SQL-store routing on Oracle](maintenance/store-routing.md): HINDSIGHT-011.
- [Supported-detail preservation](maintenance/detail-loss.md): every run, together with bounded schema correction and generated-language integrity.
- [Codex injection budget](maintenance/codex-injection-budget.md): every run, preserve the complete-context cap and offline tokenizer recovery.
- [Original file preservation](maintenance/file-preservation.md): preserve bank-scoped policy, fail-closed worker reads and template roundtrips when adopting file/config changes.
- [Codex session attribution](maintenance/codex-session-attribution.md): when adopting Codex retain/config changes, preserve explicit strategy scope and source-status safeguards.
- [Coding Hook Prompts](maintenance/coding-hook-prompts.md): when adopting coding-agents prompt injection or transcript filtering, preserve synthetic-turn deferral and accurate fallback diagnostics.
- [Bounded raw curation](maintenance/raw-curation-v2.md): preserve durable capsules, indexed pins, conditional recovery and deferred maintenance.
- [Guarded raw curation](maintenance/raw-curation.md): optional atomic PATCH preconditions.
- [Private Reads](maintenance/private-reads.md): preserve request-scoped no-store reads and normal public diagnostics.

## Upstream-owned recovery

Codex quota deferral is provided by upstream [#4161](https://github.com/vectorize-io/hindsight/pull/4161)
(`31da16737d98e808e21c4708379eee8c52aff546`). Processing-operation cancellation
is provided by [#4177](https://github.com/vectorize-io/hindsight/pull/4177)
(`b1de1b941857c62eb4963185450e93dcee96be70`). Both are included in the accepted
baseline. Keep these paths upstream-owned rather than adding parallel fork fixes.

- A validated provider quota-reset time defers work. Previously failed facts are
  not automatically recovered by adopting this code. Diagnose and recover those
  separately through the supported operation or consolidation APIs.
- Cancel pending or processing operations through the normal cancellation API,
  not direct database status updates. Cancellation is cooperative. Read back the
  operation and affected batch parent before declaring recovery complete.
- Per-bank consolidation claim serialization is already upstream-owned and was
  omitted from the original HINDSIGHT-002 port. Do not restore that local layer.
- Source inclusion is not runtime activation. Verify installed source identity,
  migrations, health, and recovery behavior before claiming a service adopted it.

Fork CI runs the upstream Codex/provider quota-deferral, cancellation, worker,
and operation-status regressions alongside retained-patch regressions.

## Switch by hand

1. Why gated: promotion restarts the live memory service and can run schema migrations against the production database. Merge to `main` never deploys it. Source landing, release staging and runtime activation stay separate stages.
2. Staged deploy: build the exact published fork SHA into `~/.hindsight/releases/<full-sha>` with `UV_PROJECT_ENVIRONMENT=<release>/venv uv sync --frozen --package hindsight-api --no-editable --no-dev` run in a `git archive` extract of that SHA at `<release>/source`, and write `release-manifest.json` beside `source/` and `venv/`. Staging leaves the `~/.hindsight/current` symlink and the running service alone. After approval, back up the database, repoint `current` to `releases/<full-sha>/venv` atomically with a temporary symlink and `mv -fh`, then `launchctl kickstart -k gui/$(id -u)/com.brianle.hindsight-hermes`. The wrapper `~/.local/bin/hindsight-hermes-service` execs `~/.hindsight/current/bin/hindsight-api`. Verify as in the promotion job, including SHA, health and a recall canary.
3. Approver: Brian.
4. Revert: no single revert command exists. Nearest safe fallback is to repoint `current` to the prior release's `venv` the same way, kickstart the same launchd label, and re-verify. Never roll the database back blindly. Restore from a validated backup only when migration evidence shows it is needed and safe. Source rollback stays a reviewed revert PR.

## Update and verify

Every maintenance run fetches `origin` and `upstream` separately and reconciles
`main` with the latest stable upstream release (the GitHub latest release,
excluding drafts and prereleases) by merging its tag, preserving each
intentional registered patch. Unreleased `upstream/main` commits are never a
sync target. When `main` already contains that release tag, source sync is
current. Evaluate all support-file adoption and retirement
conditions; update the responsible record in the same delivery as any patch
addition, change, or retirement. Missing or stale patch coverage blocks publication.

Run all retained-patch and upstream-recovery regressions on the exact candidate.
From `hindsight-api-slim`, also run `uv run --frozen ruff check .`,
`uv run --frozen ruff format --check .`, and `uv run --frozen ty check hindsight_api`;
run the HINDSIGHT-003 regression from the repository root.

Resolve conflicts with a recorded patch in the fork PR, keeping upstream behavior plus the patch's intent and adding or keeping its regression test. Fix failing gates and retry under the normal reviewed path, never weakening a test or gate. Publish to owned
`origin` through the fork PR, land after exact-head review and required checks,
then deploy through the promotion path with its backups, canaries, and automatic
rollback. Escalate to Brian only when a patch's intent cannot be preserved, the same fix fails twice, rollback fires twice, or the change crosses money, credentials, production-customer systems, or routing outside this contract, and report `Blocked` with the exact failed stage, refs, and evidence. Before `Updated` or `Already current`, fetch
upstream tags again and require zero release-only commits with
`git rev-list --left-right --count <latest-release-tag>...main`, then read back
local/`origin/main` SHA parity. After deployment, require exact installed/runtime
SHA proof.
