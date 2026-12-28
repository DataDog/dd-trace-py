---
name: pull-request
description: >
  Prepare a change for review and open or update its pull request: the
  pre-push checks and reviews, the Conventional Commits title, the
  release-note decision, the PR template, the rules for public text, and
  mirroring fork PRs into CI. Use before committing for a PR, pushing,
  opening a PR, or editing a PR description.
---

# Pull requests

The requirements reviewers check are in "Pull Request Requirements" in
`docs/contributing.rst`. This skill adds what an assistant must do on top of
them.

## Before pushing

1. Format edited code and run `scripts/lint checks` (`lint` skill).
2. Run the tests relevant to the change (`run-tests` skill). Record the commands
   and their results for the PR description.
3. If the change touches threads, locks, fork hooks, services, writers, remote
   config callbacks, module layout or cross-package imports, run
   `architecture-review` on the diff and fix what it reports.
4. Run the `sdk-review` skill on the committed changes unless the user says not
   to or the change carries no new code (see below). Also do a standard self-review, with the `/review` or `/code-review`
   skill if your tool has one.
5. Benchmark performance-sensitive changes (`run-benchmarks`), or state in the
   PR that benchmark coverage is missing.

Fix what the reviews find before pushing. Findings that are out of scope go
in the PR description or the reply to the user as follow-ups; do not drop
them.

### Scale the checks to the change

The reviews in steps 3 to 5 look for problems in new code. When a change brings
no new code, check what it does bring instead:

- **Backport or cherry-pick of a reviewed commit.** Compare the result with the
  original (`git range-diff`, or the diff of the original commit against the
  backport). If it applies cleanly, run the tests for the affected area and
  stop. If adapting it to the older branch needed edits, review those edits,
  not the whole change again.
- **Merge-conflict resolution.** Check that each conflicted hunk keeps the
  intent of both sides and that nothing outside the conflicts changed, then
  run lint and the tests for the touched files. Review only code you wrote
  while resolving.
- **Documentation, comments or test-only edits.** No benchmarks or
  architecture review; build or spell-check the docs you touched.

If any of these turns into new code (a backport that needs a redesign on the
old branch, a resolution that rewrites logic), the full checks apply to that
code. When unsure whether a lighter check is enough, say which checks you ran
and which you skipped, and why.

## Title and commit type

Titles follow Conventional Commits, `type(scope): description`
(`commitlint.config.js`). The scopes are listed in `docs/releasenotes.rst`.

Whether a change is customer-facing is the user's decision. Before choosing the
commit type or deciding on a release note, invoke `releasenote` and follow its
decision workflow, then propose a decision with the evidence (files changed,
visible effect) and ask the user. Never pick a commit type, or apply the
`changelog/no-changelog` label, just to make CI pass. `ci`, `test` and `docs`
PRs need neither a note nor the label.

## Description

Fill in `.github/PULL_REQUEST_TEMPLATE.md`: an overview and the motivation,
the customer impact, the validation you ran and its results, the risks, and
the relevant issues. Linking the PR's own Jira ticket is fine.

This repository is public: follow the rule for PR text, commit messages and
release notes in "Pull Request Requirements" in `docs/contributing.rst`. Check
every public text you write against it before posting.

## Pull requests from forks

Before mirroring a fork PR into credentialed CI, review its exact head SHA and
be willing to merge it pending the final checks. Follow "Merging Pull Requests
from Forks" in `docs/contributing.rst` and use `scripts/mirror-fork-pr` to verify
the SHA and open the replacement PR. Never mirror partially reviewed code just to
run CI.
