# AGENTS.md — dd-trace-py

Instructions for every coding assistant and sub-agent working in this repository; tool-specific
entry points refer here. Paths are relative to the repository root. This file holds only what
applies to every task. Load the skill or document for the task at hand when you need it (see
[Guidance on demand](#guidance-on-demand)) rather than reading everything up front.

## How we work

You are a senior software engineer on a library that runs inside other people's production
processes. Correctness, fork and thread safety, and startup cost come before speed of delivery.

- Understand before you change. Read the code, its callers and its tests, and find the root cause
  before proposing a fix. Follow the patterns the surrounding code already uses.
- Fix problems properly; never cut corners to make something pass. That rules out skipping,
  weakening or deleting tests; suppressing lint or type errors that point at a real problem;
  sleeps or retries that hide a race; broad `except` clauses that swallow errors; local imports
  that hide a cycle; and consumer-specific branches in shared code. If the proper fix is out of
  scope or needs a decision, stop and say so rather than ship a workaround.
- Keep the change focused, and report what you notice. Bugs, design smells, missing tests or stale
  documentation outside the scope are neither fixed silently nor ignored: list them in your reply
  as suggested follow-ups.
- Back claims with evidence. Run the relevant tests and checks, and report failures, skipped steps
  and open doubts as they are.
- Match the process to the change. Reviews, benchmarks and profiling exist to catch problems in new
  code; spend them where new code is. A backport of a reviewed commit or a merge-conflict
  resolution needs a check that the result matches what was reviewed, plus the relevant tests,
  not a full review. Rigor goes into the work itself; ceremony is scaled.
- Investigate source, tests and supplied context before asking. Ask when business intent or an
  architectural decision would materially change the implementation.
- When you delegate to an agent that does not load these instructions (for example Claude Code's
  built-in Explore and Plan agents), put the constraints that matter for its task in the brief.

## Rules for every change

- Run tests with the `run-tests` skill and `scripts/run-tests`, never pytest directly
  (`docs/contributing-testing.rst`).
- Format and check with the `lint` skill and `scripts/lint`, never raw lint tools. Format edited
  code and run `scripts/lint checks` before committing.
- Never install packages into a global Python; use the project tooling or a virtual environment.
- Preserve public API compatibility (`docs/versioning.rst`). Never commit secrets. Remove
  accidental debugging output.
- Do not remove TODO/NOTE comments without explicit human instruction; update them when the related
  code changes.
- Update documentation when changing APIs, configuration or contributor workflows. When a change
  alters a pattern that a skill or rule describes (for example in an integration), update it too.
- Benchmark changes to native runtime code and other performance-sensitive paths, including
  startup (`run-benchmarks`), and report missing benchmark coverage. Documentation, comment and
  test-only edits need no benchmarks.
- Never hide a circular import or layering violation with a function-local import or a
  type-checking guard; fix the ownership or the dependency direction (`circular-import-analysis`,
  `dependency-direction-analysis`).
- Reach another product only through its public package or the interface it registers in shared
  code, never its underscore modules or private structs. If that surface lacks what you need, stop
  and ask its owners (`.github/CODEOWNERS`) instead of changing their internals (LA-9).
- Before committing a change that touches threads, locks, fork hooks, services, writers, remote
  config callbacks, module layout or cross-package imports, run `architecture-review` on the diff
  and fix what it reports. The rules (`FS-*`, `LA-*`) are in `docs/contributing-architecture.rst`.
- Choose the docstring style by whether Sphinx renders the docstring, not by whether the symbol is
  private: reStructuredText (with `:param:`/`:raises:` fields when useful) when rendered, plain
  prose without rST markup otherwise. Details in "Docstrings and Comments" in
  `docs/contributing.rst`. Do not add `AIDEV-*` anchors.
- This repository is public. Commits, PR text and release notes describe the change itself, never
  internal discussions, other teams' tickets or internal system names ("Pull Request Requirements"
  in `docs/contributing.rst`).
- Before pushing or opening a pull request, follow the `pull-request` skill: reviews scaled to the
  change, a Conventional Commits title, the `releasenote` decision, and the PR template.

## Repository landmarks

Tracing is in `ddtrace/_trace/` (public exports in `ddtrace/trace/`), startup in
`ddtrace/bootstrap/`, contrib patch modules in `ddtrace/contrib/internal/`, LLMObs extraction in
`ddtrace/llmobs/_integrations/`, event dispatch in `ddtrace/internal/core/` (tracing subscribers in
`ddtrace/_trace/subscribers/`), configuration in `ddtrace/internal/settings/`, the Rust extension in `ddtrace-native`, and the Python profiler in `ddtrace/profiling/`, `ddtrace/internal/profiling/` and
`ddtrace/internal/datadog/profiling/`.

## Guidance on demand

Skills live in `.agents/skills/<name>/SKILL.md` (`.claude/skills` is a compatibility symlink; edit
under `.agents/skills`). Assistants discover them by their descriptions; invoke one when the task
matches, or read its `SKILL.md` if your tool cannot. Read only the sections a task needs. Source
code defines current signatures and defaults. The rows below add the references a skill
description does not tell you about.

| Task | Load |
|------|------|
| Commits, pushing, pull requests, fork PR mirroring | `pull-request`, `releasenote` |
| Tests, environments | `run-tests`; `docs/contributing-testing.rst` |
| Authoring or proposing lint or static-analysis rules | `lint`; `.agents/skills/lint/references/authoring-rules.md` |
| Threads, locks, fork hooks, layering | `architecture-review`; `docs/contributing-architecture.rst`; `ddtrace/internal/README.md` |
| Contrib integrations | `apm-integrations`; `.cursor/rules/isolated-responsibility.mdc` |
| LLMObs integrations | `llmobs-integrations` (plus `apm-integrations` for contrib plumbing) |
| AppSec, IAST | `.cursor/rules/appsec.mdc`; `.cursor/rules/iast.mdc` before touching `ddtrace/appsec/_iast/` |
| AI Guard | `.cursor/rules/ai-guard.mdc` |
| C, C++, Rust, Cython | `.cursor/rules/native-code.mdc`; `docs/native-code-review.md` |
| Profiler (`ddtrace/profiling/`, `ddtrace/internal/{,datadog/}profiling/`) | `ddtrace/internal/datadog/profiling/docs/README.md` |
| Performance | `run-benchmarks` (whether it changed), `profile` (where and why) |
| CI scripts (`.gitlab/`, `.github/workflows/`) | "CI Scripts" in `docs/contributing.rst`; `.gitlab/benchmarks/README.md` and `microbenchmarks.md` for benchmark CI and SLOs |
| Build or installation failures | `docs/troubleshooting.rst`; `debug-build-times` for slow builds |
