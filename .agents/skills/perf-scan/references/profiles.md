# Production profiles for ranking

How to query production profiles, what to look for, and how to read the
numbers, verified 2026-12-05 on the Datadog HQ org.

## How to query

Access goes through the Datadog MCP `execute_code`. The unstable
profiling endpoints reject API/APP-key auth for raw scripts; the MCP
identity passes.

Use `getProfilingCallGraph` for ranking: it returns per-frame
`selfPercentOfTotal` and `totalPercentOfTotal`, computed server-side.
Use `getProfilingFlamegraph` only for stack context.

Query shape, per profile type (`cpu-time`, `alloc-size`, `lock-hold-time`):

```javascript
import { client, v2 } from "@datadog/datadog-api-client";
const api = new v2.ProfilingApi(client.createConfiguration());
const res = await api.getProfilingCallGraph({
  body: {
    profileType: "cpu-time",
    filter: { query: "family:python", from: dd.time.hoursAgo(24), to: dd.time.now() },
    frameFilter: "*ddtrace*",   // glob; keeps tracer frames
    limitTopNodes: 1000,
    percentCutoff: 0,
  },
});
// nodes: res.sortedNodes, each with frame.FILE, frame.FUNCTION,
// selfPercentOfTotal, totalPercentOfTotal
```

Scope the query with `service:<name> family:python` for one service, or
`family:python` for the fleet.

## What to look for

Rank by `selfPercentOfTotal`. A frame over 0.5% self is worth a look; over
5% is a top target. The tracer's fleet share is the sum of
`selfPercentOfTotal` over nodes whose `FILE` contains `/ddtrace/`.

## How to interpret

- **Rank on self, never on total.** Self is where time is spent; total
  (cumulative) is where time passes through. Cumulative ancestry is not
  cost: the profiler's thread hook shows ~88% cumulative and ~0 self,
  because it hooks thread creation and everything runs beneath it.
- **Never sum `percentOfTotal` over truncated stacks.** Truncation merges
  parents and children and sums run past 100. Use the call graph for
  shares; the flamegraph's stack percents double-count when cut.
- **Units lie.** Stack values are ms/min while `totalValue` is s/min.
  Convert before dividing, or use the server-computed percents.
- **Fleet queries sample.** `numberOfProfiles` is about 100; shares are of
  a sample, not the fleet. Treat small differences as noise.
- **Internal services skew AppSec.** They run IAST and a dogfooding
  build, so `appsec` frames read higher than on customer fleets.
- **Self ~0 with huge total means infrastructure, not a target.**

## Using it in a scan

In Step 7, when the Datadog MCP is available, rank findings by production
share: query the fleet call graph and order findings by their frame's
`selfPercentOfTotal`. A finding that is invisible in profiles goes last,
after every finding that shows a measurable share.
