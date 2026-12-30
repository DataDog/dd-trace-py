# Design Decisions

Why dd-trace-py integrations are structured the way they are.

## Patch Modules

Integrations use monkey-patching via `wrapt.wrap_function_wrapper` to intercept
library calls at runtime. Each integration registers in `ddtrace/_monkey.py`
(`PATCH_MODULES` dict) so `ddtrace.patch_all()` and `ddtrace-run` can auto-enable it.

The `_datadog_patch` flag on the module prevents double-patching. Always check
`getattr(mylib, '_datadog_patch', False)` before wrapping and set it to `True`.

## Integration configuration

Read config.<integration> directly and store connection-specific tags on the connection,
protocol, or wrapper. Direct span wrappers use is_tracing_enabled() to honor standalone mode.

## The contrib/internal/ Split

Integration code lives in `ddtrace/contrib/internal/{name}/` (not `ddtrace/contrib/{name}/`).
Patch exports live in `patch.py`; users normally enable instrumentation via `ddtrace.patch()`.
Each integration `__init__.py` contains RST docstrings for documentation generation --
read `ddtrace/contrib/internal/anthropic/__init__.py` for an example.

## Three Standard Patterns

**`context_with_event()` + `TracingEvent`** (preferred for new integrations):
Typed event-driven pattern using `core.context_with_event()` with `TracingEvent`
subclasses and `TracingSubscriber`. Infrastructure exists in `ddtrace/_trace/events.py`
and `ddtrace/_trace/subscribers/`. Read concrete contrib examples such as
`ddtrace/contrib/internal/httpx/patch.py` and `ddtrace/contrib/internal/aiohttp/patch.py`.
See `ddtrace/internal/core/__init__.py` for the API. An event is available through
its synchronous `context.ended` subscriber dispatch and is released immediately
afterward. See "Operations that outlive the call" for contexts that end later.
Report deferred exceptions synchronously through ContextExceptionEvent from
ddtrace.internal.core.events.exception rather than retaining exceptions or tracebacks on a deferred context.
The previous ddtrace.contrib._events.exception import remains a compatibility alias. Use span_bus.find_span_on_context
for optional context-local spans without creating a fallback or borrowing a parent. Completion carries final
response metadata separately. For nested middleware, each completion callback must retain
its own execution context rather than resolve a request key that inner middleware can replace.
Response preparation must reach all contexts for the request, including request clones.
Coordinate handler-task completion with final response metadata and response-sending task
completion. Outer middleware can run the handler in a child task that ends before preparation.
Dispatch completion in the captured request context so IAST state remains available. Use the
current context only when the owning request context is still active in the same task; early
preparation must clear ContextVars in the live handler. Task identity alone is insufficient
once middleware has returned. Release
completed task references immediately and remove connection-abort callbacks on every terminal
path; otherwise keep-alive connections can retain completed requests. For clones created
before instrumentation attaches request state, resolve active contexts from the app-owned
connection registry and match the shared match_info object to isolate consecutive requests.
Finish the HTTP request at preparation for a 101 protocol upgrade, independently of the
upgraded connection lifetime; use the protocol status rather than response-class checks.
Retain the returned response until deferred completion as a fallback if an earlier preparation
callback fails, while preserving metadata supplied by successful response preparation.

Products own subscriber activation. Integrations emit events without importing product
bundle declarations or registering subscriber classes. Tracing product startup and normal
global tracer initialization use the same tracing-owned helper to activate all declared
bundles. Global initialization activates them at the end of the subscriber package, which
loads through contrib; product startup activates immediately. Activation also occurs when
`DD_TRACE_ENABLED=false` so existing integrations can finish their spans without enabling tracing. Manual instrumentation does not need to start
the product manager.
All subscriber classes require explicit registration; class definitions only collect handlers.
The tracing subscriber package activates every bundle for manual instrumentation, including
explicitly deferred global tracer creation, so span exception recording and web request spans do not
wait for product startup.
The generic span bundle registers `TracingSubscriber` directly. Custom subclasses must
call `register()` or be included in a bundle activated by their owning product.
Ray's SDK-dependent bundle is activated by a tracing-owned import hook after its integration patch
module finishes loading. Ordinary tracing startup does not import Ray. Repeated product startup
restores Ray listeners after that module has loaded; the integration does not activate them itself.
Do not unregister shared subscribers when unpatching one integration, since other integrations and active
requests still need their listeners.

Aiohttp keeps a task-completion fallback for deferred responses and failures that
may never prepare a response. Store the callback handle and remove it when the
request finishes: connection tasks can remain alive across keep-alive requests.
Do not retain exception objects in deferred callbacks; record errors synchronously
and allow cancellation to complete without requiring a response or tagging it as an error.

Flask and WSGI defer their request context through response iteration; the invariants are in
"WSGI request lifecycle" in `ddtrace/internal/README.md`. Put WSGI-only behavior in the WSGI
event and subscriber subclasses, not behind context-item checks in the shared web subscriber.

Bottle maps request and response metadata into WebFrameworkRequestEvent and leaves
propagation, spans, and HTTP error policy to WebFrameworkRequestSubscriber. Raised
HTTPResponse objects set response_from_exception so the subscriber applies status-based
OpenTelemetry error semantics without deferring and re-raising the framework exception.
Set response classification before fallible header collection; header failures must not
discard a known status or alter its error classification.
Completion stays at the synchronous route callback boundary, before response iteration.

By default, WebFrameworkRequestSubscriber tags request metadata only when the request ends.
Products that read it while the handler runs, such as AI Guard's client IP and anomaly-detection
tags, then see nothing. An integration opts into request-start tagging by setting
`tag_request_on_start=True` and passing the connection's `peer_ip` (aiohttp uses
`request.remote`). The subscriber then calls `set_http_meta` with the request method, URL, query,
headers and peer IP when the span starts, and leaves them out of the end-of-request call, so changes
made while the handler runs survive completion. With AppSec
enabled, its own request-start call runs afterwards and replaces the request headers it records
with its cookie-free copy before the WAF runs.

Integrations whose response outlives the handler (a streamed body) can also set
`tag_response_on_start=True` and dispatch `WebFrameworkResponseStartedEvent` when the status and
headers are known, so completion does not overwrite later changes. Event subclasses can set
`tag_http_meta_on_end = False` to skip completion tagging entirely, and
`service_mode: ServiceMode = ServiceMode.RESOLVE_ONCE` to keep a service changed during the request.

Direct-span integrations moved onto events keep the spans they emit today. `ServiceMode` in
`ddtrace/_trace/events.py` covers their service and version tags: `KEEP` for spans that never called
`set_service_and_source`, `RESOLVE_AFTER_START` for spans that called it after `tracer.trace()`. A `component` or
`span_type` of `None`, or an empty `span_kind`, leaves that value off the span, and `measured=False` leaves it
unmeasured. `start_ns` and `finish_time` backdate a span, and `is_error` decides which exceptions mark it as failed.
New integrations use the defaults.

boto, botocore and aiobotocore share `AwsApiCallEvent`; SQS and Kinesis use `AwsMessagingEvent`. The subscriber
injects trace headers into `distributed_headers` before the patch file writes them into messages. For each message the
patch file dispatches `AwsMessageSendEvent` with the carrier, so Data Streams measures the injected payload and adds its
own header without a check in the patch file. All messages of an SQS or SNS batch share one carrier.

Products can take part in the spans of a registered `TracingSubscriber`. Spans opened with `tracer.trace()` do not have
these phases. The subscriber dispatches each phase with `(ctx,)`, in this order:

- `span.starting.<event_name>` runs before the span exists. Listeners can still change the event, and the subscriber
  derives the parent, resource and tags of the span from the changed fields.
- `span.started.<event_name>` runs after the span exists and the `on_started` handlers ran. A handler that
  injects propagation headers has sampled the trace, so changed tags no longer affect sampling.
- `span.finishing.<event_name>` runs when the context ends, before the `on_ended` handlers run, the exception is recorded
  and the span finishes.

### Operations that outlive the call

A `with` block ends the context, and with it the span. If the operation continues after the block, pick the first of
these that fits:

- `ctx.end_when_done(future, on_result=None)` for an `asyncio` or `concurrent.futures` future. The context ends with the
  exception of the future, or with `CancelledError` if it is cancelled. `on_result` gets the result while the event can
  still be changed.
- `ctx.keep_open()` inside the block, once the operation has started and something else ends the context, for example the
  wrapper of a stream. An exception that leaves the block still ends the context.
- `core.start_context(event)`, if the start and the end are in different callbacks. It restores the execution context
  that was current before the call, so code that runs in between does not see this one in `core.current`. It does not
  touch the active span: `event.activate` decides whether the new span stays active until it finishes. Set it to `False`
  if the end can run in another task or thread.

After `keep_open` and `start_context` the new owner calls `ctx.dispatch_ended_event(*exc_info)` on every path, also for
`BaseException`. Only the first end counts. Attach all final event data before. Set `event.error` for an error that the
library reports without raising it.

**`context_with_data()` + `trace_handlers.py`** (preserve where already used): Wrappers use
`with core.context_with_data(...)` to emit events that `trace_handlers.py`
listeners consume to create spans. Used by
Flask child operations and django. This pattern decouples patch code from span creation.

**Direct spans** (existing integrations): Read integration configuration directly and use
is_tracing_enabled() before creating spans with tracer.trace().

## LLM Integration Pattern

See the `llmobs-integrations` skill for LLM/AI integration architecture. This
APM guide covers the shared patch module, registration, and APM testing
workflow; LLMObs lifecycle and extraction details belong in that skill.

## Key Files

| File | Purpose |
|------|---------|
| `ddtrace/_monkey.py` | PATCH_MODULES registry |
| `ddtrace/_trace/trace_handlers.py` | Span creation for context_with_data integrations |
| `ddtrace/_trace/events.py` | TracingEvent base class |
| `ddtrace/_trace/subscribers/_base.py` | TracingSubscriber base |
| `ddtrace/internal/core/__init__.py` | Core API (context_with_data, context_with_event) |
| `ddtrace/internal/core/events/__init__.py` | Event + event_field() primitives |
| `ddtrace/internal/core/events/database.py` | Shared database event contracts |
| `tests/*/suitespec.yml` | Test environment matrix |
| `scripts/run-tests` | Test execution interface |

Event contracts shared across integrations and products, such as the database events, go in
`ddtrace/internal/core/events/`. Integration-specific events go in `ddtrace/contrib/_events/`, and
tracing subclasses that add span fields go in `ddtrace/_trace/`.
