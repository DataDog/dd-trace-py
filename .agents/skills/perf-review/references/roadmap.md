# Roadmap

Do not read this file during a review. It records where the skill fits and
what should move out of it.

## Where this fits

Benchmarks catch measured regressions on the operations they cover. This
skill catches unmeasured anti-patterns in any diff, and routes each one to a
benchmark or a profile. To find existing instances across the whole tree,
use the `perf-find` skill, which applies these same check files.

The skill is advisory, not blocking. A nondeterministic check with false
positives that blocks merges gets ignored, or it gives false confidence.
Blocking must wait until precision is proven, and then it is likely to apply
only to a deterministic lint subset.

## Ledger entries with no check

Every catalog category maps to a check except `misc`: five one-off
mechanisms with no shared pattern. If more entries with the same mechanism
arrive, promote them to a check.

## Deterministic lints

Some patterns are already ast-grep rules in `.sg/rules/`, run by
`scripts/lint checks`: `span-set-tag-measured` (#14130),
`core-dispatch-list-args-*` (#7869 part 2), `pyclass-missing-traverse`
(#17867), `threading-module-import` (#21184 part 1), and `uuid4-usage`
(#21184 part 2). The review does not repeat them.

More patterns have a fixed signature and are candidates for new rules:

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
