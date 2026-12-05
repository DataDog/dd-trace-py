# State and scope

Check IDs: `state-never-shrinks`, `output-discarded`, `wide-scope-lookup`.
SEV-1 to SEV-3.

These checks look at what the code keeps, what it throws away, and how far
it searches. Memory that only grows is the top risk here: it ends in an OOM
kill.

## `state-never-shrinks`: per-event state in a process-lifetime container

- **Pattern:** per-request or per-event state goes into a container that
  lives as long as the process: a module-level list, a dict that is never
  pruned, an interning table, a native registry. Or state is kept past its
  useful life: pooled buffers kept full until reuse, whole analyses kept
  until a report is written. A module-level list extended in place with
  `+=` is a common form.
- **Expensive when:** the keys or entries come from per-request data (open
  cardinality) and no code path removes them. Search for the matching
  removal: `pop`, `del`, `clear`, a prune helper, an eviction bound.
- **Confidence:** flag-with-confidence when an insert has no matching
  removal and the keys are per-request.
- **Severity:** SEV-1. Flag it aggressively.
- **Fix:** remove entries when their lifetime ends (#20069 part 1). Prune
  stale entries (#21794 reuses the sampler's two-miss prune helper). Clear
  pooled buffers when they return to the pool (#16145). Bound what you cannot
  track: cap the registry (#18330 stops at 4096 call sites), truncate stored
  values (#15609 part 1 keeps 250 characters), or sample (#19428). Never
  mutate a shared accumulator in place (#8629). Give a native object that
  holds strong Python references a GC protocol (#17867 adds `__traverse__`).
- **Not a finding:** a container whose key domain is small and closed, such
  as service names (#13651) or integration names.
- **Example (#8629):** `_DataHandler.finalise()` extended the shared
  `GLOBAL_CALLBACKS` list in place. Each request added its callbacks, and
  each later request ran the longer list.

```diff
 if env is not None and env.callbacks is not None and env.callbacks.get(_CONTEXT_CALL):
-   callbacks += env.callbacks.get(_CONTEXT_CALL)
+   callbacks = callbacks + env.callbacks.get(_CONTEXT_CALL)
```

## `output-discarded`: work whose result the consumer drops

- **Pattern:** the code produces data that the consumer throws away. Frames
  are collected beyond the configured limit and the exporter drops them. A
  lookup runs before an early return that makes it moot. Per-test
  bookkeeping is stored and never read. A transform is kept for a consumer
  that no longer exists. Work is done that the backend does again.
- **Expensive when:** the discarded work runs per sample, per span, per
  frame, or per test, and you can point at the line that drops it.
- **Confidence:** flag-with-confidence when you have traced the result to
  the point where it is dropped.
- **Severity:** SEV-2/3. SEV-1 when the discarded data is also retained
  (#17008 interned every task name into a process-lifetime dictionary
  before the check that skipped it).
- **Fix:** pass the consumer's limit down to the producer (#19073, #22075).
  Bound the walk with `max_depth` (#15789). Move the lookup after the early
  return (#17008, #15025). Skip bookkeeping that nothing reads (#19230 part
  2). Drop transforms for dead consumers (#16580). Drop work that the
  backend does itself (#11118).
- **Example (#11118):** the code origin processor called
  `Path(...).resolve()` for each user frame to build a tag. The backend
  resolves paths itself.

```diff
-            frame_origin = Path(code.co_filename)
+            filename = code.co_filename
-            if is_user_code(frame_origin):
+            if is_user_code(Path(filename)):
...
-                span.set_tag_str(f"_dd.code_origin.frames.{n}.file", str(frame_origin.resolve()))
+                span.set_tag_str(f"_dd.code_origin.frames.{n}.file", filename)
```

## `wide-scope-lookup`: a lookup searches wider than the data lives

- **Pattern:** a lookup walks the context hierarchy, every active request
  slot, every prefix in a list, or a `ContextVar` indirection to fetch data
  that is local, directly indexable, or already held by the caller.
- **Expensive when:** the lookup runs per event or per string operation, and
  the data is only ever set in the narrower scope. Check where the key is
  set before you suggest the narrow accessor.
- **Confidence:** flag-with-confidence when a narrower accessor exists and
  every writer of the key uses the current scope.
- **Severity:** SEV-2/3.
- **Fix:** use the narrow accessor. Today `ExecutionContext.get_item()` reads
  only the current context and `find_item()` walks the parents
  (`ddtrace/internal/core/__init__.py`). Pass the request's context id down
  instead of scanning every slot (#18266). Use direct indexing or a
  membership test instead of a scan (#13317, #9265 uses
  `str.startswith(tuple)`). Pass what the caller already holds (#14929,
  #9041). Remove a `ContextVar.get()` per dispatch (#7869 part 1).
- **Example (#14404):** trace handlers fetched items with a lookup that
  walked parent contexts, though the items were only set on the current
  context. The PR reports the walking lookup up to 5-6x slower on cache
  misses. At the time, the local accessor was `get_local_item()`.

```diff
-    call_trace = ctx.get_item("call_trace", call_trace)
+    call_trace = ctx.get_local_item("call_trace", call_trace)
```
