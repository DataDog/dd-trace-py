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
Use the typed event pattern shown by `ddtrace/contrib/internal/httpx/patch.py`
and `ddtrace/contrib/internal/aiohttp/patch.py`. Read the relevant internal reference
before changing event ownership or lifecycle behavior:

- Contract locations and imports: [shared event contracts](../../../../ddtrace/internal/README.md#shared-tracing-event-contracts).
- Query adapters, security ordering, and how DBM is activated:
  [database event contracts](../../../../ddtrace/internal/README.md#database-event-contracts).
- Registration, shutdown, and manual instrumentation:
  [subscriber bundles](../../../../ddtrace/internal/README.md#subscriber-bundles) and
  [product activation](../../../../ddtrace/internal/README.md#product-activation).
- Event lifetime, exceptions, request contexts, and framework rules:
  [deferred context completion](../../../../ddtrace/internal/README.md#deferred-context-completion)
  and [web framework completion](../../../../ddtrace/internal/README.md#web-framework-completion).
- Flask and WSGI deferral through response iteration:
  [WSGI request lifecycle](../../../../ddtrace/internal/README.md#wsgi-request-lifecycle).

**`context_with_data()` + `trace_handlers.py`** (preserve where already used): Wrappers use
`with core.context_with_data(...)` to emit events that `trace_handlers.py`
listeners consume to create spans. Used by botocore,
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
| `ddtrace/internal/database.py` | `DatabaseQueryAdapter` declared by database integrations |
| `tests/*/suitespec.yml` | Test environment matrix |
| `scripts/run-tests` | Test execution interface |

Event contracts shared across integrations and products, such as the database events, go in
`ddtrace/internal/core/events/`. Integration-specific events go in `ddtrace/contrib/_events/`, and
tracing subclasses that add span fields go in `ddtrace/_trace/`.
