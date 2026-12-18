# AGENTS.md

See [CLAUDE.md](./CLAUDE.md) for project documentation and coding conventions.

## Code Review Rules

Inspect the final diff and run focused tests on the exact head before marking
a PR ready. Repeat the affected checks if the head changes. Never weaken a
test or bypass a required check to make a change pass.
Get a second opinion when the risk warrants it and resolve serious findings.
Share useful feedback without routine sign-off comments or labels.
Keep work in draft or on hold while it needs a decision or approval.
Respect separate production approvals. Change this policy in its own PR.

Only ready owner PRs from this repository can enter the queue. PRs up to
and including #177 need an explicit queue request. Keep both `qualification` and the trusted
fork `policy` on each head and batch. Never bypass the queue or post a check
by hand.
