# perf_explorer

Prototype tooling for an explorer that searches for tracer performance regressions in sampling-rule
matching and trace encoding. A strategy (random search, a heuristic sweep, or a Claude agent)
proposes workloads; each one is measured on a baseline and a candidate build; a statistical oracle
decides whether the candidate is slower; suspected regressions are confirmed and reduced to a
minimal reproduction. This is a proof of concept, tuned on one 4-CPU arm64 colima VM.

| piece | entry point | module |
|---|---|---|
| Comparison oracle | `scripts/perf-oracle` | `oracle.py`, `stats.py`, `results.py`, `cli.py` |
| Seeded regressions | `scripts/perf-seed` | `seeds.py`, `seeding.py`, `seed_cli.py` |
| Workload specs | `scripts/perf-explore schema` | `workloads.py` |
| Benchmark session | used by campaigns | `session.py`, `driver.py` and `worker.py` (run in the benchmark container) |
| Campaigns and strategies | `scripts/perf-explore run` | `campaign.py`, `strategies.py`, `agent.py`, `explore_cli.py` |

Generated files (wheels, sessions, campaign ledgers) go in `.perf-explorer/`, which is git-ignored.

## Quick start

```sh
# Build an unseeded baseline wheel and a seeded candidate, checked to differ only in the seed's file
scripts/perf-seed build --label base
scripts/perf-seed build --label dev-cache-n32 --seed sampling-cache-shrink --n 32 --against base

# Search for the regression with random search, a 20-measurement budget
scripts/perf-explore run --target sampling --baseline base --candidate dev-cache-n32 \
  --strategy random --budget 20

# The same with the Claude agent (needs Claude API credentials; see "Agent" below)
scripts/perf-explore run --target sampling --baseline base --candidate dev-cache-n32 \
  --strategy agent --budget 20
```

Each campaign writes `campaign.json`, `ledger.jsonl` (every measurement), `findings.jsonl` and
`summary.json` under `.perf-explorer/campaigns/<name>/`; agent campaigns also write
`agent_turns.jsonl` with every model turn and its token usage.

## Investigating a real change

The `/investigate-perf` skill (`.agents/skills/investigate-perf/SKILL.md`) has a coding assistant
investigate a PR or two refs. It builds both versions, reads the diff, and runs experiments through
an interactive campaign that stays up between commands:

```sh
scripts/perf-seed build --label base-abc123 --ref <baseline-sha>    # any git ref, built in a worktree
scripts/perf-seed build --label cand-def456 --ref <candidate-sha>
scripts/perf-explore start --target sampling --baseline base-abc123 --candidate cand-def456 --campaign pr-1234
scripts/perf-explore measure --campaign pr-1234 --spec '{"rules": 8}' --hypothesis "cost grows with rules"
scripts/perf-explore investigate --campaign pr-1234 --spec '{"rules": 8}' --hypothesis "..."
scripts/perf-explore status --campaign pr-1234
scripts/perf-explore stop --campaign pr-1234 --summary "..."   # removes the container, writes report.md
```

`--ref` builds check the commit out under `.perf-explorer/refs/<sha>` and keep it, so rebuilding the
same commit reuses its cache; the first build of a commit compiles every native extension. Remove
those checkouts with `git worktree remove` when they are no longer needed.
`scripts/perf-explore report --campaign <name>` renders `report.md` for any campaign.

## Replaying and reproducing campaigns

```sh
scripts/perf-explore replay --campaign <name>       # exact re-run from recordings; exits 1 if it diverges
scripts/perf-explore reproduce --campaign <name>    # re-confirm finding 0 on fresh measurements
```

`replay` re-runs a campaign's strategy (random, heuristic or agent) with every measurement served
from the recorded raw result files and every agent turn from `agent_turns.jsonl`, so nothing is
measured and no model is called. Verdicts are recomputed from the raw data, so a replay is also a
way to re-score old campaigns after changing the oracle. It writes `<name>-replay` and compares it
with the original step by step; interactive campaigns are re-scored step by step. The output is
deterministic: timings and model responses are the only nondeterministic inputs, and both are
replayed.

`reproduce` checks that both wheels are still the exact builds the campaign measured (by SHA-256),
then re-confirms the finding in a fresh session with new worker-order and layout seeds and appends
the outcome to the campaign's `reproductions.jsonl`. Use it to re-check a finding from a report.

## Seeded regressions

`scripts/perf-seed build` patches one tracer file in place, builds a wheel inside the benchmark
image, and always restores the file. Every build recompiles the extensions a compiled seed touches
and pins Cython (`--constraint`), because an extension compiled earlier with a different Cython
differed by about 94 KB from the same source compiled fresh. Each wheel's markers are verified:
by byte search for Python seeds, and by importing the wheel for compiled seeds, since Cython can
store string constants compressed. `--against <label>` fails the build if the wheel differs from
that label's wheel in anything other than the seed's own files.

```sh
scripts/perf-seed list
scripts/perf-seed diff sampling-glob-slowpath --n 100   # preview the patch, changes nothing
scripts/perf-seed compare base dev-cache-n32            # list differing wheel members
```

Calibration seeds add a constant cost to every call and measure detection power. Workload-dependent
seeds cost something only in part of the workload space, through code that default workloads never
run, and carry an approximate trigger predicate for scoring findings:

| seed | change | fires when |
|---|---|---|
| `sampling-cache-shrink` | `SamplingRule.name_match` cache 256 → n entries | between n and 256 distinct keys visited per call, rules without tags |
| `sampling-glob-slowpath` | extra work in `GlobMatcher.match`'s `*` branch | glob patterns and more than 256 distinct values per call |
| `sampling-tag-scan` | `tags_match` walks every span tag | rules that require tags; grows with span tags |
| `encoder-long-string` | extra work per v0.4 meta value over 64 chars | v0.4 with tags; much stronger for long values |
| `encoder-v05-table-miss` | extra work per v0.5 string-table insertion | v0.5; grows with distinct strings |

These are a development set. Held-out regressions for evaluating the explorer should live outside
this repository, chosen by someone other than whoever tunes the agent.

## Measurement

A campaign starts one long-lived container (`session.py`) with the baseline and candidate wheels
installed in separate virtualenvs, then runs each workload through `driver.py`:

- Worker processes for the two sides alternate in pairs, with a seeded coin for which goes first.
  Running all baseline workers before all candidate workers let drift between the two halves of a
  run cause false alarms.
- The two virtualenvs have equal-length paths, and each worker gets random environment padding.
  The same wheel ran 1-3% faster from one install path than another, a process-layout effect;
  randomizing layout per worker turns that bias into noise the oracle accounts for.
- Both sides use the same loop count, the smaller of the two sides' calibrations, so a large
  regression doesn't make the measurement slower.
- An experiment costs about 15-25 s, against about 55 s through `scripts/run-benchmarks`.

Rebuilding a module with no behavior change also shifts unrelated workloads by a few percent
(code layout), which the per-worker randomization cannot remove. `perf-explore run` therefore
counts only slowdowns of at least `--min-effect` (default 5%) as regressions.

## Workload specs

`workloads.py` defines a bounded, seeded schema per target: 13 fields for sampling (rules, pattern
kind, population cardinality, tags, stream length, access pattern, ...) and 14 for encoding
(trace shape, tag count and length, string pools, links, encoding version, ...). Validation rejects
specs that would be too large or impossible to generate, and resets fields that have no effect in a
given spec (for example `zipf_s` unless access is `zipf`), so equivalent workloads share a spec id.
Print the schema with `scripts/perf-explore schema --target sampling`.

## Campaigns and strategies

Every strategy spends one measurement budget through the same steps (`campaign.py`):

1. **measure** a proposed spec;
2. on a regression verdict, **confirm** it with fresh repeats (most must be regressions, all slower);
3. **minimize** it by resetting fields to their defaults while the regression persists;
4. **re-confirm** the minimized spec and record the finding.

Strategies differ only in how they choose the next spec:

- `random`: independent draws from the whole spec space (log scale for wide ranges).
- `heuristic`: the defaults, then each field's extremes one at a time, then pairs of the extremes
  with the largest effects.
- `agent`: a Claude model (`claude-opus-5-5` by default) in a manual tool loop that can read the
  target's tracer source, read the schema, run experiments and call investigate. It cannot read the
  seed registry or this tooling.

## Agent

The agent uses the Anthropic SDK's standard credential resolution (`ANTHROPIC_API_KEY`,
`ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`, or an `ant auth login` profile). Extra request headers
some gateways require go in `--api-header KEY=VALUE` or `PERF_EXPLORER_API_HEADERS`. Requests use
adaptive thinking, an explicit `--effort` (default `high`), prompt caching and server-side
fallback (`--no-fallbacks` turns that off). The harness owns the budget, the stopping rules and the
ledger, and logs token usage and an estimated cost per campaign.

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

Scaling the candidate side of those same runs to imitate slowdowns, the oracle caught +1% on sampling in 8 of 10 runs and +2% in 10 of 10. For encoder it caught +2% in 5 of 10 and +5% in 10 of 10. These detection numbers are synthetic. Calibrate them with real seeded regressions on the machine you're using.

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
