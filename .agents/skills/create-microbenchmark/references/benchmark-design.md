# Benchmark design

This file holds the design expertise for `create-microbenchmark`. The
qualities and the checklist are distilled from Datadog's internal
Benchmarking Checklists (APMINT space). The shapes come from this
repository's own scenarios.

Contents:

1. [The three qualities](#the-three-qualities): what makes a scenario
   trustworthy.
2. [Verification checklist](#verification-checklist): the ordered
   checklist to run on each scenario before you call it done.
3. [Measuring CoV](#measuring-cov): the repetition run and the spread
   formula.

For scenario shapes, imitate the nearest existing scenario under
`benchmarks/`; the internal Benchmarking Checklists (APMINT space) cover
the general shape. Setup correctness (CI wiring) lives in
[setup-correctness.md](setup-correctness.md).

## The three qualities

A benchmark result is only useful when the scenario is representative,
repeatable, and robust. Each quality fails in its own way, so check each one
on its own.

### Representative

The scenario executes something that customers actually run.

- **Code path.** The timed region goes through the same entry point that
  customer code uses: a public API, an integration wrapper, a core event, a
  request handler. A call to a private helper is acceptable only when the
  public path adds no cost that the mechanism depends on. Use the hot-path
  map in [hotness.md](../../perf-review/references/hotness.md#hot-path-map)
  to name the entry point.
- **Input data.** The input has the structure of production data: the same
  types, nesting, sizes, and character mix. A baggage header with 5 safe
  items and one with 20 items that need escaping are different inputs. Say
  where the shape comes from (a customer payload, a spec limit, a framework
  default).
- **Parameters.** Each config uses settings that customers use. Start from
  the defaults. Add the opt-in setting that turns on the mechanism, and
  name the customer population that has it on.
- **Coverage is king.** Cover the critical execution paths that the
  mechanism touches: span creation, trace creation, span finish,
  propagation, encoding. Cover the fast path and the slow path of a fix
  (for example, all keys safe, half unsafe, all unsafe).
- **Load.** Too little load understates the overhead. Too much load
  inflates it. One loop iteration should be one customer operation (one
  inject, one request, one encode), at the sizes customers send.

### Repeatable

Two runs of the same code give the same number.

- **Seeded input.** Do not use random input data without a fixed seed.
  Generate data in setup with `random.seed(<constant>)`, as
  [encoder/utils.py](../../../../benchmarks/encoder/utils.py) does with
  `random.seed(1)`. Use a PRNG with predictable cost, and keep it out of
  the timed loop.
- **N >= 30 iterations per run.** The metric must be stable within a run.
  pyperf collects values in many worker processes (20 processes and 3 values
  each by default, so 60 values). Do not lower `--processes` or `--values`
  below 30 values in total.
- **M >= 5 repetitions per comparison.** Merge the repetitions into one
  merged run. Compare merged runs only. Never compare individual runs.
- **Measure the spread at design time.** Run 10 to 20 repetitions of the
  same code and compute the Coefficient of Variation (CoV, the standard
  deviation divided by the mean) of the per-run means. The bar is a CoV
  under 2 to 5%. A scenario above the bar is not ready, whatever its
  result.
- **No state leaks between loops.** A cache that warms in the first loop
  makes later loops cheaper. Warm the cache in setup, or reset it in each
  loop, and say which one the scenario measures.

### Robust

The environment does not change the result.

- **Idle environment.** Nothing else runs during the benchmark. Check the
  load average, disk IO, network IO, and the CPU and RSS of the machine
  while it is idle, before the run and during it.
- **Benchmarking Platform runners.** Final numbers come from the metal
  runners (`runner:apm-k8s-tweaked-metal`, the tag of the `.benchmarks` job
  in [microbenchmarks.yml](../../../../.gitlab/benchmarks/microbenchmarks.yml)).
  Never use common CI runners. Local Docker runs on a laptop are for design
  and smoke tests only.
- **Determinism tweaks are a trade.** A fixed hash seed
  (`PYTHONHASHSEED`), pinned CPUs, or isolated processes improve
  repeatability. They also remove variation that customers see, so they
  reduce representativeness. Use them deliberately, and say in the scenario
  which tweaks it uses and why.

## Verification checklist

Items A to C live here. Item D, setup correctness, lives in
[setup-correctness.md](setup-correctness.md).

Run this checklist on every new scenario and on every new config. Run the
items in order: a representativeness failure makes the repeatability numbers
meaningless. For each item, record **pass**, **fail**, or **pending**, and
the evidence. A scenario is done only when every item passes. Items D4 and
D5 need a CI pipeline; they stay pending until the user reports the
pipeline result.

### A. Representativeness review

- [ ] **A1. The scenario executes in customer systems.** Name the entry
  point and the call chain from it to the mechanism, as `file:qualname`.
  Evidence: the chain, read in the source.
- [ ] **A2. The input data structure matches production.** Name the types,
  sizes, and character mix, and where they come from. Evidence: the data
  builder in `scenario.py` and the source of the shape.
- [ ] **A3. The parameters are ones customers use.** Each config names the
  setting it changes and the customers it represents. Evidence: the
  `config.yaml` entry and the setting's default.
- [ ] **A4. The configs cover the paths the mechanism touches.** The fast
  path and the slow path each have a config. Evidence: a list of configs
  with the branch each one takes.
- [ ] **A5. The mechanism is visible in the timed region.** Setup runs
  before the `yield`, not in the loop. The mechanism is a measurable part
  of one loop iteration. Evidence: a profile or a back-of-envelope cost
  (`scripts/run-benchmarks --profile`, see
  [run-benchmarks](../../run-benchmarks/SKILL.md)).

### B. Repeatability

- [ ] **B1. The input is seeded or fixed.** Evidence: the
  `random.seed(<constant>)` call or the literal data, and no PRNG call in
  the loop.
- [ ] **B2. N >= 30 values per run.** Evidence: the value count in the
  results file (`pyperf stats` prints it), and no lowered `--processes` or
  `--values`.
- [ ] **B3. M >= 5 repetitions, merged.** Evidence: the run IDs that were
  merged and the merged results file.
- [ ] **B4. CoV under 2 to 5% over 10 to 20 repetitions.** Evidence: the
  CoV per config, from the commands in
  [Measuring CoV](#measuring-cov).
- [ ] **B5. No state leaks between loops.** Evidence: the caches and
  growing containers that the loop touches, and whether each is warm or
  reset.

### C. Robustness

- [ ] **C1. The environment was idle.** Evidence: load average, disk IO,
  and network IO before and during the design runs (`uptime`, `iostat`,
  `vmstat` or `vm_stat`, `top`).
- [ ] **C2. Final numbers come from the metal runners.** Evidence: the
  scenario runs in the `microbenchmarks` job, which carries the
  `runner:apm-k8s-tweaked-metal` tag. Local numbers are labeled as local.
- [ ] **C3. Determinism tweaks are listed.** Evidence: each tweak, or
  "none", with the reason.

### D. Setup correctness

- [ ] **D1. A CI trigger exists.** The scenario has an entry in
  `benchmarks/suitespec.yml` with specific paths, and the generator puts it
  in a matrix entry. Evidence: `scripts/lint suitespec-check` passes, and
  `scripts/gen_gitlab_config.py --file benchmarks/<name>/scenario.py
  --verbose` lists the scenario in
  `.gitlab/benchmarks/microbenchmarks-gen.yml`. Do not commit the generated
  files.
- [ ] **D2. Each config has an SLO entry.** The name is
  `<lowercased class name>-<config name>`, and the threshold comes from a
  recorded run. Evidence: the SLO entry and the run ID.
- [ ] **D3. The scenario runs on the baseline wheel.** CI runs the scenario
  against the candidate and the baseline. Every import must resolve on
  both. Evidence: a run against the published baseline, or a guarded
  import.
- [ ] **D4. Results report to the Benchmarking Platform UI.** Evidence: the
  `benchmarks-pr-comment` table or the BP UI lists each new config.
  Pending until the user has a pipeline.
- [ ] **D5. The CI job is green after the scenario is added.** Evidence:
  the `microbenchmarks` job and `check-slo-breaches` pass. The first
  pipeline compares against a baseline without the new configs, so it has
  nothing to compare; the next commit is gated normally. Pending until the
  user has a pipeline.

### Measuring CoV

Measure the spread with the same code on both sides, so that every
difference is noise. Use `run-benchmarks` for the runs (see
[run-benchmarks](../../run-benchmarks/SKILL.md) for its options). Give each
repetition its own run ID:

```bash
for i in $(seq 1 10); do
  scripts/run-benchmarks --scenario <name> --configs <config> \
    --baseline . --candidate . --run-id cov-<name>-$i --artifacts ./benchmark-artifacts/
done
```

Then compute the CoV of the per-run means, and the within-run CoV, for one
config:

```bash
uv run -q --with pyperf python3 - benchmark-artifacts/cov-<name>-*/<name>/candidate/results.<config>.json <<'EOF'
import statistics
import sys

import pyperf

benches = [pyperf.Benchmark.load(path) for path in sys.argv[1:]]
means = [bench.mean() for bench in benches]
print(f"repetitions: {len(means)}")
print(f"values per run: {min(bench.get_nvalue() for bench in benches)} (min)")
print(f"within-run CoV: {max(bench.stdev() / bench.mean() for bench in benches):.2%} (max)")
print(f"between-run CoV: {statistics.stdev(means) / statistics.mean(means):.2%}")
EOF
```

To merge M repetitions into one merged run for a comparison, add the runs
of each file to the first one:

```bash
uv run -q --with pyperf python3 -m pyperf convert first.json --add second.json -o merged.json
```

Repeat `--add` once per extra repetition (one `convert` call per file).
pyperf refuses to merge runs whose metadata differ, for example the Python
executable path. The benchmark container uses fixed venv paths, so runs of
the same side merge. Do not merge a baseline file into a candidate file. Then
compare the merged baseline with the merged candidate:
`pyperf compare_to merged-baseline.json merged-candidate.json`.
