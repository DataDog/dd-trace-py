---
name: create-microbenchmark
description: >
  Create or extend a dd-trace-py microbenchmark scenario under benchmarks/
  that isolates one performance mechanism: a perf finding, a hot path, or
  a fix to validate. Finds the nearest existing scenario and adds configs
  before it creates a new one, writes config.yaml and scenario.py in the
  repo's shape, wires the SLO threshold in .gitlab/benchmarks/slos/,
  registers the scenario in benchmarks/suitespec.yml, and runs the design
  checklist (representative, repeatable, robust, setup correct) before it
  calls the scenario done. Use this skill whenever the user asks to create
  a benchmark, add a scenario, add a benchmark config, benchmark this
  finding, measure a perf-find or perf-review finding, or says no scenario
  exists for a code path, even if they never say "microbenchmark". Also use
  it when run-benchmarks finds no scenario that covers a runtime change.
  Microbenchmarks only; macrobenchmark scenarios are out of scope. Running
  and comparing scenarios belongs to run-benchmarks.
allowed-tools:
  - Bash
  - Read
  - Edit
  - Write
  - Grep
  - Glob
---

# Create a microbenchmark

This skill turns a performance mechanism into a microbenchmark scenario
that isolates it. The input is a finding (from `perf-find`, `perf-review`,
or a profile), a hot path, or a fix to validate. The output is a scenario
under `benchmarks/`, its SLO entries, its suitespec entry, and a completed
checklist.

`create-microbenchmark` creates scenarios. `run-benchmarks` executes them.
For every run, follow [run-benchmarks](../run-benchmarks/SKILL.md). Do not
restate its options here or in a report. Macrobenchmark scenarios
(`.gitlab/benchmarks/macrobenchmarks.yml`) are out of scope.

## Rules

- **Extend before you create.** Add configs to the nearest existing
  scenario when its class can reach the mechanism. Create a new scenario
  only when no existing class can.
- **Do not change existing scenarios except to add configs.** You can add a
  field to the class with a neutral default value and add configs to
  `config.yaml`. Do not change what an existing config measures, and do not
  rename one. A renamed config loses its history.
- **Do not change a threshold without a run to justify it.** Every new or
  changed SLO value cites a run ID and the measured value. Never raise a
  threshold to make a regression pass.
- **Always run the checklist before you call a scenario done.** A scenario
  that runs is not yet a scenario that measures.
- **Never push.** The user decides when the scenario goes to CI.

## The design reference

Read [references/benchmark-design.md](references/benchmark-design.md)
before the first scenario in a session. It holds:

- [The three qualities](references/benchmark-design.md#the-three-qualities):
  representative, repeatable, robust, and how each one fails.
- [Verification checklist](references/benchmark-design.md#verification-checklist):
  the ordered checklist that Step 7 runs.
- [Scenario shapes](references/benchmark-design.md#scenario-shapes):
  annotated templates of `config.yaml`, `scenario.py`, the SLO entry, and
  the suitespec entry, drawn from `benchmarks/http_propagation_inject/`.
- [Backlog](references/benchmark-design.md#backlog): known gaps from our
  findings, each with the mechanism to isolate. If the user names one of
  them, start from its entry.

## Workflow

### Step 1: Understand the mechanism

Write down three things before you touch `benchmarks/`:

1. **The mechanism.** What costs time, as `file:qualname`, and why. For
   example: "`_BaggageHeader._inject` calls `urllib.parse.quote` twice per
   baggage item, even for safe ASCII."
2. **The entry point.** The customer-facing call that reaches it, and the
   chain from there. Use the hot-path map in
   [hotness.md](../perf-review/references/hotness.md#hot-path-map).
3. **What would change.** Which input makes the cost grow (item count,
   body size, unsafe characters), and which branch a fix would add. Each
   side of that branch needs a config.

If the finding came from `perf-find` or `perf-review`, its **Fix / verify
with** field often names the scenario to use. Check that claim in Step 2;
do not trust it.

### Step 2: Find the nearest existing scenario

Search from the code that changes, then from the mechanism's words:

```bash
scripts/run-benchmarks --list <file-that-holds-the-mechanism>
rg --files benchmarks -g scenario.py
rg -n '<entry point or module>' benchmarks --glob '*.py'
```

`--list` matches registered suites only. Scenarios such as `encoder` are
not in `benchmarks/suitespec.yml`, so the `rg` search must find them.

For each candidate, read `scenario.py` and `config.yaml`. The candidate is
the right one when its timed loop calls the entry point from Step 1, and a
new config field can steer it into the mechanism. Say which scenario you
chose and why, or why no scenario fits.

### Step 3: Write the configs and the scenario

Follow [Scenario shapes](references/benchmark-design.md#scenario-shapes).

- **New configs on an existing scenario.** Add each new field to the
  defaults block with a neutral value, so the existing configs keep their
  behavior. Add the field to the class with its type. Add the new configs
  at the end of `config.yaml`. PR #22231 (open at the time of writing) is
  the model: two fields, four `with_baggage_*` configs, and nothing else in
  the scenario changed.
- **A new scenario.** Create `benchmarks/<name>/scenario.py` and
  `benchmarks/<name>/config.yaml`, and `requirements_scenario.txt` if it
  needs pinned dependencies. Name the class for what it measures. The SLO
  prefix is the lowercased class name.

In both cases:

- Build all input in setup, before the `yield`, with a fixed seed or
  literal data.
- Make one loop iteration one customer operation.
- Import only what exists in both the candidate and the baseline wheel.

### Step 4: Smoke-run, then measure the spread

Run the new configs once through `run-benchmarks` to prove they execute and
produce results files (`--dry-run` first, then a focused `--configs` run).
Check the results file for every new config.

Then measure the spread. Run 10 to 20 repetitions with the same code on
both sides, and compute the CoV. The commands are in
[Measuring CoV](references/benchmark-design.md#measuring-cov). A config with
a CoV above 2 to 5% is not ready. Fix the cause (state that leaks between
loops, work too small to time, unseeded input, a busy machine) and measure
again. Do not tune the threshold around the noise.

### Step 5: Wire the SLO thresholds

Read the owning team's file under `.gitlab/benchmarks/slos/` first. Then
add one entry per new config, under the scenario's comment header, in
alphabetical order, named `<lowercased class name>-<config name>`. Base each
threshold on the measured value from a recorded run, with a small margin
(about 10%). Put the run ID and the value in your report.

A local Docker run is not a metal-runner run. If the only numbers are
local, say so in the report, and tell the user to confirm the threshold
from the first CI pipeline, which reports the scenario before it gates it.

### Step 6: Register the scenario

New scenarios only: add the entry under `suites:` in
`benchmarks/suitespec.yml`, with specific `paths` and
`type: 'microbenchmark'`. Then verify the CI wiring:

```bash
scripts/lint suitespec-check
scripts/gen_gitlab_config.py --file benchmarks/<name>/scenario.py --verbose
```

Check that `.gitlab/benchmarks/microbenchmarks-gen.yml` lists the scenario
in a matrix entry, and that the generated fail-on-breach file kept the new
thresholds. Do not commit the generated files. New configs on an existing
scenario need no suitespec change, but run the generator anyway to confirm
the thresholds merge.

### Step 7: Run the verification checklist

Go through the
[verification checklist](references/benchmark-design.md#verification-checklist)
in order: A (representativeness), B (repeatability), C (robustness), D
(setup correctness). For each item, record pass, fail, or pending, with the
evidence the item names: a call chain, a seed, a value count, a CoV, a run
ID, a command output. A failed item sends you back to the step that owns
it. Do not skip an item because an earlier run looked fine.

D4 (results in the Benchmarking Platform UI) and D5 (the CI job is green)
need a pipeline. This skill never pushes, so they stay pending. Report them
as pending, and tell the user what to check on the first pipeline.

### Step 8: Report

End with this report, and stop:

```markdown
# Microbenchmark: <scenario>, <configs added>

**Mechanism:** <file:qualname, and what costs time>
**Entry point:** <the customer-facing call and its chain>
**Scenario:** <extended <name> | new <name>>, and why
**Configs:** <each config, the branch it takes, and the customers it represents>
**Runs:** <run IDs, baseline and candidate, local or metal>
**Spread:** <CoV per config, repetitions, values per run>
**SLO:** <each entry, threshold, the run ID and measured value it rests on>
**Registration:** <suitespec entry, or "existing scenario">, generator output

## Checklist

| Item | Result | Evidence |
|---|---|---|
| A1 | pass | <...> |
| ... | ... | ... |
| D4 | pending | <what to check on the first pipeline> |
| D5 | pending | <what to check on the first pipeline> |

**Determinism tweaks:** <each tweak and why, or "none">
**Open questions:** <anything the user must decide>
```

A scenario with a failed item is not done. Report it as not done, with the
item and the fix you need.
