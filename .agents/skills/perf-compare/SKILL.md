---
name: perf-compare
description: >
  Check whether a candidate build of the tracer is slower or sends more data than a baseline, on eight
  realistic request workloads. Use when asked whether a PR, branch or commit regresses request time
  or trace volume, or how two builds or releases differ. Not the CI microbenchmarks or SLOs: those are
  run-benchmarks. For what one build costs and where, use perf-costs. Invoked as
  /perf-compare [<baseline>] <candidate> [workload...].
allowed-tools:
  - Bash
  - Read
  - Grep
  - Glob
---

# Compare two tracer builds

`scripts/perf-explore compare [<baseline>] <candidate> [--workload <name>]...` runs the workloads
on both builds, interleaved, and writes a report. With only a candidate, the baseline is where it
branched from main; `'#<number>'` compares a PR with its merge base. `scripts/perf_explorer/README.md`
covers refs, workloads, run times and output. Run it in the background, tell the user while it runs,
and run nothing else heavy alongside it.

Before running it, read the diff (`git diff <baseline> <candidate> -- ddtrace/ src/`) and say up
front if it touches code no workload runs. The workloads cover the flask, sqlite3 and redis
integrations, span creation and tagging, trace processors and encoding. No workload sets sampling
rules; for a sampling change, use the `sampling_rule_matches` scenario (run-benchmarks).

## Read the report

`report.md` (the `Report:` path) has, per workload, traced time on both builds, the change with its
95% interval, a verdict, and wire bytes on both builds (exact); then the span kinds whose count or
span size changed. Slower or faster needs a change of at least 5%, p < 0.05 and an
interval that excludes zero.

To explain a slower workload, run perf-costs on each build with `--workload` for it (span work or
encoding, which span kinds), then profile for which functions.

## Report to the user

1. The per-workload table, copied from `report.md` as it is, then its "Span kinds whose bytes
   changed" tables if there are any.
2. The verdict in one line: the slower or bigger workloads with their change and interval, or "none
   at the 5% threshold".
3. At most two one-line findings tied to specific changed lines, labeled as hypotheses, only if a
   workload changed.
4. One line of caveats: one machine, one build each, the 5% threshold, and any changed code no
   workload runs.
5. The report path.

Do not claim a slowdown the verdict does not show. Do not edit tracer code as part of a comparison.
