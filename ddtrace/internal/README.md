# Internal
This internal module is used to define and document an internal only API for `ddtrace`.

These modules are not intended to be used outside of `ddtrace`.

The APIs found within `ddtrace.internal` are subject to breaking changes at any time
and do not follow the semver versioning scheme of the `ddtrace` package.

## Span attribute limits

`ddtrace.internal._limits` defines the span attribute size limits used by span
producers and encoders. Products that attach payloads to spans use these shared
limits to keep their output within the encoding limits.

## Context span lookup

`ddtrace.internal.span_bus.find_span_on_context(ctx)` returns only the span stored on
that context, or `None`. It never searches parent contexts or creates a fallback span.
Use it when a context may intentionally have no span, including exception notifications.
The existing `span_from_context(ctx)` retains its fallback behavior.

## HTTP endpoint normalization

`ddtrace.internal.utils.endpoint.SimplifiedEndpointComputer` normalizes URL paths
for both tracing resource names and API Security endpoint grouping. It operates on
URLs independently of span processing.

## HTTP span metadata

HTTP tagging resolves optional query-string overrides alongside the integration policy;
web subscribers pass request data without duplicating URL or query-tag decisions.
For OpenTelemetry HTTP tags, an explicit override takes precedence over both integration
query-string settings for clients and servers.

## Coverage collection contexts

`ModuleCodeCollector.CollectInContext` owns the line and file coverage for one
collection scope, such as a test or an import. A `ContextVar` holds an immutable
tuple of these collectors. Copying an execution context shares the collectors
and their data, while entering or exiting a scope replaces only that context's
stack. Collectors compare by identity so context restoration can distinguish
scopes even when both have empty coverage. Exiting a collector marks it closed
in all inherited stacks; writes resolve to the nearest collector still active.

On Python 3.14+, monitoring callbacks can observe a snapshot that does not see
current `ContextVar` values. Thread-local storage (TLS) provides a fallback stack
for these callbacks, using the same rules to skip completed collectors.


## The Product Protocol

New products can be introduced in a modular way by defining a new product
object that implements the product protocol. This consists of a Python object
(generally a module) that exports the following mandatory attributes:

| Attribute | Description |
|-----------|-------------|
| `post_preload() -> None` | A function with the logic required to finish initialization after the library  preload stage |
| `enabled() -> bool` | A function that returns whether the product should be started; called before `start()` by the product manager |
| `start() -> None` | A function with the logic required to enable the product (called only when `enabled()` returns `True`) |
| `restart(join: bool = False) -> None` | A function with the logic required to restart the product after a fork |
| `stop(join: bool = False) -> None` | A function with the logic required to stop the product; also called at process exit (see `skip_exit`) |

The product object needs to be made available to the Python plugin system by
defining an entry point in the `project.entry-points.'ddtrace.products'` section
of the `pyproject.toml` file.

> [!NOTE]
> The `post_preload` method is part of the gevent support via module cloning.
> Once a different solution will be in place, this function will likely be
> removed. Any initialization logic that needs to be executed on load can be
> moved to the `start` method, or as part of the product object initialization.

Products can also define optional attributes that are used to manage other
aspects of a product's lifecycle. This list can grow over time as the protocol
gets extended to add support for additional features.

| Attribute | Description |
|-----------|-------------|
| `requires: list[str]` | A list of other product names that the product depends on |
| `config: DDConfig` | A configuration object; when an instance of `DDConfig`, configuration telemetry is automatically reported |
| `activated() -> bool` | Called after `start()` succeeds; its result is the enablement state reported in product telemetry (defaults to `True`). Use when a product can start without being active, e.g. AppSec waiting for remote activation |
| `skip_exit() -> bool` | Return `True` to skip calling `stop()` at process exit; use when the product registers its own `atexit` hooks or when a graceful shutdown is unnecessary |
| `APMCapabilities: Type[enum.IntFlag]` | A set of capabilities that the product provides |
| `apm_tracing_rc: (dict, ddtrace.settings._core.Config) -> None` | Product-specific remote configuration handler (e.g. remote enablement) |
| `before_fork() -> None` | A function with the logic required to prepare the product for a fork |


## Shared tracing event contracts

Product-neutral HTTP event definitions live in `ddtrace.internal.core.events.http`, synchronous
exception notifications in `ddtrace.internal.core.events.exception`, and span lifecycle listener
contracts in `ddtrace.internal.core.span_lifecycle`. The web
request event combines HTTP and tracing fields in `ddtrace._trace.web_framework`.
The previous HTTP, exception, and web request paths in `ddtrace.contrib._events` remain
aliases. Span lifecycle consumers import directly from `ddtrace.internal.core.span_lifecycle`.

The shared tracing subscriber base and web request subscriber import these contracts
and tracing-owned HTTP metadata and propagation helpers directly, without depending
on the contrib compatibility modules. This separates their dependencies from integration
import side effects. See [product activation](#product-activation) for registration timing.

### Database event contracts

Shared query events, `DatabaseResultEvent` and `DatabaseOperationBaseEvent` live in
`ddtrace.internal.core.events.database`. Tracing owns `DatabaseOperationEvent` in `ddtrace._trace.events`,
which extends `DatabaseOperationBaseEvent`.
Import contracts directly from their owning modules.

Database integrations emit `DatabaseOperationEvent` through `core.context_with_event()`.
`DatabaseTracingSubscriber` extends the shared `TracingSubscriber` lifecycle and applies
connection and result metadata. DB-API cursor subclasses override
`_get_post_execute_result(context)` to add result metadata such as driver query IDs.

`ddtrace.internal.core.events.database` holds only event classes; dispatch helpers live with their callers.
`DatabaseQueryAdapter` and its default injector are not events, so they live in `ddtrace.internal.database`.
Declare driver query handling with a `DatabaseQueryAdapter` in the integration config (`_query_adapter`).
Integrations do not activate DBM: tracing activates it once for all database integrations when propagation is
enabled, and DBM owns comment rendering and propagation policy. Integrations must work without it.

Emit `DbQueryEvent` for security subscribers before checking whether tracing is enabled.
`DatabaseQueryPrepareEvent` exposes mutable query arguments after span metadata is ready.
Keep the original query as the span resource and preserve each driver's injection exclusions
for fetches, stored procedures, and prepared statements.

See the [DB-API wrappers](../contrib/dbapi.py) and
[database tracing subscriber](../_trace/subscribers/database.py) for the implementation.

## Subscriber bundles

Product-neutral subscriber machinery (`Subscriber`, `ContextSubscriber`, and
`SubscriberBundle`) lives in `ddtrace.internal.core.subscriber`. Keep shared
dispatch and registration behavior there. Span-creating bases (`TracingSubscriber`
and `SpanLifecycleSubscriber`) and span exception handling remain in
`ddtrace._trace.subscribers._base`, alongside the tracing subscribers that use them.

Products can group related subscribers with `SubscriberBundle` from
`ddtrace.internal.core.subscriber`:

```python
from ddtrace.internal.core.subscriber import SubscriberBundle

REQUEST_SUBSCRIBERS = SubscriberBundle(
    module="example_product.subscribers",
    subscribers=("RequestSubscriber", "RequestContextSubscriber"),
)

def start():
    # Initialize product state before activating its listeners.
    REQUEST_SUBSCRIBERS.register()


def stop(join=False):
    # Drain active work before removing its completion listeners.
    REQUEST_SUBSCRIBERS.unregister()
```

Declarations do not import subscriber modules. Calling `register()` loads the module
and resolves every declared name before registering listeners. Defining a `Subscriber`
or `ContextSubscriber` subclass only collects its handlers; it never registers listeners,
including when the subclass inherits `event_names`. Call the subscriber's `register()`
method or its owning bundle explicitly to activate it. Any compatibility activation
during initialization belongs to the product.

Repeated registration uses named-listener deduplication and can restore listeners
after a reset. Import and callback failures propagate to the caller; registration
is not a transaction across callback failures.

Products call bundle `register()` and `unregister()` explicitly from their own
`start()` and `stop()` functions. `ProductManager` only invokes the existing product
lifecycle; it does not discover or manage bundles. Products choose registration
ordering, enablement, and failure handling. A registration error propagating out of
`start()` is handled as a product startup failure by the manager.

Keep completion listeners registered while draining active contexts. Call
`unregister()` only after draining succeeds; if draining raises, retain the listeners.
Products that cannot guarantee all active contexts have drained must retain their
completion listeners after `stop()` returns.
`unregister()` never imports an unused module. Products registering listeners outside
`start()`, or remaining active while `enabled()` is false, must arrange their own
cleanup because the manager skips `stop()` for disabled products.

### Deferred context completion

An event remains available through its synchronous `context.ended` subscriber dispatch
and is released immediately afterward. Deferred integrations set `dispatch_end_event=False`,
attach all final event data, and then call `ctx.dispatch_ended_event()`.
See [the Core API](core/__init__.py) for event lifetime and context restoration.

Deferred integrations report exceptions synchronously with `ContextExceptionEvent`.
The event in `ddtrace.internal.core.events.exception` carries any execution context and its exception
information. The previous `ddtrace.contrib._events.exception` path remains a compatibility alias.
`SpanExceptionSubscriber` annotates only a span already stored on that context; it
never creates one or borrows an active parent; see [context span lookup](#context-span-lookup).
It consumes the live exception immediately. Deferred contexts never store the exception
or its traceback. Completion dispatch carries response metadata, while exception details
are available during the separate notification. Consumers must not retain
that notification or its exception tuple. Late errors can update a finished span object, but
cannot guarantee updating an already exported trace.

### Web framework completion

Aiohttp coordinates handler completion, final response metadata, and response preparation/sending.
A middleware-created child task ending does not by itself finish the request.
Complete in the captured request context, including IAST state. Use the live context only
while the owning request context is still active in the same task; early preparation clears
ContextVars there. After middleware returns, re-enter the captured context: task identity alone
is insufficient.

Each nested middleware callback retains its own execution context, and response preparation
visits every context shared by request clones. For clones created before instrumentation
attaches request state, resolve active contexts from the app-owned connection registry and
match the shared `match_info` object to isolate consecutive requests.

Connection closure is only an abort fallback. Keep a task-completion fallback for failures
or cancellation that never prepare a response. Store callback handles and remove all task
and abort callbacks at completion so keep-alive connections cannot retain completed requests.
Release completed task references immediately.
Report exceptions synchronously without retaining them. Cancellation completes without
requiring a response or tagging an error. Retain the returned response until deferred
completion as a fallback if an earlier preparation callback fails, preserving metadata from
successful preparation.

HTTP 101 upgrades complete at preparation, using the protocol status rather than response-class
checks. WebSocket spans cover only the handshake; message processing does not join the completed
request trace. The existing `disable_stream_timing_for_mem_leak` option still completes at header
preparation to release request state sooner.

Bottle maps request and response metadata into `WebFrameworkRequestEvent` and leaves
propagation, spans, and HTTP error policy to `WebFrameworkRequestSubscriber`. Raised
`HTTPResponse` objects set `response_from_exception` so the subscriber applies status-based
OpenTelemetry error semantics without deferring and re-raising the framework exception.
Set response classification before fallible header collection; header failures must not
discard a known status or alter its error classification. Completion stays at the synchronous
route callback boundary, before response iteration.

By default, `WebFrameworkRequestSubscriber` tags request metadata only when the request ends.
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
`resolve_service_on_end = False` to keep a service changed during the request.

### Product activation

Products own subscriber activation. Integrations emit events without importing product bundle
declarations or registering subscribers themselves. Unpatching one integration must retain
shared listeners needed by other integrations and active requests.
Web request subscribers activate through tracing product startup or when the subscriber package
loads, including when global tracer initialization is deferred.

Tracing declares SDK-independent subscriber bundles in `ddtrace._trace._registration`.
Its `register_subscribers()` helper activates every declared bundle, and also the Database
Monitoring bundle when DBM's config enables propagation, whichever bundles it is passed. Applications may
set DBM's settings in code until a database integration is patched, so tracing re-reads them once, on the
`integration.patched` event that `ddtrace._monkey` dispatches for the first integration whose config declares
`_query_adapter`, and activates DBM if they enable it. Product startup
calls this helper directly. `ddtrace` initialization, normal or deferred, activates the
bundles at the end of the subscriber package itself, which loads together with contrib.
Registering there avoids registering against partially initialized subscriber bases
and preserves lightweight bare tracer imports, without installing an import hook.
Manual instrumentation therefore does not depend on product startup: span exception
recording and web request spans are available as soon as contrib loads. Repeated
activation restores request lifecycle and exception listeners after a reset. Listeners remain
available with `DD_TRACE_ENABLED=false` so existing integrations can finish their spans
without enabling tracing. Repeated activation restores reset listeners without duplicating spans.
All subscribers require explicit registration. Integrations emit events without
registering tracing listeners themselves. Ray's subscribers depend on its optional
SDK, so `ddtrace.contrib.internal.ray.patch` registers `RAY_SUBSCRIBERS` when it
finishes loading. Tracing startup never imports Ray, and this works with deferred
tracer initialization. Restarting tracing restores the listeners if the module is
loaded. Unpatching Ray and shutting down tracing both leave them registered.

LLMObs owns its `LLM_SUBSCRIBERS` bundle in `llmobs/_registration.py`. Enabling
LLMObs registers the shared lifecycle listener, including when product startup calls
`LLMObs.enable()`. This restores listeners after a reset without requiring repatching. Product-owned
integration adapters also register it when an integration is patched, including direct
patching while LLMObs is disabled, so APM shadow tags remain available. Unpatching a
component removes its factory and cached integration; shared listeners stay registered
so other components and in-flight requests can finish. Product stop and LLMObs disable
also retain these completion listeners.

AppSec declares exploit-prevention bundles in
`ddtrace.internal.appsec.product_subscribers`. Its activation path registers them
only after AppSec is active and exploit prevention is enabled. Direct activation,
remote activation, and runtime switches share `load_appsec()` / `disable_appsec()`;
product `stop()` also removes the operation listeners. These bundles do not own
request cleanup, whose listeners remain registered separately. Repeated activation
restores listeners after a reset without caching registration state.

### WSGI request lifecycle

Flask and WSGI open a `WSGIRequestEvent` context (defined in `ddtrace._trace.wsgi`) that
stays open until the response iterable completes, with a nested `TracingEvent.create`
context for the response span.
- AppSec and IAST finalize on `wsgi.application.returned`, at application return, before
  the response is iterated.
- Completion does not tag HTTP metadata. Request attributes, the response status and
  headers, and the service are tagged at entry or by `start_response` hooks, so changes
  made while the response streams survive.
- Iteration failures and early closure mark only the response span. Only `Exception`
  subclasses are errors; `GeneratorExit` and shutdown signals such as `GreenletExit` are
  not. Failures before the iterable is returned mark both spans.
- Put WSGI-only behavior in the WSGI event and subscriber subclasses, not behind
  context-item checks in the shared web subscriber.

## Remote Configuration Callbacks

Remote Configuration (RC) allows products to receive configuration updates from
Datadog at runtime. To integrate with RC, products must implement the
`RCCallback` interface.

### The RCCallback Interface

The `RCCallback` abstract base class is defined in
`ddtrace.internal.remoteconfig` and provides two methods:

```python
from ddtrace.internal.remoteconfig import RCCallback, Payload
from typing import Sequence


class MyProductCallback(RCCallback):
    def __call__(self, payloads: Sequence[Payload]) -> None:
        """Process configuration payloads received from Remote Config.

        This method is called whenever new configuration is received for your product.
        It runs in the subscriber process and should process the payloads to update
        product state/configuration.

        Args:
            payloads: Sequence of configuration payloads to process. Each payload
                     contains metadata (product_name, id, etc.) and content (dict).
        """
        for payload in payloads:
            # Process each configuration update
            ...

    def periodic(self) -> None:
        """Perform periodic operations at every polling interval.

        This method is called once per polling cycle (before payload processing),
        regardless of whether new configuration was received. Use this for:
        - Emitting periodic status/metrics
        - Checking for stale state
        - Performing time-based maintenance

        This method is optional - the default implementation does nothing.
        """
        ...
```

### Method Details

#### `__call__(payloads: Sequence[Payload]) -> None`
**Required.** This abstract method must be implemented to process configuration
payloads.

- **When called**: Invoked by the RC subscriber when new configuration is
  received for your product
- **Where it runs**: In the subscriber thread (separate from main thread)
- **Thread safety**: Must be thread-safe as it's called from the subscriber
  thread
- **Payload structure**: Each `Payload` contains:
  - `metadata: ConfigMetadata` - Product name, config ID, hash, version
  - `path: str` - Configuration path
  - `content: dict | None` - Configuration data (None for removals)

#### `periodic() -> None`
**Optional.** Override this method to perform periodic operations.

- **When called**: Once per polling cycle, before any payload processing
- **Frequency**: Determined by RC polling interval (typically every few seconds)
- **Use cases**:
  - Emit periodic status or metrics
  - Check for expired/stale state
  - Perform time-based cleanup
  - Send heartbeats
- **Default behavior**: No-op (does nothing)

### The RemoteConfigPoller API

The `RemoteConfigPoller` (exposed as the `remoteconfig_poller` singleton)
exposes two orthogonal operations that must be managed independently:

1. **Callback registration** — installs the handler that receives RC payloads.
   A registered callback also receives periodic calls every poll cycle, even
   when no new configuration arrives.

2. **Product enablement** — controls whether the product name is included in
   the `products` field of the client payload sent to the agent.  Only enabled
   products are advertised to the agent; only advertised products get
   configuration pushed back to them.

The two operations are deliberately separate because a product may need its
callback to be active (e.g. for periodic housekeeping) without yet requesting
configuration from the agent, or vice-versa.

#### `register_callback(product, callback, capabilities=[])`

Installs a callback for a product.  The callback will receive all payloads
dispatched by the RC subscriber, as well as periodic calls.  If this is the
first callback being registered, the RC poller is started automatically (if
`DD_REMOTE_CONFIGURATION_ENABLED` is set).

Registering a callback **does not** enable the product: the product name will
**not** appear in client payloads until `enable_product()` is called.

```python
from ddtrace.internal.remoteconfig.worker import remoteconfig_poller

callback = MyProductCallback()
remoteconfig_poller.register_callback(
    "MY_PRODUCT",
    callback,
    capabilities=[MyCapabilities.SOME_FLAG],
)
```

#### `unregister_callback(product)`

Removes the callback for a product.  The callback will no longer receive
payloads or periodic calls.  This **does not** disable the product: if
`enable_product()` was called previously, the product name will still appear in
client payloads until `disable_product()` is called.

```python
remoteconfig_poller.unregister_callback("MY_PRODUCT")
```

#### `enable_product(product)`

Adds the product name to the `products` field of client payloads sent to the
agent, signalling that this client wants to receive configurations for it.
`register_callback()` must be called first so that the agent's responses can be
dispatched to a handler.

The poller sends no requests while no product is enabled. Enabling a new product
wakes the poller up, which then waits until no new product has been enabled for
`RemoteConfigPoller._PRODUCT_COLLECTION_WINDOW` before sending a request. Each
enablement restarts that wait, so products enabled in quick succession, like
those the product manager starts on boot, are batched into a single request.

The window is a debounce, not a barrier: it does not guarantee that the first
request includes every product the product manager starts. A product enabled
after the window has expired, including while a request is in flight, wakes the
poller up again and opens a new window. Once that window expires, the poller
sends another request without waiting for the regular poll interval.

```python
remoteconfig_poller.enable_product("MY_PRODUCT")
```

#### `disable_product(product)`

Removes the product name from client payloads.  The callback, if still
registered, remains active and will continue to receive any payloads the agent
may still send for that product.

```python
remoteconfig_poller.disable_product("MY_PRODUCT")
```

#### `update_product_callback(product, callback)`

Replaces the callback for an already-registered product without affecting its
enabled/disabled state or capabilities.  Returns `True` if the product was
found, `False` otherwise.  This is primarily used after a fork, when a new
callback instance must be installed for the child process.

```python
new_callback = MyProductCallback()
remoteconfig_poller.update_product_callback("MY_PRODUCT", new_callback)
```

### Typical Lifecycle

Most products follow this pattern in their `start()` / `stop()` functions:

```python
def start():
    # 1. Register the callback so the subscriber can dispatch payloads.
    remoteconfig_poller.register_callback("MY_PRODUCT", MyProductCallback())
    # 2. Advertise the product to the agent so it starts sending configuration.
    remoteconfig_poller.enable_product("MY_PRODUCT")


def stop(join=False):
    # 1. Stop requesting configuration from the agent.
    remoteconfig_poller.disable_product("MY_PRODUCT")
    # 2. Remove the callback.
    remoteconfig_poller.unregister_callback("MY_PRODUCT")
```

A product that only needs its callback active for internal housekeeping but
does not yet want the agent to push configuration can call
`register_callback()` without `enable_product()`.

### Best Practices

1. **Keep `__call__` fast**: The subscriber thread processes all registered
   products sequentially, so a slow callback delays all others.
2. **Handle errors gracefully**: Wrap processing logic in try/except to avoid
   crashing the subscriber.
3. **Use `periodic()` for time-based operations**: `__call__` is only invoked
   when new configuration arrives; use `periodic()` for work that must happen
   every poll cycle.
4. **Thread safety**: Both `__call__` and `periodic()` run in the subscriber
   thread — protect any shared state that is also accessed from the main thread.
5. **Always pair register with unregister**: Call `unregister_callback()` (and
   `disable_product()` if applicable) in your product's `stop()` to release
   resources and stop advertising the product to the agent.


## Fork Safety

`ddtrace` runs in applications that use `os.fork()` — web servers (Gunicorn,
uWSGI), multiprocessing workers, test runners (pytest-xdist), and third-party
SDKs (e.g. Stripe's Python client under gevent). Getting fork wrong causes
duplicate traces, deadlocks, or silent data loss, so the internal machinery has
a deliberate fork-safety protocol.

### The `forksafe` module

`ddtrace.internal.forksafe` is the single registration point for all fork
hooks. It wraps `os.register_at_fork()` and exposes three main ordered
registries:

| Registry | When it runs | Typical use |
|----------|-------------|-------------|
| `_registry_before_fork` | In the parent, before `fork()` | Settle in-memory state (e.g. sampling decisions), acquire no new locks, stop threads |
| `_registry` (`after_in_child`) | In the child, after `fork()` | Reinitialize resources that cannot be shared |
| `_registry_after_parent` | In the parent, after `fork()` | Resume any work paused in `before_fork` |

In the child, `_registry_before_child_hooks` and `_registry_after_child_hooks`
run around `_registry`, and `forksafe.in_child_hook()` is true while they run.
Process managers such as Celery close inherited file descriptors after the
at-fork callbacks return, so native workers must not be rebuilt while it is
true.

The hooks of concurrent forks are serialized: the thread that runs the
before-fork hooks holds `forksafe._fork_lock` until its after-fork hooks have
completed. This relies on ddtrace threads never forking themselves.

Use the helpers to register hooks:

```python
from ddtrace.internal import forksafe

forksafe.register_before_fork(my_before_hook)
forksafe.register(my_after_child_hook)  # after_in_child
forksafe.register_after_parent(my_after_parent_hook)
```

When something must happen before and/or after all the `after_in_child` hooks
in the child (for example, deferring work until every hook has run), register a
generator function with `forksafe.register`. It becomes a wrapper around the
hooks: the code before its `yield` runs before them, in registration order, and
the code after it runs once they have all completed, in reverse order. Either
part can be empty. A wrapper must yield exactly once; one that raises before
its `yield` is skipped. Wrappers are always resumed normally: hook exceptions
are logged and are not propagated to them.

> **Careful:** wrappers are detected with `inspect.isgeneratorfunction`, which
> recognizes generator functions and bound methods or `functools.partial`
> objects of them. A callable that only *returns* a generator (a decorator
> around a generator function, an object whose `__call__` yields, a lambda) is
> registered as a plain hook instead, and none of its code runs, silently.
> Register the generator function itself.

```python
@forksafe.register
def my_child_wrapper():
    pause_something()
    yield  # the after_in_child hooks run here
    resume_something()
```

**Keep hooks non-blocking.** By the time a hook registered *after*
`ddtrace.internal.threads._before_fork` runs, all periodic threads have already
been stopped, so there are no locks held by those threads to worry about. (Hooks
registered *before* that point run while periodic threads may still be active,
so they must not assume threads have stopped.) The concern is speed: a hook that
blocks
delays the moment the child process becomes ready. Many parent processes (e.g.
pre-fork web servers) wait with a bounded timeout for a signal from the child
confirming it has started successfully. A slow hook can exhaust that timeout,
causing the parent to treat the child as failed even though nothing went wrong.

### `PeriodicThread` fork protocol (`_threads.cpp`)

`PeriodicThread` (the C extension backing `ddtrace.internal.periodic`)
**guarantees fork safety** through a two-phase protocol: all active periodic
threads are stopped before the fork, then automatically restarted in both the
parent and the child afterwards.

**Phase 1 — before fork**

Every active `PeriodicThread` is stopped cleanly. Critically, the `on_shutdown`
callback is suppressed during this stop so that writers do not flush their
queues into the child — flushing would duplicate traces already buffered in
the parent.

> **Important:** `_before_fork` calls `join()` on every active worker with no
> timeout. Blocking operations in a `periodic()` callback are fine, but they
> must use their own timeouts — an unbounded block will prevent `fork()` from
> returning until the operation completes, which can hang pre-fork servers.

**Phase 2 — after fork**

Both the parent and the child call `_after_fork()` on every thread. In the
child, restart is controlled by the `__autorestart__` attribute (default
`True`): threads that leave it `True` are restarted; threads that set it to
`False` remain stopped and must arrange their own re-initialization (see
`NativeWriter` below).

Restarts are **asynchronous** on both sides: the after-fork hooks merely call
`ThreadRestartTimer.set()`, which schedules a deferred restart once no fork has
happened for about 100 ms. In the parent, the `_after_fork(force=True)` calls
are coalesced across repeated rapid forks. In the child, the delay is meant to
keep threads from rebuilding native resources before the process manager has
closed inherited file descriptors. It is a fixed time, not a wait for the child
hooks to finish, so a hook that runs longer than that can see workers restart
while it is still running. Periodic workers are therefore not immediately
active after `fork()` returns; components that rely on metrics or flushing
right after a fork should account for this delay.

A thread stopped with `stop()` before its deferred restart, in the parent or
the child, stays stopped: the restart only runs its `on_shutdown` callback. A
`join()` called before the restart does not wait for that callback. A thread
that is running its `on_shutdown` callback when the fork starts is not
restarted.

The default `__autorestart__ = True` means that for most `PeriodicService`
subclasses **no fork-specific code is required** — the protocol handles
everything automatically.

**Periodic threads must not synchronize with each other.** Because all
periodic threads are stopped before the fork while holding their own internal
locks, any attempt to acquire a second thread's lock from within a fork hook
(or from within the thread's own shutdown path) risks a lock-ordering deadlock.
Periodic threads are therefore not allowed to synchronize among themselves;
each thread's lock must be acquired only by that thread and by the fork
machinery in a well-defined order.

### Adding new fork hooks

- Register via `forksafe` — never call `os.register_at_fork()` directly.
- Keep hooks **non-blocking** and **side-effect free** where possible.
- If your component owns a `PeriodicService` **and has an explicit child
  reinitialization path** (e.g. a `_child_after_fork` hook that recreates the
  service), set `__autorestart__ = False` to suppress the automatic restart of
  the inherited worker. Do not set this without a matching reinitialization
  path — the service will be left marked as running with no active worker.
- Never call `flush_queue()` or perform I/O in an after-child hook; flush only
  in after-parent hooks or at clean shutdown.

The full list of fork-safety and threading rules that changes must follow is in
`docs/contributing-architecture.rst`; the `architecture-review` skill checks a
change against them.


## The `sys.monitoring` Multiplexer

`sys.monitoring` (PEP 669, Python 3.12+) grants a limited number of tool IDs.
`ddtrace.internal.monitoring` claims one ID on behalf of ddtrace subsystems and
fans local events out per code object and global events out process-wide.


### The `MonitoringEventHandler` Interface

Sub-systems implement `MonitoringEventHandler` and override only the methods
they need. The multiplexer inspects which methods are overridden and enables
only the corresponding events for that handler, so an unused hook costs
nothing:

```python
from ddtrace.internal import monitoring


class MyHandler(monitoring.MonitoringEventHandler):
    def on_py_start(self, code, instruction_offset): ...

    def on_py_line(self, code, line_number):
        # Return sys.monitoring.DISABLE to vote for disabling LINE events at
        # this location; the multiplexer only forwards DISABLE to CPython
        # once every handler registered for this code object agrees.
        return None
```

Register and unregister local handlers with the handler instance as the key:

```python
handler = MyHandler()
monitoring.register(code, handler)
...
monitoring.unregister(code, handler)
```

Global handlers use the same interface without a code object:

```python
class ExceptionHandler(monitoring.MonitoringEventHandler):
    def on_exception_handled(self, code, instruction_offset, exception): ...


handler = ExceptionHandler()
monitoring.register_global(handler)
...
monitoring.unregister_global(handler)
```

Each supported global event has one owner. Registering the same handler is
idempotent; registering a different handler for an occupied event is rejected.

Global handlers that contain their own failures can use
`monitoring.register_global(handler, direct=True)`. CPython then invokes the
handler's callback directly, avoiding the Python multiplexer dispatch on every
event. Direct callbacks must handle their own exceptions and return `None`.
Ownership checks, rollback, and teardown still belong to the multiplexer. The
first registration selects the delivery mode until the event is unregistered.
Exception profiling uses this mode with its guarded Cython callback exposed as
a static method, so no additional adapter frame is added to the hot path.

The multiplexer keeps the tool claimed while registrations exist and releases
it after the final local or global registration is removed. Releasing first
disables events and removes callbacks, so another monitoring consumer can safely
reuse the scarce slot.

> [!WARNING]
> Do not call registration APIs from inside a handler method — doing so mutates
> the handler list while it is being iterated.

### Local vs. Global Events

PY_START, PY_RETURN, LINE, and Python 3.15+'s PY_UNWIND are enabled locally
per code object. EXCEPTION_HANDLED and RAISE are enabled globally only while
at least one global handler is registered for each. On Python 3.12–3.14,
PY_UNWIND is not available as a local event, so the multiplexer rejects
handlers that request it.

### `DISABLE` and `refresh()`

A `DISABLE` returned from a local event callback is sticky in CPython until
the local event set changes or `restart_events()` resets it. The multiplexer
forwards `DISABLE` only when every handler for that event requests it. A
handler must therefore tolerate repeated delivery when a sibling still needs
the event.

Because `restart_events()` is global and would clear other tools' disabled
state, the multiplexer re-arms only requested event bits by toggling those bits
off and back on. It tracks events for which the aggregate callback has returned
`DISABLE`, so a rejected request does not cause a physical re-arm. `register()`
does this automatically when a new handler shares an event that may already be
disabled. Call `monitoring.refresh(code, events)` when a handler becomes
interested in those event bits again.

### Error Isolation

LINE and global handler failures are logged and isolated so one subsystem
cannot disrupt another. PY_START, PY_RETURN, and PY_UNWIND handler failures
propagate to the monitored frame; handlers for those lifecycle events must
handle their own failures when isolation is required.
