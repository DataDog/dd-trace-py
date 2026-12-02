# Work on the critical path

Check IDs: `no-early-exit`, `blocking-hot-thread`, `eager-work`. SEV-1/2 to
SEV-3.

The critical path is the work the application waits for: the request, the
span, the import, the fork. These checks find work on that path that a guard
could skip, another thread could do, or a later moment could pay for.

## `no-early-exit`: the expensive path runs when a cheap guard says no

- **Pattern:** the expensive path always runs, even when a cheap check shows
  that this call does not need it. The feature is off, the value is
  unchanged or untainted, the input is empty, the input is already in its
  final form, or the purpose of a retry is already met.
- **Expensive when:** the guard is cheap, the guard is true for the common
  case, and the skipped work is costly. Find the common case in the callers
  or the PR text.
- **Confidence:** flag-with-confidence when the guard condition is visible
  and cheap. Check the order: the fast path must come after any probes it
  depends on.
- **Severity:** SEV-2 on the request path. SEV-1/2 when the skipped work is
  a network call (#16341).
- **Fix:** add the fast path after the cheap probes it relies on and before
  the expensive scan (#20055). The #20055 PR notes that an earlier attempt
  put the fast path at the top of the function and broke all 9 CI shards. Return the
  result you already have (#15677). Gate a network call on the setting that
  makes it useful (#16341, #21021). Add a fast path for the common type
  (#20367 sends exact-`str` keys and values that are not special straight to
  native storage). Stop a retry when its purpose is met (#17623).
- **Example (#20055):** `undecorated()` ran its full unwrapping scan even
  when the input was already the target function. The PR reports 27.5 us to
  6.7 us for a plain function.

```diff
-        # Last resort
+        # PERF: g itself is the answer when it already matches, none of the explicit wrapper
+        # relationships above led elsewhere, and the queue holds no other candidate that the
+        # BFS would have reached first.
+        if not q and _isinstance(g, FunctionType) and match(g):
+            return g
+
+        # Last resort.
```

## `blocking-hot-thread`: the application thread waits on slow work

- **Pattern:** a synchronous network call, a flush, a wait, or a long
  lock-held section runs on an application thread, the test runner thread,
  or the event loop. Or a lock that application threads take is held across
  slow work.
- **Expensive when:** the call runs per event or per request on an
  application thread, or the lock is on a path that application threads use.
  Trace which thread runs the code. A ddtrace thread is fine for slow work,
  unless it holds a lock that the application also takes.
- **Confidence:** flag-with-confidence for network I/O on the application
  thread and for a lock held across I/O.
- **Severity:** SEV-1/2.
- **Fix:** batch per-event work into one request per interval (#13354) or one
  pass at span finish (#9126). Wake the writer thread instead of flushing
  inline (#19230 part 1). Fail fast instead of waiting a full timeout
  (#21548), and stop sending after repeated failures (#17416 part 1).
  Publish the replacement under the lock and do the slow teardown outside it
  (#21429). Snapshot under the lock and process outside it (#16657). Keep a
  reusable connection open (#17416 part 2). Follow the thread rules in
  `AGENTS.md`: application threads never wait on a ddtrace thread outside
  explicit shutdown, and `awake()` stays non-blocking. Do not suggest
  `threading.Thread` or an executor.
- **Example (#21429):** the span aggregator held its lock while it flushed
  and stopped the retired trace writer. A send stuck in retries delayed
  unrelated span work.

```diff
-        # Serialize every writer swap with identity refresh so a concurrent reset cannot
-        # install a writer built for the previous runtime ID.
+        # Only construction/publication needs the identity lock; teardown can wait on I/O.
         with self._lock:
-            self._reset_writer(
+            retired_writer = self._reset_writer(
                 ...
+        if retired_writer is not None:
+            try:
+                self._finish_retired_writer(retired_writer, flush_writer)
```

## `eager-work`: work done before it is known to be needed

- **Pattern:** expensive setup runs up front instead of at first use.
  Examples: a heavy module imported at import time for a feature that can be
  off; wrapping applied to every entry point at startup; state allocated in
  `__init__` that is rarely read; a buffer sized for the worst case;
  arguments built for a product call that is a no-op when the product is
  off.
- **Expensive when:** the import is on the default startup path (trace it
  from `ddtrace/__init__.py` and `ddtrace/bootstrap/`), or the allocation is
  per instance of a hot object such as `Span` or `ExecutionContext`.
- **Confidence:** flag-with-confidence when the import or allocation is
  unconditional and the feature has an off state. flag-as-measure for the
  size of the cost. Verify import time with `python -X importtime` and the
  `startup` benchmark scenario.
- **Severity:** SEV-2 for startup. SEV-2/3 per instance.
- **Fix:** pick the implementation at module scope from the setting (#12363
  imports a no-op writer when telemetry is off). Import behind the enabled
  branch or at first real use (#9387, #12884, #21726). `AGENTS.md` keeps
  deliberate lazy imports for startup cost, but a lazy import must not hide
  a circular import. Wrap lazily on first call and keep track of the
  original code objects (#15963). Allocate rare state on first use (#19294
  part 3). Right-size a default buffer and grow it on overflow (#16918).
- **Not a finding:** eager construction that prevents a race. #19211 part 2
  builds the root span's `Context` in `__init__`, before the span can be
  published, so concurrent first readers cannot race. Child spans build it
  lazily.
- **Example (#12363):** importing `ddtrace.internal.telemetry` always
  imported the writer module (about 35 ms) and built a writer, even with
  telemetry off. The PR measured that import at about 6.5% of an AWS Lambda
  cold start.

```diff
-from ddtrace.internal.telemetry.writer import TelemetryWriter
-telemetry_writer = TelemetryWriter()  # type: TelemetryWriter
+telemetry_enabled = get_config("DD_INSTRUMENTATION_TELEMETRY_ENABLED", True, asbool, report_telemetry=False)
+if telemetry_enabled:
+    from .writer import TelemetryWriter
+else:
+    from .noop_writer import NoOpTelemetryWriter as TelemetryWriter  # type: ignore[assignment]
+
+telemetry_writer = TelemetryWriter()
```
