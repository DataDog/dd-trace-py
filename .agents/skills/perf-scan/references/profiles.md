# Production profiles for ranking

How to turn a profile source into ranked optimization targets. The recipe
is the same for every source; only the query step and the claims change.

## The recipe

Given a profile source:

1. **Query for per-frame self time.** Filter frames to `ddtrace/` paths.
2. **Rank by self time.** A frame over 0.5% self is worth a look; over 5%
   is a top target. The tracer's share is the sum of self time over its
   frames. A fix whose ceiling is under about 0.1% of a service's CPU is
   hygiene: log it, do not PR it.
3. **Check the hot frames against the findings.** A finding whose frame is
   hot goes first. A finding invisible in profiles goes last.
4. **Label the claim before quoting the number.** Each source below says
   what its numbers mean. Never quote one source's number as another's.

## How to read the numbers

- **Rank on self, never on total.** Self is where time is spent; total
  (cumulative) is where time passes through. Ancestry is not cost: the
  profiler's thread hook shows ~88% cumulative and ~0 self, because it
  hooks thread creation and everything runs beneath it.
- **Never sum percents over truncated stacks.** Truncation merges parents
  and children and sums run past 100.
- **Watch the units.** Datadog stack values are ms/min while `totalValue`
  is s/min. Convert before dividing, or use server-computed percents.
- **Self time includes native callees.** The sampler sees Python frames
  only, so time in a C or Cython call is billed to the calling Python
  frame. A hot wrapper (`return orig(*args)` with a native `orig`) can be
  mostly the callee's work. Before treating a frame as a target, ask what
  of it is the frame's own bytecode.
- **Small samples are noise.** Fleet queries aggregate about 100 profiles;
  a nearly idle service gives meaningless shares.
- **Self ~0 with huge total means infrastructure, not a target.**

## The sources

**Datadog production org (our services).** Query via the Datadog MCP
`execute_code` and `getProfilingCallGraph`: `filter.query: "family:python"`
or `service:<name> family:python`, `frameFilter: "*ddtrace*"`,
`limitTopNodes: 1000`, `percentCutoff: 0`, 24h window. Profile types:
`cpu-time`, `alloc-size`, `lock-hold-time`. Claims: where our services pay
for the tracer today, and a prior for customer hotspots. Limits: a
100-profile sample, internal services with IAST on and a dogfooding build.
Raw API-key auth to these endpoints is gated; the MCP identity passes.

**Customer profiles.** No direct access today. When a route exists,
the same recipe claims priorities for the customer fleet. Expect a
different mix: more WSGI/Django/Flask, less IAST. Do not use internal
numbers as the customer ranking.

**Speedlab full-host profiles.** Profiles from benchmark scenarios on the
full host profiler. Claims: true overhead against a no-tracer baseline,
and fix verification: fix the tracer, rerun the scenario, the frame's
share should drop. Limits: synthetic scenarios; a frame hot there but
cold in production is a scenario artifact. Full-host profiles include
everything on the host, so attribute carefully.

**Austin profiles (the repo's `profile` skill).** Local files from a
workload you write, on your own checkout. Parse with `austin-query` or
pprof tooling, then apply the recipe. Claims: whether your fix moves a
frame on your branch, before anything ships. This is the before/after
loop for a fix in progress. Limits: the workload is synthetic, and
sub-microsecond per-call costs hide in sampling; small mechanisms go to
`create-benchmarks` instead.

## Using it in a scan

In Step 7, when a profile source is available, rank findings by their
frame's self share in the most production-like source at hand. A finding
invisible in profiles goes last, after every finding that shows a
measurable share.
