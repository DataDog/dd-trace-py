# Hotness

For each changed function, decide which multiplier applies before you flag
anything. The scope is the diff crossed with the known hot paths. Do not
review the whole repository.

**Carried-in code is in scope.** Leave unchanged lines alone unless the diff
changes what they cost. They now run more often (a hotter caller, per trace
to per span, ahead of a new early return), under a new lock, or on the
application thread instead of a ddtrace thread. Flag such code as *carried
in by this change*, with the normal confidence and severity rules. Example:
an existing per-trace string build moved inside a new `with self._lock:`
block in the span aggregator.

## The default is hot

The key question is: *is this on a hot path?* The default answer is yes. Ask
"is there evidence that this is cold or guarded?", not "is there evidence
that this is hot?".

**Hot anchors.** Code is hot when it is reachable from:

- An integration wrapper in `ddtrace/contrib/internal/*/patch.py`. It runs on
  every call of the patched library function.
- A span or trace callback: span start and finish, span processors, the
  span aggregator.
- A `core.dispatch` event or a subscriber in `ddtrace/_trace/subscribers/`
  or `ddtrace/_trace/trace_handlers.py`.
- A request or message handler, or a WSGI or ASGI middleware.
- A streaming chunk handler, an iterator `__next__`, or an async generator
  step.
- An IAST aspect. Patched user code calls it for each string operation.
- A profiler sampler or collector. It runs per sample, per lock acquire, or
  per sampled allocation.
- An import hook (`ModuleWatchdog` in `ddtrace/internal/module.py`, IAST AST
  patching). It runs once per imported module.
- A fork hook registered with `ddtrace.internal.forksafe`. It runs on every
  fork.

**Watch for the interprocedural trap.** Hot entry points are often indirect.
A helper three calls below an integration wrapper is still hot. Trace up
before you assume cold. `grep` for the callers.

## Hot-path map

The table seeds the map from the `profile` skill's list of hot paths and from
where merged perf fixes cluster. By the first path in each fix's hot
path, 182 fixes fall into: profiling 47, tracing
core 25 (`ddtrace/_trace/` and `src/native/span*`), AppSec and IAST 22, Test
Optimization 22, contrib 11, core events 9, telemetry 7,
`ddtrace/internal/packages.py` 7.

| Path | Code | Multiplier | Fix examples | Benchmark scenarios |
|---|---|---|---|---|
| Span lifecycle | `ddtrace/_trace/tracer.py`, `span.py`, `context.py`, `provider.py`, `src/native/span*` | per span x spans per request x requests per second | #20367, #17473, #19211, #14773 | `span`, `tracer`, `otel_span` |
| Tags and attributes | `Span.set_tag`, `set_metric`, `_set_str_attribute`, `ddtrace/_trace/trace_handlers.py` | per tag x tags per span x spans | #20367, #14130 | `span`, `set_http_meta` |
| Span processors and sampling | `ddtrace/_trace/processor/__init__.py`, `sampler.py`, `sampling_rule.py`, `ddtrace/internal/rate_limiter.py` | per span or per trace | #19475, #16421 part 3, #17522, #9232 | `sampling_rule_matches`, `rate_limiter` |
| Context propagation | `ddtrace/propagation/http.py`, `Context` header formatting | per request, inject and extract | #9387, #14884 | `http_propagation_inject`, `http_propagation_extract` |
| Core event dispatch | `ddtrace/internal/core/__init__.py`, `core/event_hub.py`, `src/native/event_hub.rs` | per event x listeners | #19294, #7869, #19179, #14404 | `core_api`, `events_api` |
| Integration wrappers | `ddtrace/contrib/internal/*/patch.py`, `ddtrace/internal/wrapping/` | per patched call | #14323, #14312, #20368 | `flask_simple`, `django_simple`, `wsgi_traced_iterable` |
| Encoders and writers | `ddtrace/internal/_encoding.pyx`, `ddtrace/internal/writer/` | per span, on the writer thread, under the encoder lock | #20372, #21429 | `encoder`, `encoder_v05` |
| IAST aspects and taint tracking | `ddtrace/appsec/_iast/_taint_tracking/` | per string operation in patched code, when IAST is on | #15677, #10490, #18266 | `appsec_iast_aspects`, `appsec_iast_propagation` |
| IAST AST patching | `ddtrace/appsec/_iast/_ast/` | per imported module | #9265, #10174, #10179 | `iast_ast_patching` |
| Profiling | `ddtrace/internal/datadog/profiling/`, `ddtrace/profiling/collector/` | per sample x threads or tasks; per lock acquire; per sampled allocation | #16922, #19073, #21794, #18119 | `threading`, `code_provenance` |
| Startup and bootstrap | `ddtrace/bootstrap/`, module-level code, `ddtrace/__init__.py` imports | once per process, on the cold-start critical path | #12363, #12884, #21430 | `startup` |
| Fork | `ddtrace/internal/forksafe.py`, after-fork hooks, `ddtrace/internal/_threads.cpp` | per fork, on the application's fork call | #14163, #18636, #21557 | `fork_time` |
| Periodic threads | `ddtrace/internal/periodic.py`, `threads.py`, telemetry and remote config workers | per interval, off the application thread | #14288, #16299, #13354 | `telemetry_add_metric` |
| Package and file lookups | `ddtrace/internal/packages.py`, code origin in `ddtrace/debugging/_origin/` | per frame or per module | #11527, #19857, #11118 | `packages_package_for_root_module_mapping` |
| Test Optimization | `ddtrace/testing/`, `ddtrace/internal/ci_visibility/`, `ddtrace/internal/coverage/` | per test x phases per test, per xdist worker | #19230, #20055, #16341 | `pytest_plugin` |

Confirm a scenario before you cite it: `ls benchmarks/` and
`scripts/run-benchmarks --list <changed-files>`.

**A per-span cost is multiplied a lot. A per-process cost is not.** Decide
which multiplier applies before you flag. A constant rebuilt in `Span.set_tag`
runs millions of times. The same constant rebuilt in a `patch()` function
runs once.

**Propagation and header paths: raise severity one step** (SEV-3 to SEV-2).
Every distributed request pays them. This includes the propagation state
that each trace updates even when no header is written. Eager work for an
optional format belongs at inject time, not at span start.

**Background threads are not free.** A ddtrace thread does not block the
application, but it holds the GIL while it runs Python code. Heavy work per
interval, or one thread per product, takes CPU from the application. Rate it
as CPU overhead (SEV-2/3) unless it holds a lock that the application thread
also takes.

## What counts as evidence of cold

A path is cold only with positive evidence. Accept these:

- It runs once: module import of an optional module that the hot path never
  imports, `patch()` or `unpatch()`, a `@callonce` function, product
  `start()`.
- It is a genuine rare branch: an error handler for a failure that is not
  expected in normal operation, a fallback after a native call fails.
- A guard upstream fires rarely and you can point at it. Example: records on
  a ddtrace logger pass the rate-limit `log_filter` in
  `ddtrace/internal/logger.py`, which by default lets one record per call
  site through every 60 seconds (`DD_TRACE_LOGGING_RATE`). The limit is off
  when the rate is 0 or the logger is at DEBUG level.
- It runs only at debug level, behind `log.isEnabledFor(logging.DEBUG)` or
  an equivalent check that runs first.
- It is not shipped runtime code: `tests/`, `benchmarks/`, `scripts/`,
  `docs/`, build files. Build files can still affect native performance
  (#17323 compiled a profiling extension without LTO), so check what they
  compile.

These are **not** evidence of cold:

- "The product is off by default." A product that is off must cost nothing.
  If the code runs before the enabled check, every customer pays for it.
- "It runs at startup." Startup is its own hot path (SEV-2). AWS Lambda and
  other cold-start platforms pay it on every cold invocation (#12363,
  #12884).
- "It runs on a background thread." See above.
- "It runs once per request." A request is the unit the customer measures.

A real pattern on a cold path is not a finding. A constant rebuilt per call
costs nothing the customer can feel if the call runs once at startup or
once per rate-limited record. Put it under **Correctly suppressed** with
the evidence of cold. The exception is a cost that one call can make
unbounded, such as super-linear regex work on unbounded input. A low call
rate does not cap that.

## Domain adjustment

**Large-denominator domains.** LLM Observability instruments LLM calls of
500 ms or more. Test Optimization instruments tests that take milliseconds to
minutes. Per-call CPU cost matters less there. But the risk inverts: payload
memory (large prompts, accumulated output, per-test reports) becomes SEV-1.

Test Optimization still has a hot loop. The pytest plugin runs hooks for each
phase of each test, and xdist multiplies once-per-session work by the number
of workers. 22 of those fixes are Test Optimization work, including #19230
(about 10.7% plugin overhead removed) and #19452 part 1 (session work done
once in the controller instead of in every worker).

**Streaming handlers.** The large-denominator rule does not apply per chunk.
SSE, chunked HTTP, and gRPC streams produce many chunks per response. A
per-chunk cost is a hot-path cost (#20368: about 4.5x faster for one chunk
after removing `wrapt.ObjectProxy` dispatch from `_TracedIterable.__next__`).
An accumulator that buffers every chunk until the stream closes is SEV-1,
however long the stream takes.

**AppSec and IAST are not one domain.** The WAF runs once per request when
AppSec is on, so treat it as request-path cost. IAST aspects run on each
string operation in patched code, which is far hotter than per request
(#15677 reports 54.85x overhead on untainted strings before its fast path,
and 16.60x after).
IAST redaction runs on reported evidence, which can be attacker-controlled
(#22016). Do not treat "security code" as cold.
