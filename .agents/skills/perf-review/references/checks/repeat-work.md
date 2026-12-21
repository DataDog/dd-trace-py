# Repeated work

Check IDs: `recompute`, `same-work-twice`, `revalidation`. Usually SEV-2/3.

Tracing is repetitive. Work that repeats per span, per tag, or per request
compounds fast. These checks find work whose result was already known.

## `recompute`: one computation could serve every call

- **Pattern:** a value that is invariant for the process, the session, the
  thread, or the file is computed again on each call or each loop iteration.
  Examples: `parse_version("0.33.0")` on a literal, a constant tuple or set
  built inside a function, `inspect.signature()`, `importlib.metadata`
  lookups, `Path(...)` or `.resolve()` per frame, a parser object built per
  call. At smaller grain: one call reads the same property two or three
  times. A native property (Cython or Rust getter) is a call, and it can
  allocate on each read (#16421 part 3).
- **Expensive when:** the function is reachable from a hot anchor (trace up),
  the input is invariant or low-cardinality, and the repeated work parses,
  allocates, or does I/O.
- **Confidence:** flag-with-confidence when the recomputed value is a literal,
  a module constant, or a pure function of process state. flag-as-measure
  when the win depends on a cache hit rate.
- **Severity:** SEV-2/3. SEV-2 on propagation paths.
- **Fix:** hoist the invariant to module level (#17473, #14323). Build the
  expensive object once (#18662 builds one JSONPath parser instead of 96 per
  S3 call). Memoize with a bounded cache keyed on what varies (#11527,
  `maxsize=1024`). If the value depends on a live environment, cache it and
  drop the cache when the environment changes (#18382 part 1). Read a
  repeated property once into a local (#16421 part 3). See
  [remedies.md](../remedies.md).
- **Not a finding:**
  - A value that remote configuration can change at runtime. Freezing it at
    import breaks the update. Config application compares each incoming
    value with the current one (#13933), so live reads are by design.
  - `re.sub()` or `re.match()` with a string pattern. The `re` module caches
    compiled patterns. Check the pattern shape instead
    ([regex.md](regex.md)).
  - High-cardinality input. Do not ask for a cache on raw SQL, URLs, or
    per-request strings ([posture.md](../posture.md#core-rules)).
- **Example (#17473):** `Span._set_str_attribute` built a fresh tuple on
  every `set_tag` call. The fix hoisted it to a module-level frozenset.

```diff
-        INT_TYPES = (net.TARGET_PORT,)
-        if key in INT_TYPES and not val_is_an_int:
+        if key in _INT_TYPES and not val_is_an_int:
             try:
                 value = int(value)
---
+_INT_TYPES = frozenset([net.TARGET_PORT])
```

## `same-work-twice`: one unit of work is done more than once

- **Pattern:** the same work runs twice. Two layers instrument the same call
  (a Django database span over the psycopg span). Every xdist worker or
  forked process repeats work that one process could do and share. A value
  that did not change is sent or notified again. A fork hook runs at both the
  product level and the instance level (#21557).
- **Expensive when:** both layers are active by default on a hot path, or
  the repeated work is I/O. Confirm that both paths run for the same call:
  read both patch sites and check for an `is_wrapped_with` guard or a config
  flag.
- **Confidence:** flag-with-confidence when both paths are visible and
  unconditional.
- **Severity:** SEV-2 for a duplicate span per call (#14312 reports 6-7%
  less Django tracing overhead without the duplicate). SEV-2/3 for duplicate
  I/O off the request path.
- **Fix:** skip the upper layer when the lower one already wrapped the call,
  and merge its tags onto the existing span. Keep an opt-out setting to
  restore the old behavior (#14312, #14468). Do once-per-session work in one
  process and share the result (#19452 part 1, #20853 part 1). Compare with
  what was already sent before you enqueue or notify (#13651, #13933).
- **Not a finding:** a fork hook that the product needs in the child. Check
  that a second hook really repeats the first before you flag it
  ([lifecycle.md](lifecycle.md)).
- **Example (#13651):** `Config._add_extra_service()` put the service name
  on a shared file queue on each `Pin.onto` call. That took a lock and wrote
  to disk, even for names already shared.

```diff
-        if service_name != self.service:
-            self._extra_services_queue.put(service_name)
+        if service_name == self.service or service_name in self._extra_services_sent:
+            return
+        self._extra_services_queue.put(service_name)
+        self._extra_services_sent.add(service_name)
```

`_extra_services_sent` only grows. It is bounded by the number of service
names, so it is not a `state-never-shrinks` finding.

## `revalidation`: the consumer re-checks what the producer guarantees

- **Pattern:** the producer already guarantees a property, and the consumer
  checks or derives it again on each call. Examples: an `isinstance` chain
  right after a typed getter such as `_get_str_attributes()`, validation on
  both sides of a layer boundary, `set_tag` with its key routing and type
  checks used for a value that is really a metric.
- **Expensive when:** the check runs per span or per tag, and the guarantee
  is part of the producer's contract.
- **Confidence:** flag-with-confidence for the cost. Before you recommend
  removal, read the producer and confirm that the guarantee is real and
  stable. SpanData stores attributes by type, and that is what made the
  removal in #20372 part 2 safe.
- **Severity:** SEV-3. SEV-2 in the encoder, which runs per span (#20372
  part 2 reports 49.6% less encoding time for a one-span trace).
- **Fix:** delete the redundant check when the guarantee is contractual
  (#13054, #20372 part 2). Call the direct API instead of the generic path
  (#14130). Take a typed parameter so no check is needed (#7869 part 2).
  Today the `span-set-tag-measured` and `span-set-metric` ast-grep rules in
  `.sg/rules/` steer internal code to `Span._set_attribute`, and the
  `core-dispatch-list-args-*` rules ask for tuple arguments to
  `core.dispatch()`.
- **Example (#14130):** integrations marked spans as measured through
  `Span.set_tag`, which ran its routing and type checks only to write a
  metric.

```diff
-    span.set_tag(_SPAN_MEASURED_KEY)
+    # PERF: avoid setting via Span.set_tag
+    span.set_metric(_SPAN_MEASURED_KEY, 1)
```
