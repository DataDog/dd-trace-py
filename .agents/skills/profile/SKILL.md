---
name: profile
description: >
  Profile dd-trace-py code with Austin to find where time or memory goes,
  and produce shareable HTML reports and before/after diffs. Use when the user
  asks to profile or a benchmark regression needs explaining; offer it for
  changes to hot paths (spans, context propagation, integration wrappers,
  encoders, writers), startup, periodic threads, locks or memory growth.
allowed-tools:
  - Bash
  - Read
  - Grep
  - Glob
---

# Profile with Austin

Austin is a sampling profiler for CPython. It needs no instrumentation and
barely affects the target. The workflow is: write a script that exercises the
code under study, run it under Austin in the testrunner container, then
investigate the profile on the host until it explains where the cost is and
what could be done about it.

## When to use

If a change touches code that runs per request or per span, startup, or a
path where a benchmark moved and the reason is unclear, offer a profiling pass
in one line rather than running it unasked. If the user asks for it, go ahead.
Benchmarks (`run-benchmarks`) say *whether* performance changed. A profile
says *where* the cost is and *why*.

## 1. Prepare the environment

Pick an environment that has what the workload imports, and make sure it is
current. `scripts/run-tests` has no build-only mode, so give it a selection
that matches no tests:

```bash
scripts/run-tests --list <changed-files>
scripts/run-tests --venv <hash> -- -k __build_only__
```

The environment is ready once the output shows "Test environment synchronized
successfully" or "Reusing current test environment". pytest then exits with
code 5 (no tests collected), which `scripts/run-tests` reports as a failure;
that is expected here.

Add `-r` after changing native sources. The environment is an editable install
of the checkout, so Python changes are live without rebuilding.

Native extensions in these environments are built with `DD_FAST_BUILD=1`
(set by `docker-compose.base.yml`), which compiles some of them at `-O0`.
Python-level costs are representative; time inside native code is not. If
native timings matter, say so, and ask the user how they want an optimized
build produced before drawing conclusions.

## 2. Write the workload

The workload decides what the profile can tell you. Put it under
`profile-artifacts/` (gitignored, and visible in the container as
`/home/bits/project/profile-artifacts/`). Host paths outside the checkout,
like `/tmp`, are not visible in the container.

- Exercise the code under study in a loop that runs for a few seconds, so it
  gets thousands of samples at `-i 1ms`. Keep unrelated work out of the loop.
- Put the loop in a dedicated function (`workload()` below), so the analysis
  can select it by frame. The module frame is not enough: `<module>` is also
  on the stack while `import ddtrace.auto` bootstraps the tracer.
- Start with `import ddtrace.auto` on line 1 when the scenario involves
  auto-instrumentation, the only supported setup.
- Read knobs from environment variables (payload size, number of tags,
  integration on/off) rather than writing one script per variant.
- The container has no agent. The writer fails to send (logged as dropped
  traces), and `Tracer.shutdown` can wait seconds at exit. That is fine as
  long as the analysis isolates the workload (step 4). If writer or flush
  behavior is what you are studying, point `DD_TRACE_AGENT_URL` at a reachable
  agent instead.

```python
import ddtrace.auto  # noqa: F401

import os

from ddtrace.trace import tracer


EXTRA_TAGS = int(os.environ.get("EXTRA_TAGS", "0"))


def workload():
    for _ in range(100_000):
        with tracer.trace("root", service="svc") as root:
            for i in range(EXTRA_TAGS):
                root.set_tag(f"extra{i}", i)
            with tracer.trace("child"):
                pass


workload()
```

## 3. Run Austin in the container

```bash
.agents/skills/profile/austin-docker --venv <hash> --name <name> [--env KEY=VALUE]... [AUSTIN_OPTION]... -- python profile-artifacts/workload.py
```

The helper installs `austin-dist>=4.1` from PyPI into a throwaway venv in the
container, puts the test environment on `PATH`, and writes
`profile-artifacts/<name>.mojo` (or `<name>-1.mojo` ... with `--runs N`).
Use a new name for each experiment.

| Option | Use |
|--------|-----|
| `-i 1ms` | Sampling interval; 1ms keeps files small, the default is 100us |
| `-c` | CPU time instead of wall time |
| `-f` | Full metrics: wall time, CPU flag and memory deltas in one run |
| `-m` | Memory deltas (RSS between samples), for allocation-heavy code |
| `-g` | Mark samples taken while the GC was collecting |
| `-n` | Native stacks interleaved with Python frames; use `-i 1ms` or more, it suspends threads |
| `-C` | Follow child processes (pytest-xdist, multiprocessing, gunicorn workers) |
| `-x 30` | Stop after N seconds |

asyncio task data is collected automatically on Python 3.14+, except in native
mode. To profile a test, run pytest under Austin inside the helper
(`-- python -m pytest -p no:randomly tests/...`), and drop `-n auto` or add `-C`.

Austin needs `CAP_SYS_PTRACE`. The testrunner service already has it; any
other container needs `--cap-add SYS_PTRACE`.

## 4. Investigate

### Isolate the workload first

A wall-time profile covers every thread for the whole process lifetime:
imports and bootstrap, the workload, shutdown, and ddtrace's background
threads (writer, telemetry, periodic services), which spend most of their
time idle. A hot-spot list over all of it is misleading. In a profile of the
span loop above, the loop was only 13% of the main thread: 66% was
`Tracer._atexit` waiting to flush to the missing agent, and 11% was imports.
Before reading hot spots:

1. Look at the summary (threads and their totals) and a coarse tree
   (`tree(min_pct=5, max_depth=6)`) to see the phases.
2. Narrow the samples to the phase you care about with a frame that only
   that phase has on the stack (`contains="workload.py:workload"`), plus the
   workload thread. Idle filtering (`idle=False`, `-c`) helps with background
   threads, but it does not catch every wait: the shutdown flush above is
   reported as non-idle, so do not rely on it to isolate a phase.
3. Look at background threads separately when they are the subject, e.g. the
   writer's flush cost.

### Look for optimization opportunities

- `top` by own time: code that is expensive in itself (tight loops,
  allocations, repeated lookups). `<self>` in `callees` is the same thing for a
  single function.
- `top` by total time and `tree`: expensive paths. Follow the heaviest chain
  down until the cost spreads out.
- `callers`: whether a hot function is called from a path that could avoid it
  (caching, hoisting out of the loop, skipping when disabled).
- `lines`: which statements inside a hot function carry the cost.
- `-m`/`-f` runs: allocation churn per operation; `-g` runs: GC pressure.

Link each finding to the source, read the code, and propose concrete changes
with the share of the workload they could save. Check expectations against the
profile: if something you expected to be cheap is not, that is a finding too.

### Choose an analysis tool

**VS Code MCP tools** (`mcp__austin__*`), when available and the user is in
the loop. They drive the flame graph the user sees.

1. `load_profile` with the absolute host path, then `get_metadata` to confirm.
2. `get_top`, then `get_call_stacks` with a `threshold` (e.g. 0.5) to prune.
3. `get_gc_data` (needs `-g`), `get_task_traces` (asyncio, 3.14+).
4. `search_flamegraph` / `focus_flamegraph` (with a `nodeId`) to show findings.

The MCP tools cannot filter by phase or thread, so use them to present
findings and do the narrowing with the query API. If the tools are missing,
the user can enable them with **Austin: Generate .mcp.json** in VS Code.

**austin.query** from `austin-python>=2.8`, which also provides the
`mojo2html` report used below. It needs Python 3.11 or newer, so check
`python3 --version` and name a newer interpreter if needed. Always install it
in a throwaway venv, never a global Python. `python -m venv` keeps the
interpreter of an existing venv, so recreate the venv if it was made with an
older Python:

```bash
python3.13 -m venv /tmp/austin-python-venv   # any Python >= 3.11
/tmp/austin-python-venv/bin/pip install -q 'austin-python>=2.8'
```

The `austin-query` CLI is fine for a quick single question:

```bash
Q="/tmp/austin-python-venv/bin/austin-query profile-artifacts/<name>.mojo"
$Q summary
$Q top -n 20 --thread MainThread --no-idle --contains 'workload.py:workload'
$Q callers Span.set_tag
```

Each call reloads the profile, and the output is text tables (or `--json`).
For an investigation, prefer a script over the Python API: the profile loads
once, filtered views can be reused and composed, `where=` takes any predicate
over samples, results are typed objects you can aggregate (e.g. by ddtrace
subpackage), and the output can be joined with other data such as
`git diff --name-only`. Run it with `/tmp/austin-python-venv/bin/python -I`.

```python
from austin.query import ProfileQuery

q = ProfileQuery.from_file("profile-artifacts/<name>.mojo")
print(q.summary())
print(q.tree(min_pct=5, max_depth=6))

loop = q.filter(thread="MainThread", idle=False, contains="workload.py:workload")
print(loop.top(15))                       # own time
print(loop.top(15, by="total"))           # paths
print(loop.callees("Tracer.start_span"))  # where its time goes
print(loop.lines("Span.set_tag"))         # which statements

# Typed results compose with plain Python, e.g. cost per ddtrace subpackage.
by_package = {}
for e in loop.top(None):
    path = e.location.filename
    if "/ddtrace/" in path:
        package = path.split("/ddtrace/", 1)[1].rsplit("/", 1)[0]
        by_package[package] = by_package.get(package, 0) + e.own_pct
```

Selectors are `function`, `file:function`, `file:function:line` (file matches
a path suffix), `re:<pattern>`, or a predicate over frames. `find(selector)`
shows what a selector matches. Results render as text when printed and convert
with `to_dict()`. Filters: `pid`, `thread`, `iid`, `idle`, `gc`, `contains`,
`task`, `where`. Python 3.14+ profiles also support `tasks()` and
`task_stacks(task)`. The source in `austin/query.py` of the installed package
has the full API.

### Container paths

Frames carry container paths (`/home/bits/project/...`). The query API
shortens them relative to the recorded cwd and venv, and selectors match
path suffixes, so they work unchanged. The VS Code extension cannot open those
sources. For click-through navigation, convert to collapsed stacks and rewrite
the prefix. This drops MOJO-only details such as column positions, so keep the
`.mojo` for analysis:

```bash
/tmp/austin-python-venv/bin/mojo2austin profile-artifacts/<name>.mojo /dev/stdout \
  | sed "s|/home/bits/project/|$PWD/|g" > profile-artifacts/<name>.austin
```

## Share an HTML report

`mojo2html` turns a profile into one self-contained HTML file: a flame graph,
a top view, a timeline with thread and time-range selection, the GC share
(with `-g`), and the task trace for asyncio on Python 3.14+. It loads nothing
from the network, so reviewers can open it from a PR or a CI artifact without
installing Austin. Offer one when the findings go on a PR or to another team.

```bash
/tmp/austin-python-venv/bin/mojo2html profile-artifacts/<name>.mojo \
  profile-artifacts/<name>.html -t "<what was profiled, and the knobs>"
```

- The report covers the whole process. Viewers can select threads and a time
  range, not a frame, so say in the accompanying text which thread and phase
  hold the workload, and quote the numbers from your filtered analysis.
- `-p` folds stacks seen in fewer than this percentage of samples (default
  0.01) and `-b` sets the timeline resolution (default 400). Raise `-p` or
  lower `-b` if the file is too large to share. `-` reads the profile from
  standard input.
- The report contains every file path and function name in the profile.
  Container profiles carry `/home/bits/project/...` paths; a profile taken on
  the host carries host paths, including the home directory. Check before
  sharing outside the team, and never profile a workload that handles secrets.
- GitHub does not accept `.html` attachments in comments. Zip the file, or
  publish it as a CI job artifact.

## Optional: compare before and after

When the user wants to know whether a change moved the profile, suggest a
comparison; it is an addition to the investigation, not a replacement. One
profile per side cannot separate a change from sampling noise, so collect
several runs of the same workload per side, then use `compare.py`, which
projects each run onto its heaviest functions and applies the two-sample
Hotelling T^2 test from [pyrometry](https://github.com/P403n1x87/pyrometry):

```bash
.agents/skills/profile/austin-docker --venv <hash> --name base --runs 8 -i 1ms -- python profile-artifacts/workload.py
# apply the change (or flip a workload knob with --env)
.agents/skills/profile/austin-docker --venv <hash> --name cand --runs 8 -i 1ms -- python profile-artifacts/workload.py
/tmp/austin-python-venv/bin/pip install -q 'pyrometry>=0.0.3'
/tmp/austin-python-venv/bin/python -I .agents/skills/profile/compare.py \
  --baseline profile-artifacts/base-*.mojo --candidate profile-artifacts/cand-*.mojo \
  --focus "workload.py:workload" --thread MainThread
```

It reports total time and the share with ddtrace on the stack (Student's
t-test, the one-value case of the same test), the overall test result, and the functions that significantly
appeared, disappeared, grew or shrank. The test compares fewer functions than
there are runs (`-k`, capped at runs - 2), so more runs allow a wider view.
The per-function flags are simultaneous intervals and therefore conservative:
a large unflagged delta means the runs could not show it, not that nothing
changed. Collect more runs, or narrow `--focus`, before dismissing it.
Values are absolute, so both sides must run the same script doing the same
amount of work. Use `run-benchmarks` to put a number on the end-to-end effect.

### Diff report

`mojo2html --base` adds a diff view to the candidate's report: the difference
of the two flame graphs, split into the stacks that appeared, grew, disappeared
and shrank. Frames are matched by file and function name, so code that only
moved still matches, and threads are merged. Both sides must use the same
mode (the same `-c`, `-m` or `-f` flags).

The diff shows *where* the profiles differ, not *whether* the difference is
real: it has no significance test. Sum the runs of each side to average out
sampling noise, with the same number of runs on both sides, and diff the sums:

```bash
A=/tmp/austin-python-venv/bin
for side in base cand; do
  for f in profile-artifacts/$side-*.mojo; do $A/mojo2austin "$f" /dev/stdout; done \
    > profile-artifacts/$side-all.austin
done
$A/mojo2html profile-artifacts/cand-all.austin profile-artifacts/diff.html \
  --base profile-artifacts/base-all.austin -t "<change>: candidate vs baseline"
```

The diff covers the whole process, so noisy phases outside the workload (the
shutdown flush to the missing agent, for example) show up as grown or shrunk
stacks unrelated to the change. Read the stacks under the workload frame, and
let `compare.py` decide which differences are significant: the report is
evidence for where a significant change sits, not a substitute for the test.

## Reporting

State the environment hash, Python version, Austin options, workload and its
knobs, and the sample count of the phase analyzed. When the results go on a PR,
attach the HTML report, and the diff report for a comparison. Report costs as a share of
that phase with the call path that leads to them, name the opportunities with
an estimate of what each could save, and flag numbers that come from `-O0`
native code.
