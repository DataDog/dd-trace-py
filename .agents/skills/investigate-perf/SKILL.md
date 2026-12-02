---
name: investigate-perf
description: >
  Measure what the tracer costs on realistic request workloads (time per request split into span
  work and encoding, memory, and bytes by span kind and tag), for one build or a baseline and a
  candidate. Use when asked what the tracer or a span kind costs, which spans or tags produce the
  most data, or whether a PR, branch or commit makes requests slower or traces bigger. Invoked as
  /investigate-perf [<ref> [<candidate ref>]] [workload...].
allowed-tools:
  - Bash
  - Read
  - Grep
  - Glob
---

# Measure tracer costs

The tool is `scripts/perf-explore costs` (documented in `scripts/perf_explorer/README.md`). It
builds what it needs, runs ten realistic request workloads through the real Flask, sqlite3 and redis
integrations, and writes a report.

## 1. Run it

```bash
scripts/perf-explore costs                         # the newest release tag
scripts/perf-explore costs <ref>                   # one build
scripts/perf-explore costs <baseline> <candidate>  # side by side
scripts/perf-explore costs <ref> --workload n-plus-one --workload long-sql
```

Refs are branches, tags, SHAs, PRs as `#<number>`, or existing wheel labels. For a PR, compare it
with its merge base: `git merge-base origin/main <pr-head>` gives the baseline.
`scripts/perf-explore workloads` lists the workloads.

A full run takes about 10 minutes for one build and 20 for two, plus several minutes per missing
build. Run it in the background and tell the user while it runs. Do not run other heavy work at the
same time: it adds noise. Use `--agent` only when the user asks for bytes forwarded through a
Datadog Agent; it sends a few thousand spans, tagged `env:perf-explorer`, to the organization of the
API key in `~/.env`.

For a change, read the diff first (`git diff <base> <candidate> -- ddtrace/ src/`) and say up front
if it touches code none of the workloads run (the workloads cover the flask, sqlite3 and redis
integrations, span creation and tagging, sampling rules, trace processors and encoding).

## 2. Read the report

The command prints one line per workload; the full report is the `Report:` path. Per request:

- tracer time (traced minus untraced, 95% interval), split into span work and encoding;
- memory held by the request's spans until flush;
- decoded bytes (each span encoded alone) and wire bytes (one batched v0.5 payload, which stores
  repeated strings once);
- per workload, bytes by span kind and the largest tags;
- with two builds, traced time candidate against baseline (slower when at least 5%, p < 0.05 and an
  interval above zero) and wire bytes (exact).

## 3. Report to the user

1. The answer to their question, with the numbers that support it (for example the span kind or tag
   with the most bytes, or the workloads that got slower and by how much, with intervals).
2. Where the cost comes from: span work or encoding, and which span kinds or tags.
3. Caveats: one machine, one build each, in-process database and cache (so the tracer's share of a
   request is larger than in production), and any changed code no workload runs.
4. The path to the report.

Do not edit tracer code as part of a measurement.
