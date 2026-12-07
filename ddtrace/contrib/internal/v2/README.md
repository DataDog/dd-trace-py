# Experimental OTel-backed integrations

This prototype uses upstream OpenTelemetry instrumentations and the OTel tracing
API to create native Datadog spans. Existing Datadog integrations remain available
and remain the default. Enable v2 explicitly before creating application objects.

The Datadog provider, span translation, context activation, deactivate-on-finish
behavior, sampling, aggregation, and encoding are unchanged. This does not install
an upstream tracing SDK provider or a second trace exporter.

## Attribute ownership and additive products

The target is to keep the OTel operation intact. Upstream instrumentation owns
its name, semantic attributes, kind, status, parent/links, and operation lifetime.
Datadog products consume that operation and add product data or enforcement that
OTel instrumentation does not provide. An adapter should read existing attributes
or pass original inputs to a product, rather than write a second Datadog alias for
the same HTTP method, URL, status, route, address, or header.

| Owner | Responsibility |
| --- | --- |
| OTel instrumentation | Operation creation, parenting, semantic attributes, status, and finish boundary. |
| Existing Datadog bridge/core | Native context/lifecycle, span storage, sampling, processing, and encoding. |
| Datadog products | Security findings and blocking, IAST sources/sinks, DBM/DSM correlation, LLMObs payloads, and other product-specific data. |

For HTTP product data, v2 Flask uses the existing helper with tracing writes disabled:

```python
set_http_meta(
    native_span,
    config.flask,
    method=request.method,
    raw_uri=request.url,
    request_headers=dict(request.headers),
    parsed_query=request.args.to_dict(flat=False),
    set_tracing_tags=False,
)
```

This mode resolves the security client IP and emits the existing
`set_http_meta_for_asm` event with the supplied request/response data. The helper
does not write HTTP attributes, configured header/query tags, scan-marker tags,
resource names, or error status. Product listeners retain their own admission,
capture, and reporting rules; they may add product metadata. Raw headers, cookies,
bodies, and parsed parameters remain product inputs, not extra tracing tags.
IAST admission and source tainting remain separate hooks.

The default `set_tracing_tags=True` preserves the full helper's existing behavior
for native integrations, including their HTTP tags and security event. The option
does not control product enablement or suppress product listeners.

This HTTP split is one step toward the target. Other adapters still set native
classification and compatibility fields for product consumers. Existing product
processors can also add reporting fields. Those writes need their own contract
review before claiming that every v2 product path preserves all OTel attributes.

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

Read the [v1/v2 event and feature audit](V1_V2_AUDIT.md) for known parity gaps.
The table below records individual feature demonstrations, rather than full v1
compatibility. Use the [migration checklist and guidelines](MIGRATION.md) when
adding another adapter.

| Integration | Upstream instrumentation | Datadog addition |
| --- | --- | --- |
| Flask | `opentelemetry-instrumentation-flask` | Request metadata, native AppSec and IAST admission, automatic IAST sources, inbound WAF blocking. |
| Postgres / psycopg2 | `opentelemetry-instrumentation-psycopg2` | Existing SQL sink checks before existing DBM propagation. |
| Kafka / confluent-kafka | `opentelemetry-instrumentation-confluent-kafka` | Existing DSM checkpoints, pathway headers, delivery offsets, and commit tracking. |
| Redis | `opentelemetry-instrumentation-redis` | Native span classification through the upstream request hook. |
| OpenAI | `opentelemetry-instrumentation-genai-openai` | Native LLMObs extraction/submission and AI Guard before/after events for Chat Completions and Responses `create`. |

### Subfeature coverage

These statuses describe this draft, not general Datadog product support.
**Demonstrated** means the local demo exercised the path and captured its native
payload or observable effect. **Not validated** means code is reused or wired,
but the demo does not establish support. **Not implemented** means the v2 product
adapter does not provide the feature. **Known gap** means the review found missing
or incorrect behavior on an existing path. None of these statuses implies backend or
production qualification.

| Product / integration | Subfeature | Status | Scope or remaining gap |
| --- | --- | --- | --- |
| Core / all five | OTel operation creation with native spans and MessagePack encoding | Demonstrated | Uses the existing Datadog provider and lifecycle. |
| Bootstrap | Explicit enablement, installed-package discovery, unpatch/repatch | Demonstrated | Only the five adapters listed above are discovered. |
| DBM / Postgres | Service and full trace correlation comments on `execute` | Demonstrated | SQL contains the native query span ID; backend correlation is not validated. |
| DBM / Postgres | Composable SQL, cursor factories, batch/prepared operations | Not validated | Existing injector is reused; demo uses one ordinary synchronous cursor. |
| AppSec / Postgres | SQL RASP original-query inspection and blocking | Not implemented | V2 omits typed `db.query`; the IAST `db_query_check` event does not replace it. |
| DSM / Kafka | Produce/consume checkpoints and pathway header propagation | Demonstrated | Uses a librdkafka mock cluster and the existing DSM handlers. |
| DSM / Kafka | Delivery offsets and synchronous explicit commit tracking | Demonstrated | Local offset statistics are captured. |
| DSM / Kafka | Cluster-qualified pathway and offset attribution | Not implemented | V2 does not supply the cluster ID expected by the existing handlers. |
| DSM / Kafka | Auto-commit, retries, failures, rebalances, serializing clients | Not validated | Real-broker and alternate-client qualification remains. |
| AppSec / Flask | Header-based WAF detection and inbound 403 blocking | Demonstrated | A synthetic rule returns 403 before the handler runs. |
| AppSec / Flask | Redirect block action | Known gap | V2 returns the configured redirect status without `Location`. |
| AppSec / Flask | URL/query, cookies, path parameters, response status/headers | Not validated | Metadata is wired; inspection of each address is not demonstrated. |
| AppSec / Flask | Request/response body inspection, response replacement, RASP parity | Not implemented | Requires additional lifecycle and product hooks. |
| IAST / Flask + Postgres | Automatic HTTP query source, string propagation, SQL-injection sink | Demonstrated | The existing IAST machinery reports a finding on the request span. |
| IAST / Flask | View path-argument taint; response/debugger stacktrace-leak hooks | Not implemented | The required v1 view/finalization/debugger events are absent. |
| IAST | Other sources, sinks, vulnerability types, async drivers | Not validated | This is not an IAST parity audit. |
| Flask discovery | Endpoint collection and Code Origin handler registration | Not implemented | V2 does not replace the v1 route collector or entrypoint notification. |
| Redis | Native classification for individual commands | Demonstrated | No additional DBM, DSM, or security adapter is provided for Redis. |
| Redis | Pipeline classification and native command row counts | Known gap | Upstream pipeline paths omit the request hook; v2 also omits native post-command events. |
| AI Guard / OpenAI | Prompt evaluation, output evaluation, prompt/output DENY enforcement | Demonstrated | Nonstreaming Chat and Responses `create` are wired; DENY examples use Chat. |
| AI Guard / OpenAI | Async calls | Demonstrated | Evaluation still blocks synchronously in the async method. |
| AI Guard / OpenAI | Streaming enforcement | Not implemented | Streaming `create` is rejected. Other streaming APIs are outside the product adapter. |
| AI Guard / OpenAI | Hosted tools/MCP approval flows | Not validated | Existing event handlers are reused; no v2 parity claim for these flows. |
| LLMObs / OpenAI | Nonstreaming Chat Completions and Responses `create`, sync and async | Demonstrated | Annotates the upstream operation's existing native span. |
| LLMObs / OpenAI | Other APIs, richer content, alternate providers, transport options | See below | Upstream tracing alone does not imply LLMObs support. |

### OpenAI LLMObs details

Enable LLMObs through its existing configuration before calling v2 `patch()`:

```sh
DD_LLMOBS_ENABLED=true DD_SERVICE=my-model-app python app.py
```

Use the existing LLMObs Agent or agentless configuration for delivery. Bootstrap
prevents LLMObs from also auto-patching a library selected for v2. Enabling LLMObs
may still activate its existing hooks for other libraries. With LLMObs disabled,
OTel operation spans and AI Guard continue to work, without LLMObs payloads.

LLMObs captures message content using its native extraction rules when enabled.
This is independent of upstream OTel's message-content capture setting. Review
LLMObs data capture settings before enabling it for real traffic.

| LLMObs subfeature | Status | Details |
| --- | --- | --- |
| Chat input/output messages and roles | Demonstrated | Nonstreaming `chat.completions.create`, sync and async. |
| Iterable/generator message content | Known gap | The wire payload is correct, but LLMObs can capture a generator string instead of its text parts. |
| Responses input/output messages | Demonstrated | Nonstreaming `responses.create`, sync and async. |
| Requested and returned model names | Demonstrated | Returned model wins when available. |
| Model provider detection | Not validated | Reuses native URL-based detection. The loopback fixture correctly reports `unknown`; OpenAI/Azure endpoints are not exercised. |
| Input, output, and total tokens | Demonstrated | Reuses native usage extraction for Chat and Responses. |
| Cached input and reasoning output tokens | Demonstrated | Synthetic Chat usage supplies both breakdowns. |
| Request metadata and response finish reason | Demonstrated | Chat temperature and `finish_reason` are captured; other parameters use the native extractor. |
| Tool definitions and returned function calls | Demonstrated | Chat fixture includes a tool schema, name, ID, and parsed arguments. Tool execution is not instrumented by this adapter. |
| Tool results in input, Responses tools, media content | Not validated | Native extraction is reused; these payload shapes are not exercised. |
| Parent correlation to an LLMObs workflow | Demonstrated | Child payloads share the workflow trace ID and refer to its span ID. |
| Model exceptions and denied output | Demonstrated | Native error status is preserved. Inputs remain available on failures; a denied response retains output and usage. Full exception-detail parity is not established. |
| Denied prompt | Demonstrated | The model is never called and no model LLMObs span is submitted. The AI Guard evaluation span remains. |
| Native payload preparation and encoding | Demonstrated | LLMObs data rides the same native APM span through the existing processor and encoder. |
| Native LLMObs shadow usage/model tags with LLMObs disabled | Not implemented | V2's product admission returns before the shared shadow-tag path. OTel attributes may still be present. |
| Agentless delivery, backend ingestion, sampling/routing policies, sessions and evaluations | Not validated | Existing LLMObs services are reused; no new transport or policy implementation is added. |
| Proxy model classification, Azure OpenAI, other OpenAI-compatible providers | Not validated | Reuses native classification rules; provider-specific behavior needs qualification. |
| Streaming `create` | Not implemented | Explicitly raises `NotImplementedError` before the model call. |
| `parse`, streaming convenience methods, raw-response clients, background/retrieved Responses | Not implemented | No dedicated v2 LLMObs lifecycle adapter. Do not infer support from an upstream span. |
| Embeddings, legacy Completions, Realtime, image/audio APIs | Not implemented | Outside the v2 product adapter's two operation families. Upstream may still trace some of these APIs. |

The OpenAI adapter installs a product hook inside the upstream request wrapper.
It classifies the existing backing span after OTel starts it, then reuses native
OpenAI LLMObs extraction before OTel finishes it. Native finish processing prepares
and routes the payload. It does not create or finish a second model span. AI Guard
output evaluation also runs before the upstream span ends, so a denied output
marks that operation as failed while preserving its response data.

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
  nonstreaming OpenAI Chat Completions and Responses, including async OpenAI calls.
  Concurrent tasks, cancellation, and provider-specific behavior need qualification.
  Streaming `create` calls explicitly raise;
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
