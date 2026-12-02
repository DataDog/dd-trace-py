# Remedies

Where a finding from `checks/` points for its fix. A remedy routes a finding
you already have. It is not a new trigger. Do not raise a finding that you
would not raise without it. The posture in [posture.md](posture.md) does not
change.

Cite only what exists. Before you name a helper, confirm that it is in the
tree with `grep`. The paths below were current when this file was written.

## Python fix toolkit

| Remedy | Use it for | Where it lives | Ledger |
|---|---|---|---|
| Module-level constant | A literal, tuple, set, or version comparison built per call | the module that uses it | #17473, #14323 |
| Module-level compiled regex | A regex used on a hot path, after its shape is fixed | `re.compile(...)` at module level | #22215, #22200 part 2 |
| `frozenset` membership | A fixed key list checked per call | module-level `frozenset(...)` | #17473, #20367 (`_SPECIAL_TAG_KEYS` in `ddtrace/_trace/span.py`) |
| `str.startswith(tuple)` | Prefix allow and deny lists | built once at patch or import time | #9265, #16922 |
| `functools.lru_cache` | A pure function of a small, repeating input | stdlib; `ddtrace.internal.utils.cache.cached(maxsize)` wraps it | #14459, #11527 |
| `cachedmethod(maxsize)` | A single-argument method memoized per instance | `ddtrace/internal/utils/cache.py` | |
| `callonce` | A no-argument function whose result is fixed for the process | `ddtrace/internal/utils/cache.py` | #17994 (gotcha) |
| Cache on the object | A value derived once per long-lived object | an attribute on that object | #19230 part 3 |
| Read once into a local | A property read two or more times in one call, including native getters | the function itself | #16421 part 3 |
| `__slots__` and slotted forwarding | Per-call wrapper objects, `wrapt.ObjectProxy` on hot paths | the wrapper class | #20368, #15003 |
| f-string or concatenation | `str.format()` or `%` on a hot path | the call site | #14884, #19294 part 2 |
| Early-exit guard or fast path | The common case that needs none of the expensive work | the top of the expensive section, after the probes it needs | #20055, #15677, #20367 |
| Narrow context accessor | A lookup of data set only on the current context | `ExecutionContext.get_item()` (local) vs `find_item()` (walks parents) in `ddtrace/internal/core/__init__.py` | #14404 |
| Suppress-context wrapper | Instrumented getters on a path whose output is discarded | `iast_disabled_taint_sources()` in `ddtrace/appsec/_asm_request_context.py` | #18701 |
| No-op implementation chosen at import | A product that is off | module scope, from the setting | #12363 |
| Lazy import | A heavy module needed only when a feature is on | the enabled branch or the first real use | #9387, #12884, #21726 |
| Lazy instance state | State that most instances never read | a `None` default and a first-use allocation | #19294 part 3, #19211 part 2 |
| Exclusion set at patch time | Targets whose instrumentation yields nothing | built once in `patch()` | #16922, #10179 |
| Bound the container | Per-event state with open cardinality | `maxsize`, a cap, truncation, pruning | #11527, #18330, #15609 part 1, #21794 |
| Batch and defer | Per-event I/O or scrubbing | one pass at span finish, or the writer thread | #9126, #13354, #19230 part 1 |
| Slow work outside the lock | I/O or teardown under a shared lock | publish under the lock, finish outside | #21429, #16657 |
| Coalesce fork restarts | Thread restart cost between back-to-back forks | `ThreadRestartTimer` in `ddtrace/internal/threads.py` | #14163 |
| Native implementation | A decision loop where a profile shows interpreter overhead dominates | Rust in `src/native/`, Cython `.pyx` | #9232, #16868, #21184 part 2 |

## Gotchas

- **Bound every cache.** A cache keyed by filenames, module names, or any
  open set needs a `maxsize` (#11527 uses 1024). An unbounded cache on
  per-request data is a `state-never-shrinks` finding, not a fix.
- **`callonce` caches the exception too.** In #17994 one malformed
  distribution made `get_distributions()` raise. `@callonce` kept that
  exception for the process lifetime, so every later call raised again and
  logged a traceback. Handle errors per item inside the cached function.
- **Do not freeze a setting that remote configuration can change.** Hoist a
  config read to import time only when the value is fixed for the process.
  Config application updates values at runtime (#13933).
- **Cache invalidation follows the environment.** When the cached value
  depends on a session or a directory, drop the cache when that changes
  (#18382 part 1, #19857 part 2).
- **A fast path must keep the same result.** Place it after the probes it
  depends on (#20055). Return exactly what the slow path would return
  (#15677 returns the result it already computed).
- **Lazy state can race.** Build eagerly when a concurrent first reader can
  see the object before it is fully built (#19211 part 2).
- **Lazy imports follow `AGENTS.md`.** A lazy import for startup cost is
  fine. A lazy import that hides a circular import or a layering violation is
  not.
- **Background work follows `AGENTS.md`.** Use `periodic.PeriodicService`,
  `threads.Thread`, or `periodic.Timer`. Do not suggest `threading.Thread`,
  `threading.Timer`, or an executor. Register fork hooks with
  `ddtrace.internal.forksafe`.
- **A native move needs a benchmark.** `AGENTS.md` requires benchmarks for
  native runtime changes. Name the scenario from
  [hotness.md](hotness.md#hot-path-map) that should show the win.

## Verify with

Each finding ends with a way to confirm it:

- `run-benchmarks` for a number: pick the scenario from the hot-path map,
  and confirm it with `scripts/run-benchmarks --list <changed-files>`.
- `profile` for the cause: a workload that exercises the path, run under
  Austin.
- A timing test on a long input for regex findings (#22215, #22200).
- `python -X importtime -c "import ddtrace"` for import-time findings, with
  the `startup` scenario for the end-to-end number.
