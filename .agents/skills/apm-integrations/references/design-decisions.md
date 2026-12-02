# Design Decisions

Why dd-trace-py integrations are structured the way they are.

## Patch Modules

Integrations use monkey-patching via `wrapt.wrap_function_wrapper` to intercept
library calls at runtime. Each integration registers in `ddtrace/_monkey.py`
(`PATCH_MODULES` dict) so `ddtrace.patch_all()` and `ddtrace-run` can auto-enable it.

The `_datadog_patch` flag on the module prevents double-patching. Always check
`getattr(mylib, '_datadog_patch', False)` before wrapping and set it to `True`.

## Pin System (DEPRECATED)

`Pin` attaches tracing metadata (service name, tracer) to library instances.
Many existing integrations use `Pin().onto(module)` and `Pin.get_from(instance)`.
Pin is DEPRECATED -- do NOT use it in new integrations. It remains in existing
integrations (redis, kafka, grpc, psycopg, flask, celery, etc.) but
new code should use `context_with_event` or `context_with_data` instead.

## The contrib/internal/ Split

Integration code lives in `ddtrace/contrib/internal/{name}/` (not `ddtrace/contrib/{name}/`).
Patch exports live in `patch.py`; users normally enable instrumentation via `ddtrace.patch()`.
Each integration `__init__.py` contains RST docstrings for documentation generation --
read `ddtrace/contrib/internal/anthropic/__init__.py` for an example.

## Three Standard Patterns

**`context_with_event()` + `TracingEvent`** (preferred for new integrations):
Use the typed event pattern shown by `ddtrace/contrib/internal/httpx/patch.py`
and `ddtrace/contrib/internal/aiohttp/patch.py`. Read the relevant internal reference
before changing event ownership or lifecycle behavior:

- Contract locations and imports: [shared event contracts](../../../../ddtrace/internal/README.md#shared-tracing-event-contracts).
- Query adapters, security ordering, and optional DBM hooks:
  [database event contracts](../../../../ddtrace/internal/README.md#database-event-contracts).
- Registration, shutdown, and manual instrumentation:
  [subscriber bundles](../../../../ddtrace/internal/README.md#subscriber-bundles) and
  [product activation](../../../../ddtrace/internal/README.md#product-activation).
- Event lifetime, exceptions, request contexts, and framework rules:
  [deferred context completion](../../../../ddtrace/internal/README.md#deferred-context-completion)
  and [web framework completion](../../../../ddtrace/internal/README.md#web-framework-completion).

**`context_with_data()` + `trace_handlers.py`** (preserve where already used): Wrappers use
`with core.context_with_data(...)` to emit events that `trace_handlers.py`
listeners consume to create spans. Used by botocore,
flask and django. This pattern decouples patch code from span creation.

**Pin + tracer.trace** (DEPRECATED — do not use in new code): Patch code attaches
a `Pin` to the library module/instance, wrapper functions call
`Pin.get_from(instance)` to get the tracer, then use `tracer.trace()` to create
spans directly. Still used by redis, kafka, grpc, celery, etc.

## LLM Integration Pattern

See the `llmobs-integrations` skill for LLM/AI integration architecture. This
APM guide covers the shared patch module, registration, and APM testing
workflow; LLMObs lifecycle and extraction details belong in that skill.

## Key Files

| File | Purpose |
|------|---------|
| `ddtrace/_monkey.py` | PATCH_MODULES registry |
| `ddtrace/_trace/pin.py` | Pin system (DEPRECATED for new code) |
| `ddtrace/_trace/trace_handlers.py` | Span creation for context_with_data integrations |
| `ddtrace/_trace/events.py` | TracingEvent base class |
| `ddtrace/_trace/subscribers/_base.py` | TracingSubscriber base |
| `ddtrace/internal/core/__init__.py` | Core API (context_with_data, context_with_event) |
| `ddtrace/internal/core/events.py` | Event + event_field() primitives |
| `tests/*/suitespec.yml` | Test environment matrix |
| `scripts/run-tests` | Test execution interface |
