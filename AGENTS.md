# AGENTS.md

See [CLAUDE.md](./CLAUDE.md) for project documentation and coding conventions.

## Code Review Rules

This section is the only place review rules live in this repository. Do not copy
them into another guidance file, a skill, or a workflow. A nested `AGENTS.md`
may add rules for the area it sits in; it may not restate or relax these.

- Review the exact pull request head. A review of an older head does not carry
  over to a newer one.
- The reviewer is chosen per pull request. Prefer a model from a different
  provider than the writer when one has usage left; when the writer's own model
  reviews, the review must be labeled `same_model`.
- An approval and the required review status come only from the `brianle-review`
  GitHub App. A status posted by any other token does not admit a pull request.
- A review must state a verdict. Approve only when the change is correct,
  tested, and leaves every gate it touches as strong as it found it.
- Reviewers do not weaken a test, a check, or an acceptance criterion to make a
  pull request pass. Report the gap instead.
- Merge goes through the queue on its own conditions. Never hand-post a status,
  merge directly, or bypass a required check.
- Change these rules in their own pull request, so a change is never reviewed
  under the rules it rewrites.
