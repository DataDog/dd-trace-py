# Patching scope

Check ID: `instrument-everything`. Usually SEV-2.

Load this file when the diff touches patching, wrapping, import hooks, IAST
AST patching, or profiler collectors that wrap objects. Instrumentation pays
a cost on every call of the wrapped target. Where the instrumentation yields
nothing, the cost is pure overhead.

## `instrument-everything`: patching with no exclusion set

- **Pattern:** a patch or wrapper applies to every target, including targets
  where its output is noise or is thrown away. Examples: the lock profiler
  wraps internal locks in `threading`, `asyncio`, connection pools, and
  logging handlers; IAST AST patching instruments hot library helpers that
  never propagate taint; an import hook scans every module as if each one
  were patchable; an instrumented getter runs on an internal path whose
  result is discarded.
- **Expensive when:** the wrapped object is used per call (a lock acquire, a
  string operation, a request getter), and you can show that the data from
  those targets is noise or is dropped.
- **Confidence:** flag-with-confidence when you can name the targets whose
  data is useless and show that no exclusion applies to them.
  flag-as-measure for the size of the overhead.
- **Severity:** SEV-2. SEV-2/3 when the wrapped call is rare.
- **Fix:** build exclusion sets once at patch time and return the
  unwrapped object for excluded targets (#16922 builds a frozenset and a
  prefix tuple from `DD_PROFILING_LOCK_EXCLUDE_MODULES`; #17902 makes the
  check an O(1) set lookup instead of a path normalization per lock). Keep a
  fine-grained IAST deny or exclusion map for modules and functions that
  never propagate taint (#10174, #10179). When an instrumented getter forces
  the cost, suppress the mechanism around the path that discards the output
  (#18701). Today that wrapper is `iast_disabled_taint_sources()` in
  `ddtrace/appsec/_asm_request_context.py`, which calls
  `iast_suppress_context()` in `ddtrace/internal/security/_taint_sources.py`
  when IAST is on and returns `contextlib.nullcontext()` when it is off.
- **Not a finding:** wrapping that the product needs for correct data. Do
  not ask to exclude a target unless you can show its data is unused.
- **Example (#16922):** `_profiled_allocate_lock` wrapped every new lock in
  `_ProfiledLock`, whatever module allocated it. Infrastructure locks paid
  profiling overhead on each acquire and release.

```diff
+        exclude_exact: frozenset[str] = config.lock.exclude_modules
+        exclude_dotted: tuple[str, ...] = tuple(p + "." for p in exclude_exact)
...
+                # Module exclusion: return native lock with zero profiling overhead
+                if exclude_exact:
+                    caller_module = caller_frame.f_globals.get("__name__", "")
+                    if caller_module in exclude_exact or caller_module.startswith(exclude_dotted):
+                        return original_lock(*args, **kwargs)
```
