---
name: investigate-perf
description: >
  Investigate whether a code change makes the tracer slower, by designing and measuring workloads
  until a regression is confirmed or the budget runs out. Use when asked whether a PR, branch or
  commit regresses performance in sampling-rule matching or trace encoding, or to find a workload
  that reproduces a suspected slowdown. Invoked as /investigate-perf <PR number | base..candidate>
  [sampling|encoding] [budget].
allowed-tools:
  - Bash
  - Read
  - Grep
  - Glob
---

# Investigate a performance regression

You are the investigator. You read the change, form hypotheses about which workloads make the
changed code do more work, and test them with real A/B measurements until you confirm a regression
or run out of budget. The tooling (`scripts/perf-seed`, `scripts/perf-explore`, documented in
`scripts/perf_explorer/README.md`) builds the two versions, measures, and owns the statistics; you
decide what to measure.

This is a prototype. It covers two workload targets, `sampling` (sampling-rule matching) and
`encoding` (msgpack trace encoding), and was calibrated on one 4-CPU arm64 VM. Say so in the report
when the change touches other code.

## 1. Resolve what to compare

- A PR number `N`: `git fetch origin pull/N/head` and use `FETCH_HEAD` as the candidate and the PR's
  merge base with `origin/main` (`git merge-base origin/main FETCH_HEAD`) as the baseline.
- `base..candidate`: use those refs directly. Resolve both to full SHAs with `git rev-parse` and
  show them to the user.

Read the diff (`git diff <base> <candidate> -- ddtrace/ src/`). Pick the target from the files it
touches:

| files | target |
|---|---|
| `ddtrace/_trace/sampling_rule.py`, `sampler.py`, `ddtrace/internal/glob_matching.py`, `ddtrace/internal/utils/cache.py` | `sampling` |
| `ddtrace/internal/_encoding.pyx`, `encoding.py`, span attribute storage | `encoding` |

If the diff touches neither, tell the user this tool cannot exercise that code yet, and stop unless
they ask to continue anyway.

A matching file is not enough: check that the changed functions are actually reached by the
target's timed operation (`scripts/perf-explore schema --target <target>` prints it). Follow the
call path from the timed operation into the changed lines with `grep`. Changes that are only type
annotations, imports or code the timed operation never calls cannot show up in the measurements.
If the behavioral change is off that path, say so in the plan, and either stop or run only a
small sanity check (about 4 to 8 measurements) of the code that is on the path.

Before building anything, state your plan in two or three sentences: which changed lines could cost
more, under which workload properties, and the budget (default 20 measurements, about 10 minutes
once the builds exist). Wait for the user to confirm only if they asked to review plans.

## 2. Build both versions

```bash
scripts/perf-seed build --label base-<sha12> --ref <baseline-sha>
scripts/perf-seed build --label cand-<sha12> --ref <candidate-sha>
```

The first build of a commit compiles every native extension and takes several minutes; reruns of
the same commit reuse its cache. Run the two builds one after another (they compete for CPU), in
the background, and tell the user while they run. If a label already has a wheel for that SHA, skip
its build. Do not run benchmarks or other heavy work at the same time as measurements: it adds noise.

## 3. Start a campaign

```bash
scripts/perf-explore start --target <target> --baseline base-<sha12> --candidate cand-<sha12> \
  --budget 20 --campaign <short-name>
scripts/perf-explore schema --target <target>
```

Read the schema. Every field has bounds and a default; omitted fields take their defaults, and the
defaults are deliberately ordinary workloads.

## 4. Investigate

Each measurement runs one workload spec on both builds (20 interleaved worker processes each) and
costs one unit of budget; invalid specs cost nothing and return the problems.

```bash
scripts/perf-explore measure --campaign <name> --spec '{"rules": 8, "pattern": "glob"}' \
  --hypothesis "glob rules on many distinct values miss the matcher cache"
scripts/perf-explore status --campaign <name>
```

How to read a result: `effect` is candidate median / baseline median - 1, with a 95% confidence
interval. A `regression` verdict needs a slowdown of at least 5%, p < 0.05 and an interval above
zero. Smaller effects are within the build-to-build noise on this machine, so do not chase them.

Good practice, which is what made earlier investigations succeed:

- Read the changed code and what it calls before measuring. Note constants that create thresholds
  (cache sizes, length limits) and early returns that skip the changed code entirely.
- Design contrasting pairs: two specs that differ only in the property you suspect. A regression on
  one and none on the other is strong evidence.
- Change several fields at once when the changed code only runs under a combination of conditions;
  one-field-at-a-time sweeps miss those.
- Use effect sizes, not just verdicts, to decide the next experiment. Never repeat an identical spec
  except to check noise.

When a measurement shows a regression you believe, confirm and minimize it:

```bash
scripts/perf-explore investigate --campaign <name> --spec '<the spec>' --hypothesis "<why it regresses>"
```

This costs 3 confirmation measurements plus one per field it tries to reset to its default, and
records a finding only if the regression holds. Stop after a confirmed finding unless the user asked
for more, or when the remaining budget is too small for an investigation (fewer than about 6).

## 5. Finish and report

```bash
scripts/perf-explore stop --campaign <name> --summary "<one or two sentences: what regresses, and why>"
```

`stop` removes the benchmark container and writes `report.md` in the campaign directory. Always stop
a campaign you started, even after an error, so no container keeps running.

Report to the user, in this order:

1. The verdict: regression found (with the effect and its confidence interval), or none found within
   the budget. "None found" is not proof of no regression; say what was covered. If several
   measurements were slower with confidence intervals above zero but below the threshold, report a
   possible small regression that this machine cannot attribute to the change, rather than folding
   it into "none found".
2. The minimal reproduction spec, and the command to re-measure it.
3. Your explanation, tied to specific changed lines, labeled as a hypothesis.
4. What was ruled out: the workload properties you varied with no effect.
5. Caveats: one machine, one build each, the 5% threshold, targets not covered by the tool, and
   any changed code the timed operation does not reach.
6. The path to `report.md`, which the user can paste into a PR.

Do not claim a regression that `investigate` did not confirm. Do not edit tracer code as part of an
investigation.
