# Experimental OTel-backed integrations

This prototype uses upstream OpenTelemetry instrumentations and the OTel tracing
API to create native Datadog spans. Existing Datadog integrations remain available
and remain the default. Enable v2 explicitly before creating application objects.

The Datadog provider, span translation, context activation, deactivate-on-finish
behavior, sampling, aggregation, and encoding are unchanged. This does not install
an upstream tracing SDK provider or a second trace exporter.

## Install and enable

From this branch:

```sh
pip install '.[otel-instrumentation]'
```

The extra includes all five instrumentation packages without version bounds, so
the installer selects the latest compatible versions. Drivers and frameworks are
application dependencies. Individual extras are `otel-flask`, `otel-psycopg`,
`otel-kafka`, `otel-redis`, and `otel-openai`. The OpenAI extra requires Python 3.10
or newer. Keep a dependency lock for a reproducible deployment.

```python
from ddtrace.internal.opentelemetry.instrumentation import patch

patch("flask", "psycopg", "kafka", "redis", "openai")

from flask import Flask

app = Flask(__name__)
```

Calling `patch()` with no arguments discovers installed members of this five-library
sample. `discover()` lists them without enabling them. `unpatch()` removes v2
wrappers; it leaves the provider and product services running. Finish requests and
close connections, consumers, and model clients before unpatching.

Do not combine v2 with `ddtrace.auto`, `ddtrace-run`, `patch_all()`, or another
instrumentation of the same library. V2 rejects an already-enabled native or global
OTel integration. Do not enable another implementation afterward. Existing Flask
applications and connections created before bootstrap are outside this sample.

If OTel was imported earlier, set `OTEL_PYTHON_CONTEXT=ddcontextvars_context` before
that import. Bootstrap refuses to replace an existing context implementation or a
different global tracer provider. Enabled Datadog products use their existing
configuration and startup. IAST's import hooks start without invoking native
tracing's `patch_all()`.

## Product support in the draft

| Integration | Upstream instrumentation | Datadog addition |
| --- | --- | --- |
| Flask | `opentelemetry-instrumentation-flask` | Request metadata, native AppSec and IAST admission, automatic IAST sources, inbound WAF blocking. |
| Postgres / psycopg2 | `opentelemetry-instrumentation-psycopg2` | Existing SQL sink checks before existing DBM propagation. |
| Kafka / confluent-kafka | `opentelemetry-instrumentation-confluent-kafka` | Existing DSM checkpoints, pathway headers, delivery offsets, and commit tracking. |
| Redis | `opentelemetry-instrumentation-redis` | Native span classification through the upstream request hook. |
| OpenAI | `opentelemetry-instrumentation-genai-openai` | Existing AI Guard before/after events for Chat Completions and Responses `create`. |

Span processors alone cannot rewrite an outgoing query, mutate message headers,
or block a model call. Those operations use product-specific wrappers inside or
around the upstream operation. The wrappers create no replacement operation spans.
AI Guard retains its separate evaluation spans.

Security code stays in its owning product. Flask emits a deferred request-start
event after its backing span has been classified as a web span. Existing AppSec
and IAST processors subscribe to that event and finish through native span
processing. The request execution context closes after native finish callbacks.
The OTel-to-Datadog translation is not changed to move attribute application earlier.

## Local demonstration

See [the runnable demo](../../../../reproductions/otel_v2/README.md). It combines
all five integrations and the native MessagePack encoder. Regression tests are
deferred in this draft; the demo is not a replacement for a supported-version or
product conformance suite.

## Known limits

- This is an internal experimental API, not a supported drop-in replacement.
  The existing provider's context and naming differences remain. Upstream span
  creation and messaging parent/link choices are preserved.
- The product proof uses synchronous Flask, psycopg2, confluent-kafka, Redis, and
  nonstreaming OpenAI Chat Completions. Async OpenAI and Responses adapters exist,
  but need separate qualification. Streaming `create` calls explicitly raise;
  streaming convenience APIs, raw-response clients, tools, and embeddings do not
  have a qualified AI Guard enforcement path in this draft. AI Guard evaluation
  is synchronous even when an async model method is used.
- Flask AppSec receives headers, URL/query, cookies, path parameters, and response
  status/headers. Body inspection, response replacement after a WAF response
  decision, nested apps, streaming response lifetime, and RASP parity are deferred.
- Postgres samples `execute`; broader cursor factories, prepared operations,
  batch queries, asynchronous drivers, and DBM backend correlation need validation.
  Kafka serializing/deserializing clients and real broker failure scenarios also
  need qualification. Existing native DSM handlers retain their current behavior.
- Redis currently reads the SDK-only `span.name` attribute. A Redis-local tracer
  adapter supplies it while delegating creation and scopes to the unchanged
  Datadog provider. GenAI util 1.3 uses a logger-call signature removed in API 1.46;
  a module-local compatibility wrapper translates those logging arguments.
- Some product adapters use upstream internal classes. Unbounded optional
  packages can change those surfaces. The current lint dependency group and GenAI
  extras have incompatible telemetry dependency ranges, so uv resolves them as
  separate environments.
- Native product startup may add its existing security-specific wrappers. No
  existing integration is removed or globally replaced by installing an extra.
