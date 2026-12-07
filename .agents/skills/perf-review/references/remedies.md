# Remedies

Where a finding from `checks/` points for its fix. A remedy routes a finding
you already have; it is never a new trigger. Do not raise a finding you
would not raise without it. The posture in [posture.md](posture.md) does not
change.

Cite only what exists. Before you name a helper, confirm it is in the tree
with `grep`. The paths below were current when this file was written.

| Remedy | Check ID | Where it lives | Landed | Watch for |

Route by fix substrate. A Python edit goes to the fix loop. A native
change (Rust, C++, Cython) or a packaging change is a different blast
radius: report it with the mechanism and a proposed owner instead of
hill-climbing it.
|---|---|---|---|---|
| Module-level constant | `recompute` | the module that uses it | #17473 | Moves the cost to import time; say so. |
| Module-level compiled regex | `regex-backtracking`, `recompute` | `re.compile(...)` at module level | #22215 | Compile moves to startup; the fix must anchor the pattern first. |
| `frozenset` membership | `recompute`, `revalidation` | module-level `frozenset(...)` | #17473, #20367 | none |
| `str.startswith(tuple)` | `recompute` | built once at import or patch time | #9265, #16922 | Build once, never per call. |
| `lru_cache` / `cached(maxsize)` | `recompute`, `revalidation` | stdlib; `ddtrace/internal/utils/cache.py` wraps it | #14459, #11527 | Bound every cache. An unbounded cache on open keys is a `state-never-shrinks` finding, not a fix. |
| `cachedmethod(maxsize)` | `recompute` | `ddtrace/internal/utils/cache.py` | | Bound it; memoizes per instance. |
| `callonce` | `recompute` | `ddtrace/internal/utils/cache.py` | #17994 | It caches the exception too. Handle errors per item inside the cached function. |
| Cache on the object | `recompute` | an attribute on the object | #19230 part 3 | Invalidate when the environment the value depends on changes (#18382 part 1). |
| Read once into a local | `recompute`, `wide-scope-lookup` | the function itself | #16421 part 3 | none |
| `__slots__`, slotted forwarding | `interpreter-bound` | the wrapper class | #20368, #15003 | none |
| f-string or concatenation | `interpreter-bound` | the call site | #14884, #19294 part 2 | none |
| Early-exit guard or fast path | `no-early-exit` | the top of the expensive section, after the probes it needs | #20055, #15677 | It must return exactly what the slow path returns. #20055's first attempt put the guard before its probes and broke all 9 CI shards. |
| Narrow context accessor | `wide-scope-lookup` | `ExecutionContext.get_item()` (local) vs `find_item()` (walks parents) in `ddtrace/internal/core/__init__.py` | #14404 | `get_item` only when the data is set on the current context; a parent scope needs the walk. |
| Suppress-context wrapper | `instrument-everything`, `output-discarded` | `iast_disabled_taint_sources()` in `ddtrace/appsec/_asm_request_context.py` | #18701 | Restore the context on exit, or the rest of the request loses tracking. |
| No-op implementation at import | `eager-work` | module scope, from the setting | #12363 | Do not freeze a value that remote configuration can change (#13933). |
| Lazy import | `eager-work` | the enabled branch or the first real use | #9387, #21726 | Fine for startup cost. Not fine to hide a circular import or a layering violation (`AGENTS.md`). |
| Lazy instance state | `eager-work` | a `None` default and first-use allocation | #19294 part 3, #19211 part 2 | Races: a concurrent first reader can see the object half-built. Build eagerly then. |
| Exclusion set at patch time | `instrument-everything` | built once in `patch()` | #16922, #10179 | none |
| Bound the container | `state-never-shrinks` | `maxsize`, a cap, truncation, pruning | #11527, #21794 | none |
| Batch and defer | `blocking-hot-thread` | one pass at span finish, or the writer thread | #13354, #19230 part 1 | none |
| Slow work outside the lock | `blocking-hot-thread` | publish under the lock, finish outside | #21429, #16657 | none |
| Coalesce fork restarts | `thread-fork-churn` | `ThreadRestartTimer` in `ddtrace/internal/threads.py` | #14163 | Restarting threads after a fork is by design. The fix is coalescing, not removing. |
| Native implementation | `interpreter-bound` | Rust in `src/native/`, Cython `.pyx` | #9232, #16868 | Only when a profile shows the interpreter dominates. Never as a guess. |
