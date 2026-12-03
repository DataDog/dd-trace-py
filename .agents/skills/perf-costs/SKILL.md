---
name: perf-costs
description: >
  Measure what the tracer costs in one build on eight realistic request workloads: tracer time per
  request split into span work and encoding, memory, and bytes by span kind and tag. Use when asked
  what the tracer, a span kind or a tag costs, which spans or tags produce the most data, or where a
  request's tracing time goes. For whether one build is slower or bigger than another, use
  perf-compare; for which functions the time is spent in, use profile. Invoked as
  /perf-costs [<ref>] [workload...].
allowed-tools:
  - Bash
  - Read
  - Grep
  - Glob
---

# Measure what the tracer costs

`scripts/perf-explore costs [<ref>] [--workload <name>]...` runs the workloads on one build and
writes a report. `scripts/perf_explorer/README.md` covers refs, workloads, run times and output;
pass each workload name after the ref as `--workload <name>`. Run it in the background, tell the
user while it runs, and run nothing else heavy alongside it.

Use `--agent` only when the user asks for bytes forwarded through a Datadog Agent or ingested by
Datadog: it sends a few thousand spans per workload to the organization of the API key in `~/.env`,
waits 5 to 15 minutes more for usage metrics, and adds an `ingested, B/span` column (README, "Bytes
forwarded by a Datadog Agent").

## Read the report

`report.md` (the `Report:` path) opens with:

- **Cost per span**: spans per request, tracer time per span with its 95% interval, split into span
  work and encoding, memory per span, and span size and wire bytes per span. Time and memory are the
  workload's totals divided by its spans, so they average over its span kinds.
- **Tags per span kind**: each workload's largest span kinds, their size by field and their largest
  tags (share of spans, bytes per span, value length). These are exact.

Then the same costs per request, with the app's own time for scale, and bytes by span kind.

## Report to the user

1. The **Cost per span** table, then the **Tags per span kind** tables, copied from `report.md` as
   they are, for the workloads asked about (all of them if none were named).
2. At most three one-line findings, each stating a number from the tables, for example
   "`sqlite.query` with 2,000-character SQL: 2,335 B/span, 2,030 of them the resource".
3. One line of caveats: one machine, one build, in-process database and cache.
4. The report path.

Answer follow-up questions from `report.md` and `costs.json` rather than by re-running. Do not edit
tracer code as part of a measurement.
