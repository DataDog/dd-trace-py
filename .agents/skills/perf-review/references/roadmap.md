# Roadmap

Do not read this file during a review. It records what the skill
deliberately is not, and where it can go next.

## Where this fits

Benchmarks catch measured regressions on the operations they cover. This
skill catches unmeasured anti-patterns in any diff, and routes each one to a
benchmark or a profile. The two work together. The skill does not replace
`run-benchmarks` or `profile`.

The skill is advisory, not blocking. A nondeterministic check with false
positives that blocks merges gets ignored, or it gives false confidence.
Blocking must wait until precision is proven, and then it is likely to apply
only to a deterministic lint subset.

## What this skill is not

- **Not a repository-wide scan.** The skill reviews a diff, a branch, a PR,
  or code that the user names. It does not search the whole tree for
  anti-patterns. To hunt existing instances across the tree, use the
  `perf-find` skill ([../../perf-find/SKILL.md](../../perf-find/SKILL.md)).
  It applies these same check files repo-wide, and its findings log is
  where proposed updates to the check files come from.
- **Not a measurement.** It reads code. It never runs benchmarks or
  profiles. Each finding names what to run.
- **Not a correctness review.** Fork safety, thread rules, and layering
  belong to `architecture-review`. This skill only covers their cost.
- **Not an editor.** It never changes code.

## Ledger entries with no check

The checks come from the dd-trace-py perf-fix catalog: 182 ledger entries in
15 categories plus `misc`. Every category maps to a check. The five `misc`
entries do not, because each is a one-off mechanism with no shared pattern:

- #19179 part 2: a native map used SipHash on short internal keys. A hash
  function choice.
- #17323: a profiling extension was compiled without link-time
  optimization. A build configuration fix.
- #13110: the stack sampler ran at a fixed interval whatever its CPU cost. A
  missing control loop.
- #17994: `@callonce` cached an exception for the process lifetime. An error
  handling bug with a performance symptom. [remedies.md](remedies.md#gotchas)
  carries it as a gotcha.
- #19798: a race in the asyncio task-list walk emitted the same task many
  times. A concurrency bug with a performance symptom.

If more entries with the same mechanism arrive, promote them to a check.

## Deterministic lints

Some ledger patterns are already ast-grep rules in `.sg/rules/`, run by
`scripts/lint checks`: `span-set-tag-measured` (#14130),
`core-dispatch-list-args-*` (#7869 part 2), `pyclass-missing-traverse`
(#17867), `threading-module-import` (#21184 part 1), and `uuid4-usage`
(#21184 part 2). The review does not repeat them.

These patterns also have a fixed signature. They are candidates for new
rules:

- a literal tuple, list, or set built inside a function that a hot path
  calls (`recompute`);
- `parse_version(` on a literal inside a function;
- a module-level list extended with `+=` inside a function
  (`state-never-shrinks`);
- `wrapt.ObjectProxy` subclasses in `ddtrace/_trace/` and
  `ddtrace/contrib/internal/` (`interpreter-bound`);
- a known backtracking shape in a regex literal, such as nested quantifiers
  (`regex-backtracking`).

Move a pattern off the review once a lint checks it.
