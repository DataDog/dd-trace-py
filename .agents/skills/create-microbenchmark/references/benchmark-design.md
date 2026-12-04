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
3. [Scenario shapes](#scenario-shapes): annotated templates of
   `config.yaml`, `scenario.py`, the SLO entry, and the suitespec entry.
4. [Backlog](#backlog): known gaps from our findings, each with the
   mechanism to isolate.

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

## Scenario shapes

A microbenchmark scenario has three files under `benchmarks/<name>/`, plus
one SLO entry and, for a new scenario, one suitespec entry. The templates
below are drawn from
[http_propagation_inject](../../../../benchmarks/http_propagation_inject/)
and from PR #22231, which added the `with_baggage_*` configs to it (open at
the time of writing). Read
[encoder](../../../../benchmarks/encoder/) for a second shape: data built
in a `utils.py` helper with a fixed seed.

### config.yaml

The first config defines the defaults with a YAML anchor. Every other
config merges the defaults and overrides only what it changes. To add a
config, add new fields to the defaults block with a neutral value (one that
keeps the existing configs' behavior), then add the new configs at the end.

```yaml
ids_only: &defaults          # first config, and the anchor for the defaults
  sampling_priority: ""      # one key per field of the scenario class
  dd_origin: ""
  meta: ""
  baggage_items: 0           # added by #22231: neutral value, existing configs unchanged
  baggage_unsafe_values: 0

with_sampling_priority:      # an existing config: merge the defaults, override one field
  <<: *defaults
  sampling_priority: "1"

with_baggage_5_safe:         # added configs go at the end, named for what they vary
  <<: *defaults
  sampling_priority: "1"
  baggage_items: 5

with_baggage_20_half_unsafe_values:  # the slow path of the fix gets its own config
  <<: *defaults
  sampling_priority: "1"
  baggage_items: 20
  baggage_unsafe_values: 10
```

Config names become part of the SLO name, so keep them stable. Renaming a
config drops its history.

### scenario.py

The class inherits `bm.Scenario`. Its annotated fields are the config keys;
`bm` turns them into command-line options. `run()` does setup, then yields
one function that runs `loops` iterations. Only that function is timed.

```python
import json

import bm

from ddtrace._trace.context import Context
from ddtrace.propagation import http


class HTTPPropagationInject(bm.Scenario):  # SLO prefix: the lowercased class name
    sampling_priority: str                 # one field per config key, with its type
    dd_origin: str
    meta: str
    baggage_items: int                     # added by #22231
    baggage_unsafe_values: int

    def run(self):
        # Setup: parse the config and build the input once, outside the timed loop.
        sampling_priority = None
        if self.sampling_priority != "":
            sampling_priority = int(self.sampling_priority)
        dd_origin = self.dd_origin or None

        meta = None
        if self.meta:
            meta = json.loads(self.meta)

        # Fixed, production-shaped input: safe keys, a controlled share of unsafe values.
        baggage = {
            f"user.key{i}": f"Acme Corp, Inc; \u00e9{i}" if i < self.baggage_unsafe_values else f"value-{i}-3_abc"
            for i in range(self.baggage_items)
        }

        ctx = Context(
            trace_id=8336172473188639332,
            span_id=6804240797025004118,
            sampling_priority=sampling_priority,
            dd_origin=dd_origin,
            meta=meta,
            baggage=baggage,
        )

        def _(loops):
            for _ in range(loops):
                # The timed region: one customer operation per iteration.
                http.HTTPPropagator.inject(ctx, {})

        yield _
```

Shape rules:

- `bm` freezes the setup heap with `gc.freeze()` before the timed region
  (see [bm/_scenario.py](../../../../benchmarks/bm/_scenario.py)). Build all
  input before the `yield` so the collector does not rescan it.
- CI runs the scenario against the candidate wheel and the baseline wheel.
  Import only symbols that exist in both, or guard the import with a
  fallback, as
  [appsec_iast_aspects/scenario.py](../../../../benchmarks/appsec_iast_aspects/scenario.py)
  does.
- Put extra dependencies in `requirements_scenario.txt`, pinned.
- `bm` also writes a cProfile `.pstats` file per config from a separate
  run of `cprofile_loops` loops (200 by default). Set the class attribute
  `cprofile_loops: int = <n>` to change it, or to 0 to disable it, as
  [span/scenario.py](../../../../benchmarks/span/scenario.py) does.

### SLO entry

Each config needs one entry in its owning team's file under
`.gitlab/benchmarks/slos/`. The file name is the team slug, and
`.github/CODEOWNERS` routes review to that team. Entries sit under the
scenario's comment header, in alphabetical order. #22231 added these to
[apm-sdk-capabilities.yml](../../../../.gitlab/benchmarks/slos/apm-sdk-capabilities.yml):

```yaml
          # httppropagationinject
          - name: httppropagationinject-with_baggage_20_half_unsafe_values  # <class>-<config>
            thresholds:
              - execution_time < 0.08 ms   # measured value plus a small margin (about 10%)
          - name: httppropagationinject-with_baggage_5_safe
            thresholds:
              - execution_time < 0.03 ms
```

Base the threshold on a recorded run, not on a guess. Prefer metal-runner
numbers from the first CI pipeline (the scenario reports before it is
gated). Record the run ID next to the change in the PR description.

### suitespec entry

A new scenario needs an entry under `suites:` in
[benchmarks/suitespec.yml](../../../../benchmarks/suitespec.yml). New
configs of an existing scenario do not.

```yaml
  http_propagation_inject:
    paths:                                   # changes to these paths run the scenario
      - '@bootstrap'                         # component aliases from the components: block
      - '@core'
      - '@tracing'
      - benchmarks/http_propagation_inject/* # the scenario itself
      - benchmarks/suitespec.yml             # the declaration
    cpus_per_run: 1                          # keep 1 unless the scenario needs more
    type: 'microbenchmark'                   # required: the generator selects on it
```

Keep `paths` specific. A scenario with broad paths runs on pipelines it
cannot say anything about. The full CI procedure is in
[microbenchmarks.md](../../../../.gitlab/benchmarks/microbenchmarks.md#adding-a-benchmark).

## Backlog

Known gaps from the perf-scan hunts (see the
[findings log](../../perf-scan/references/findings-log.md)). Each entry
names the mechanism to isolate, the nearest scenario, and the configs that
would show it. Check the fix state again before you start: a fix can land
and change what the scenario must show.

### AppSec aiohttp full-body parse

- **Mechanism.** `ddtrace/appsec/_contrib/aiohttp/__init__.py:_analyze_body`
  decodes and parses the full request body (up to the aiohttp
  `client_max_size` of 1 MB). The WAF keeps at most 4096 characters per
  string and 256 objects per container
  (`ddtrace/appsec/_ddwaf/ddwaf_types.py:_build_ddwaf_object`).
- **Nearest scenario.** None. No scenario covers aiohttp or an AppSec WAF
  request body. `flask_simple` has `appsec-post`, but on another framework,
  so this needs a new scenario.
- **Configs.** JSON and urlencoded bodies at 4 KB, 64 KB, and 1 MB, with
  AppSec off and on. Build the body with a fixed seed and realistic nesting.

### botocore DynamoDB BatchWriteItem span pointers

- **Mechanism.**
  `ddtrace/_trace/utils_botocore/span_pointers/dynamodb.py:_identify_dynamodb_batch_write_item_processed_items`
  deep-copies every requested write request. For a `PutRequest`, the
  primary-key lookup then returns nothing when the table has no configured
  primary keys (`DD_BOTOCORE_DYNAMODB_TABLE_PRIMARY_KEYS`, empty by
  default), so every copy is discarded.
- **Nearest scenario.** None for botocore. Call
  `_extract_span_pointers_for_dynamodb_response` with a recorded request and
  response, so the scenario needs no network.
- **Configs.** 1, 25 (the BatchWriteItem limit), and 25 items with nested
  attributes; put and delete requests; tables with and without configured
  primary keys; some unprocessed items.

### LLMObs decorator inspect.signature per call

- **Mechanism.**
  `ddtrace/llmobs/decorators.py:_llmobs_decorator.decorator.inner.wrapper`
  and its generator siblings call `signature(func)` on every call, though
  `func` is fixed at decoration. Draft #22119 only gates it.
- **Nearest scenario.** None for LLMObs. A new scenario calls a decorated
  function in the loop, with LLMObs enabled and the writer stubbed.
- **Configs.** Functions with 0, 3, and 10 parameters; automatic I/O
  annotation on and off; sync and generator functions.

### echion unwind_tasks preallocation

- **Mechanism.**
  `ddtrace/internal/datadog/profiling/stack/src/echion/threads.cc:ThreadInfo::unwind_tasks`
  builds five per-sample containers at zero capacity and grows them to
  `all_tasks.size()`, per sample per asyncio thread.
- **Nearest scenario.** `recursive_computation` has a `deep-profiled`
  config but no asyncio tasks. The cost is on the sampling thread, so the
  application's `execution_time` shows it only through CPU and GIL
  contention. Decide how to measure the sampler's own time before you write
  the scenario.
- **Configs.** 10, 100, and 1000 pending asyncio tasks with the stack
  profiler on and off.

### RASP open() capability re-derivation

- **Mechanism.**
  `ddtrace/appsec/_contrib/filesystem/patch.py:wrapped_builtin_open` and
  `wrapped_path_open` call `get_rasp_capability("lfi")` on every `open()`.
  That call runs function-local imports, an ASM context check, and a
  `getattr` each time, though the answer changes only on rule updates.
- **Nearest scenario.** None for RASP. A new scenario opens one temporary
  file in the loop.
- **Configs.** AppSec off; AppSec on outside a request; AppSec on inside an
  ASM request context with LFI enabled.

### IAST evidence-redaction regexes

- **Mechanism.** The SQL and command-injection analyzers in
  `ddtrace/appsec/_iast/_evidence_redaction/` backtrack quadratically on
  some inputs: an unclosed `/*`, runs of `$`, runs of newlines before
  `sudo`. The fix is in flight in #22283.
- **Nearest scenario.** The `appsec_iast_*` scenarios cover aspects and
  propagation, not redaction. Extend one only if its class can reach
  `SensitiveHandler.scrub_evidence`; otherwise create a new scenario.
- **Configs.** A typical query and command (the representative case), and
  each adversarial shape at 1 KB and 10 KB. Keep adversarial sizes small
  enough that one value stays well under a second on the baseline.
