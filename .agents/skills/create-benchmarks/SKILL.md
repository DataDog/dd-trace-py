---
name: create-benchmarks
description: >
  Create or extend a dd-trace-py microbenchmark scenario under benchmarks/
  to isolate one performance mechanism, when no existing scenario covers it.
  Picks the cheapest honest measurement first (existing scenario, before/after
  profile, then a new scenario), writes config.yaml and scenario.py in the
  repo's shape, wires the SLO threshold in .gitlab/benchmarks/slos/, registers
  the scenario in benchmarks/suitespec.yml, and runs the design checklist
  before calling it done. Use whenever the user asks to create a benchmark,
  add a scenario or config, measure a perf-scan or perf-review finding, or
  says no scenario exists for a code path. Also use it when run-benchmarks
  finds no scenario for a runtime change. Microbenchmarks only; running and
  comparing belongs to run-benchmarks.
allowed-tools:
  - Bash
  - Read
  - Edit
  - Write
  - Grep
  - Glob
---

# Create a microbenchmark

Pick the cheapest honest measurement first. A new scenario is the last
resort, not the default.

1. **A scenario exists.** Run it with `run-benchmarks`. Do not create anything.
2. **No scenario, and the effect is large enough to sample.** Profile before
   and after the fix with the `profile` skill and compare. Cheaper than a
   scenario, but it proves nothing for sub-microsecond per-call costs.
3. **No scenario, and the fix needs a durable gate.** Create the scenario
   here. The rest of this skill is that case.

`create-benchmarks` creates scenarios. `run-benchmarks` executes them.
For every run, follow [run-benchmarks](../run-benchmarks/SKILL.md). Do not
restate its options. Macrobenchmarks are out of scope.

## Rules

- **Extend before you create.** Add configs to the nearest existing scenario
  when its class can reach the mechanism. Create a new scenario only when
  no existing class can.
- **Do not change existing scenarios except to add configs.** A renamed
  config loses its history. A changed config changes what it measures.
- **Do not change a threshold without a run to justify it.** Every SLO
  value cites a run ID and a measured value. Never raise a threshold to
  make a regression pass.
- **Always run the checklist.** A scenario that runs is not yet a scenario
  that measures.
- **Never push.** The user decides when the scenario goes to CI.

Read [references/benchmark-design.md](references/benchmark-design.md)
before the first scenario in a session: the three qualities, the
verification checklist (A to C), and the CoV measurement. Setup
correctness (D) lives in
[references/setup-correctness.md](references/setup-correctness.md).

## Find the nearest scenario

Write down the mechanism (`file:qualname` and what costs time), the entry
point (the customer-facing call that reaches it, per
[hotness.md](../perf-review/references/hotness.md#hot-path-map)), and what
would change (which input grows the cost, which branch a fix adds; each
side of that branch needs a config).

```bash
scripts/run-benchmarks --list <file-that-holds-the-mechanism>
rg --files benchmarks -g scenario.py
rg -n '<entry point or module>' benchmarks --glob '*.py'
```

`--list` covers registered suites only. Scenarios like `encoder` are not in
`benchmarks/suitespec.yml`; the `rg` search must find them. Read each
candidate's `scenario.py` and `config.yaml`. The right scenario's timed
loop calls the entry point, and a new config field can steer it into the
mechanism. Say which you chose and why, or why none fits.

## Write the configs and the scenario

Imitate the nearest existing scenario's `config.yaml` and `scenario.py`.

- **New configs on an existing scenario.** Add each field to the defaults
  block with a neutral value, so existing configs keep their behavior. Add
  the new configs at the end of `config.yaml`. Do not change an existing
  config.
- **A new scenario.** Create `benchmarks/<name>/scenario.py` and
  `benchmarks/<name>/config.yaml`, plus `requirements_scenario.txt` when it
  needs pinned dependencies. Name the class for what it measures; the SLO
  prefix is the lowercased class name.

In both cases: build all input in setup with a fixed seed or literal data,
make one loop iteration one customer operation, and import only what exists
in both the candidate and the baseline wheel.

## Smoke-run, then measure the spread

`--dry-run` first, then a focused `--configs` run through `run-benchmarks`.
Check the results file for every new config; a successful exit is not
coverage. Resolve the baseline from a local checkout inside the worktree
mount; GitHub-ref baselines fail, and the container sees only the mount.
Run measurements one at a time per machine: concurrent runs skew each
other (6 to 8% same-code skew observed). Serialize with the bench lock:
acquire `while ! mkdir ~/bench.lock 2>/dev/null; do sleep 20; done`,
release with `rmdir ~/bench.lock`, and break it if it is older than one
hour. A delta must clear the measured
same-code skew.

Then run 10 to 20 repetitions with the same code on both sides
and compute the CoV per
[Measuring CoV](references/benchmark-design.md#measuring-cov). Above 2 to
5% is not ready: fix the cause (state leaking between loops, work too
small to time, unseeded input, a busy machine) and measure again. Do not
tune the threshold around the noise.

## Wire the SLO and register

Read the owning team's file under `.gitlab/benchmarks/slos/` first. Add one
entry per new config, `<lowercased class name>-<config name>`, based on the
measured value from a recorded run with a small margin (about 10%). A local
Docker run is not a metal-runner run; if the only numbers are local, say
so, and tell the user to confirm the threshold from the first CI pipeline.

New scenarios only: add the entry under `suites:` in
`benchmarks/suitespec.yml` with specific `paths` and `type: 'microbenchmark'`.

```bash
scripts/lint suitespec-check
scripts/gen_gitlab_config.py --file benchmarks/<name>/scenario.py --verbose
```

Check the generated matrix lists the scenario and the thresholds merge. Do
not commit generated files.

## Checklist and report

Run the
[verification checklist](references/benchmark-design.md#verification-checklist)
in order: representativeness, repeatability, robustness, setup correctness.
Record pass, fail, or pending per item with the evidence it names. A failed
item sends you back to the step that owns it. The pipeline items (results
in the BP UI, CI green) stay pending: this skill never pushes.

End with this report, and stop:

```markdown
# Microbenchmark: <scenario>, <configs added>

**Mechanism:** <file:qualname, and what costs time>
**Entry point:** <the customer-facing call and its chain>
**Scenario:** <extended | new>, and why
**Configs:** <each config, the branch it takes, the customers it represents>
**Runs:** <run IDs, local or metal>
**Spread:** <CoV per config>
**SLO:** <each entry, threshold, run ID and measured value it rests on>
**Registration:** <suitespec entry or "existing scenario">
**Checklist:** <pass/fail per item with evidence; pending items and what to check on the first pipeline>
```

A scenario with a failed item is not done. Report it as not done, with the
item and the fix it needs.
