# perf_explorer

Measures what the tracer costs on ten realistic request workloads, and where that cost goes: tracer
time per request (span work and encoding), memory, and data volume by span kind and tag. With two
builds, it shows what changed between them. This is a proof of concept, tuned on one 4-CPU arm64
colima VM.

| piece | entry point | module |
|---|---|---|
| Tracer costs | `scripts/perf-explore costs` | `costs.py`, `explore_cli.py` |
| Workloads and sample app | `scripts/perf-explore workloads` | `workloads.py`, `apps/flask_db.py` |
| Measurement | used by `costs` | `session.py`, `sweep_driver.py` and `worker.py` (run in the benchmark container) |
| Builds from git refs | used by `costs` | `build.py` |
| Agent calibration | `costs --agent` | `calibrate.py` |
| Comparison oracle | `scripts/perf-oracle` | `oracle.py`, `stats.py`, `results.py`, `cli.py` |

Generated files (wheels, sessions, reports) go in `.perf-explorer/`, which is git-ignored.

## Usage

```sh
scripts/perf-explore costs                          # the newest release tag
scripts/perf-explore costs v4.18.0rc1               # one build
scripts/perf-explore costs v4.18.0rc1 main          # baseline and candidate, side by side
scripts/perf-explore costs '#22047' --workload n-plus-one --workload long-sql
scripts/perf-explore workloads                      # list the workloads
```

A ref is a wheel label, a branch, tag or SHA, or a PR as `#<number>`. A missing wheel is built from
the ref; the first build of a commit compiles every native extension and takes several minutes, and
later runs reuse it. A full run takes about 10 minutes for one build and 20 for two (`--rounds`,
default 10, trades time for tighter intervals).

The command prints one line per workload and the path of the report; `-v` prints the full report.
Progress goes to stderr. Results are in `.perf-explorer/costs/<name>/`: `report.md` and
`costs.json`, with every number in it.

## Workloads

All ten run through a small Flask app on sqlite and a Redis-compatible cache (fakeredis), with the
real `flask`, `sqlite3` and `redis` integrations and the real sampler:

| workload | what it does |
|---|---|
| `typical` | 5 short SQL queries per request: the reference point |
| `n-plus-one` | 40 SQL queries per request |
| `long-sql` | 10 distinct SQL statements of about 2,000 characters |
| `cache-heavy` | 30 cache commands with 512-byte values |
| `custom-tags` | 30 custom tags of 64 characters on the request span |
| `error-stack` | an exception raised 40 calls deep |
| `batch-trace` | one request creating 1,000 manual child spans, like a background job |
| `distributed` | incoming Datadog and W3C trace context and baggage, and 4 span links |
| `sampling-many-routes` | 8 glob sampling rules over 1,000 distinct routes, past the rule matcher's 256-entry cache |
| `sampling-tag-rules` | 8 tag-matching sampling rules, 10 custom tags per request |

Sampling rules keep every trace (rate 1.0), so they cost matching time without changing the data
volume. `scripts/perf-explore schema` prints every workload field.

## What the numbers mean

Every workload runs under three conditions on each build, interleaved in a new random order each
round in one benchmark container: untraced (the app's own work), traced without the writer's
encoding, and traced with it. Per request:

- **Tracer time** is traced minus untraced, split into **span work** (creating, tagging and processing
  spans, including sampling) and **encoding** (what the writer does on the request thread), with
  95% intervals from a paired bootstrap over rounds. Finalizing payloads on the writer's background
  thread is not included.
- **Memory** is what a request's finished spans hold until their trace is flushed: process RSS, which
  includes native allocations.
- **Decoded** bytes are the spans encoded one at a time (v0.4); **wire** bytes are one batched v0.5
  payload, which stores repeated strings once. The report breaks the bytes down by span kind and tag.
- With two builds, a workload is **slower** when traced time grows by at least 5% with p < 0.05 and a
  95% interval above zero; wire bytes are compared exactly (within 0.5%, for random IDs and
  timestamps).

Traces reach a stand-in for the tracer's writer, after every trace processor (sampling, trace tags,
service names), exactly where the real writer receives them; nothing is sent. The database and cache
are in-process, so the tracer's share of a request is larger here than with network calls.

## Bytes forwarded by a Datadog Agent

`costs --agent` also sends each workload's traces through a local Datadog Agent
(`datadog/agent:7.60.0`) and reports the bytes it forwarded (zstd-compressed, from its "Flushed
traces" debug log lines) per request. The Agent's credentials come from `--env-file` (default
`~/.env`, or `PERF_EXPLORER_ENV_FILE`), which must define `DD_API_KEY` and `DD_SITE`. The file is
passed only to `docker run --env-file`; the tool never reads it, never prints the Agent's
configuration, and drops any Agent log line that mentions a key. Traces are tagged
`env:perf-explorer` and `service:perf-explorer-app`, and are ingested into the key's organization.
It adds about 1.5 minutes per workload.

## Builds

`build.py` checks each ref out in a detached worktree under `.perf-explorer/refs/<sha>`, kept so a
later build of the same commit reuses its native build cache, and builds the wheel inside the
benchmark image. Cython is pinned through `PIP_CONSTRAINT`, because extensions compiled with
different Cython versions were found to differ, and Rust through `RUSTUP_TOOLCHAIN` (default
1.94.0), because `setup.py` compares rustc versions as strings and rejects Rust 1.100 and later.
Remove old checkouts with `git worktree remove`.

## Comparison oracle

`scripts/perf-oracle` decides whether a candidate is slower than, faster than or the same as the baseline, using pyperf result files written by `scripts/run-benchmarks`. If the measurement looks contaminated, it returns `invalid` instead of a verdict.

```sh
# Every scenario and config in a run directory
scripts/perf-oracle run-dir benchmark-artifacts/<run-id>/

# One pair of files, as JSON, recording the revisions and workload that were compared
scripts/perf-oracle compare baseline.json candidate.json --json \
  --baseline-ref <sha> --candidate-ref <sha> --meta workload_seed=7

# Reject a run whose baseline is far from a known reference median (in seconds)
scripts/perf-oracle run-dir benchmark-artifacts/<run-id>/ --reference-median 0.00084
```

Verdicts are `regression`, `improvement`, `no_change` and `invalid`. Use `--json` for the full record: effect, confidence interval, p-value, per-side summaries with file hashes, every issue found, the settings and the provenance.

### How it decides

- **Unit of evidence:** the worker process. pyperf runs each side in about 20 worker processes of 3 values each. Values from one worker are correlated, so the oracle compares the 20 per-worker means.
- **Effect:** `median(candidate worker means) / median(baseline worker means) - 1`. One slow worker can't move it.
- **Significance:** a two-sided Mann-Whitney test on the worker means, plus a seeded bootstrap confidence interval for the effect. A regression needs `p < alpha`, a confidence interval entirely above zero, and an effect of at least `--min-effect`. Improvements are symmetric.
- **Reproducibility:** the same files and settings always produce the same verdict.

### Why not pyperf or perf-analyze

On ten unchanged-code (A/A) runs of `sampling_rule_matches/high_match` and `encoder/one-trace` on a 4-CPU arm64 colima VM:

| check | false alarms out of 20 |
|---|---|
| pyperf `compare_to` t-test | 7 |
| `perf-analyze` 2% threshold on means | 2 |
| this oracle | 0 |

Scaling the candidate side of those same runs to imitate slowdowns, the oracle caught +1% on sampling in 8 of 10 runs and +2% in 10 of 10. For encoder it caught +2% in 5 of 10 and +5% in 10 of 10. These detection numbers are synthetic; calibrate them on the machine you're using.

### Checks that make a run invalid

| code | trigger |
|---|---|
| `suspended` | Wall-clock time passed between workers that the VM's `uptime` didn't, meaning the machine slept. |
| `stall` | A gap between workers of more than 10× the typical gap and more than 30 s. |
| `too_few_processes` | Fewer than `--min-processes` workers on one side. |
| `outlier_processes` | More than 20% of workers are more than 10 MADs from the median. Fewer than that is only a warning. |
| `environment_mismatch`, `name_mismatch`, `unit_mismatch` | The two sides weren't measured the same way. |
| `baseline_out_of_range` | The baseline median is more than 25% from `--reference-median`. The candidate is never range-checked, because a large regression is the thing being looked for. |
| `missing_result` | A baseline file has no candidate counterpart (`run-dir` only). |

`high_load`, `uneven_values` and `process_count_mismatch` are warnings only. The load average inside the VM doesn't show load on the host. The `suspended` and `stall` checks catch the effects of host contamination instead.
