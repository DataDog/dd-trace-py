# Interpreter cost on hot paths

Check IDs: `interpreter-bound`, `copy`, `preallocation`. Usually SEV-2/3.

In CPython, each attribute lookup, call, frame, and temporary object has a
cost. On a path that runs per span, per chunk, or per string operation,
these costs add up. These checks find interpreter work that a cheaper
construct can avoid.

## `interpreter-bound`: per-event work runs as slow Python

- **Pattern:** a per-event decision, format, or dispatch runs as Python code
  when a native implementation, a stdlib built-in, or a cheaper construct can
  do it. Examples: `str.format()` or `%` formatting where an f-string or a
  concatenation does the same job; a `wrapt.ObjectProxy` subclass around a
  per-call object; a hand-written Python cache where `functools.lru_cache`
  exists; pybind11 attribute and bound-method lookups in an IAST aspect.
- **Expensive when:** the code runs per span, per chunk, per lock operation,
  or per string operation. Trace up to the hot anchor.
- **Confidence:** flag-with-confidence for `wrapt.ObjectProxy` dispatch on a
  per-item path and for a Python cache that duplicates `lru_cache`.
  flag-as-measure for formatting choices. Their cost depends on the CPython
  version.
- **Severity:** SEV-2/3. SEV-2 on per-chunk and per-string-operation paths.
- **Fix:** use f-strings (#14884) or concatenation (#19294 part 2). Replace
  `wrapt.ObjectProxy` with a slotted forwarding class (#20368, #15003). Use
  `functools.lru_cache` (#14459). Move a hot decision loop to Rust or Cython
  behind the same Python interface (#9232, #16868) only when a profile shows
  that interpreter overhead dominates. `AGENTS.md` requires a benchmark for
  native runtime changes.
- **Example (#20368):** `_TracedIterable` subclassed `wrapt.ObjectProxy`, so
  each WSGI response chunk paid proxy dispatch. The PR reports one chunk at
  18.1 us before and 3.98 us after.

```diff
-class _TracedIterable(wrapt.ObjectProxy):
-    def __init__(self, wrapped, span, parent_span, wrapped_is_iterator=False):
-        self._self_wrapped_is_iterator = wrapped_is_iterator
---
+class _TracedIterable:
+    __slots__ = ("__wrapped__", "_wrapped_iterator", "_self_span", "_self_parent_span", "_self_span_finished")
+
+    def __init__(self, wrapped, span, parent_span, wrapped_is_iterator=False):
+        self._wrapped_iterator = iter(wrapped)
```

## `copy`: a copy of data that is already in the right form

- **Pattern:** the code copies data that is already in the required form.
  Examples: `{}` followed by `.update(kwargs)`; a defensive `dict(...)` or
  `list(...)`; a new copy built even when the transformation changed
  nothing; a copy built through the full constructor, which validates
  already-valid data again.
- **Expensive when:** the copy runs per span, per context, or per event, and
  no caller mutates the original after the hand-off. Read the callers to
  confirm that sharing is safe.
- **Confidence:** flag-with-confidence for the allocation. Check the
  aliasing before you recommend removal.
- **Severity:** SEV-3. SEV-2 per span.
- **Fix:** adopt the input directly (#19294 part 1). Return the original
  when nothing changed (#19230 part 4). Build the copy with `__new__` and
  direct attribute assignment, and share the references that the copy
  semantics allow (#19211 part 1).
- **Example (#19294 part 1):** `ExecutionContext.__init__()` allocated an
  empty dict and copied `kwargs` into it on every context.

```diff
-        self._data: dict[str, Any] = {}
+        self._data: dict[str, Any] = kwargs
         self._event: Optional["EventType"] = event
-        self._suppress_exceptions: list[type] = []
-        self._data.update(kwargs)
```

## `preallocation`: a container rebuilt or regrown per item

- **Pattern:** per-item work builds a fresh container each iteration, or a
  hash map starts empty and rehashes many times while it grows to a known
  working-set size. Most ledger cases are native code in the profiler
  (`ddtrace/internal/datadog/profiling/`, `ddtrace/profiling/collector/`) and
  in `src/native/`.
- **Expensive when:** the container is built per sample, per frame, per
  greenlet, or per task, and the working-set size is known.
- **Confidence:** flag-with-confidence for a container built inside a
  per-item loop when one owner could reuse it. flag-as-measure for capacity
  choices.
- **Severity:** SEV-3. The sampler competes with the application for CPU.
- **Fix:** reserve capacity for the expected working set (#18119). Own one
  scratch structure and `clear()` it between uses (#18295, #19785). Pick a
  container whose default construction does not allocate (#18294; #19179
  part 1 keeps up to 4 listeners inline). In Python, hoist the container out
  of the loop or avoid building it. Python lists have no reserve call.
- **Example (#18119):** the memory profiler's allocations map started with
  zero capacity and rehashed about eight times on the way to a typical live
  heap. The PR gives a p99 live heap count of about 350.

```diff
+    /* Initial capacity of the allocations map */
+    static constexpr size_t INITAL_ALLOC_MAP_CAPACITY = 512;
     pool.reserve(POOL_CAPACITY);
+    // Pre-allocate map capacity to avoid rehashing during ramp-up.
+    allocs_m.reserve(INITAL_ALLOC_MAP_CAPACITY);
```
