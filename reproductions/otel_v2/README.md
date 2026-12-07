# OTel v2 integration demo

Install from the repository root, then run from this directory:

```sh
pip install '.[otel-instrumentation]' flask psycopg2-binary confluent-kafka redis fakeredis openai
cd reproductions/otel_v2
python demo.py --postgres-dsn 'dbname=postgres host=127.0.0.1 port=5432 user=postgres'
python demo.py --openai-details --postgres-dsn 'dbname=postgres host=127.0.0.1 port=5432 user=postgres'
python demo.py --openai-details --disable-llmobs --postgres-dsn 'dbname=postgres host=127.0.0.1 port=5432 user=postgres'
```

Use a disposable PostgreSQL database. The demo deliberately concatenates a
synthetic HTTP input into a SELECT statement so IAST can detect the SQL sink.
There are no writes to PostgreSQL. Run from this directory so IAST can report
application source locations relative to the working directory.

The script enables the five v2 adapters, the existing product flags, and IAST
propagation before importing the query module. It uses a Flask test client,
an in-memory Redis implementation, librdkafka's local mock broker cluster, and
loopback HTTP fixtures for the model, AI Guard verdicts, and Agent requests.
LLMObs is enabled unless `--disable-llmobs` is passed. No real model, AI Guard
service, or Datadog credentials are used.

It prints the application result, actual SQL with DBM comments, WAF block status,
AI Guard outcome, Kafka header names and DSM counters. `v2-output/` contains
`observations.json` and native Datadog MessagePack payloads. Trace processors capture
spans before export; the native encoder serializes those native span objects.
Each span's `llmobs` field contains its prepared LLMObs structure when present.

`--openai-details` adds synchronous and asynchronous Chat and Responses calls,
a function-call response with cached/reasoning usage, a model error, and an output
denied by AI Guard. The extra calls run inside one native LLMObs workflow when
LLMObs is enabled. Compare the enabled and disabled runs: both preserve the model
error and output DENY, but only the enabled run has LLMObs payloads. All model and
Guard responses are synthetic, so this checks adapter behavior rather than a
provider's production response contract.

Expected observations are a successful work request, one SQL-injection finding
on its native request span, a 403 before the WAF-blocked handler runs, a successful
allowed model call, a denied model call that never reaches the model fixture,
DSM pathway headers, and produce/commit offset statistics. These are local feature
demonstrations, not backend acceptance or a formal regression suite.

## Validation snapshot

The local run used Python 3.12.8, the published ddtrace 4.18.0rc1 native wheel
with the draft's Python files overlaid, OTel API 1.46.0, standard instrumentations
0.67b0, and GenAI OpenAI instrumentation 1.3b0. A full native source build and
backend validation have not been performed.

The run returned the selected PostgreSQL value, injected its native database span
ID into the SQL comment, and attached one SQL-injection finding to the request.
The WAF returned 403 without entering the blocked handler. AI Guard recorded two
ALLOW evaluations and one DENY, with only the allowed request reaching the model
fixture. Kafka carried the pathway header and recorded two pathway edges plus
produce and commit offset statistics. The basic run captured 20 native spans.
The detailed LLMObs run captured 38, with seven model payloads and one workflow
payload. Its seven model calls created seven upstream operation spans, without
duplicate native model spans. Native v0.4 MessagePack preserved the LLMObs
structures, workflow parent IDs, usage, tool definitions/calls, and metadata,
alongside the IAST structure, AppSec event, AI Guard verdicts, and pathway hashes.
The model exception and denied output set native error status. The disabled
control produced no LLMObs structures.

The loopback Agent fixture is incomplete. A debugger compatibility warning can
appear; it does not qualify debugger support or backend product discovery.

## Review reproductions

`review.py` compares three specific differences found in the
[v1/v2 audit](../../ddtrace/contrib/internal/v2/V1_V2_AUDIT.md).
Use the same installed environment for both modes and run each command as a fresh
process from this directory. These cases do not need PostgreSQL or a Kafka broker.

```sh
python review.py v1 redis --output /tmp/v1-redis.json
python review.py v2 redis --output /tmp/v2-redis.json
python review.py v1 flask-redirect --output /tmp/v1-flask.json
python review.py v2 flask-redirect --output /tmp/v2-flask.json
python review.py v1 openai-iterable --output /tmp/v1-openai.json
python review.py v2 openai-iterable --output /tmp/v2-openai.json
```

| Case | V1 observation | V2 observation at the audited revision |
| --- | --- | --- |
| Redis | GET has `db.row_count=1`; pipeline span has Redis component/type. | Row count is absent; pipeline component/type are absent. Application values match. |
| Flask redirect | Synthetic WAF action returns 302 with `Location: https://example.invalid/blocked`. | Returns 302 without `Location`. Both modes skip the handler. |
| OpenAI iterable | Mock wire contains `alpha`/`beta`; LLMObs input contains both text parts. | Mock wire is identical; LLMObs input contains a generator object string. |

The Redis case uses fakeredis. Flask uses the native WAF with a synthetic local
rule. OpenAI uses an HTTPX mock transport, with no model network request. Trace
processors retain native spans and stop APM export. The script sets product flags
for its selected case and points Agent requests at an unused loopback port; it
uses no real credentials. Generator object addresses are nondeterministic and
should not be compared literally. These are review examples, not regression tests
or evidence of full parity. See the audit for source-only findings and open coverage.

### Source inventory

[event-inventory.json](event-inventory.json) records 79 curated source files,
their hashes, and 314 syntactic dispatch/context/listener call sites at the audited
revision. It is a search aid, not 314 distinct events or a dependency graph.
The audit resolves dynamic names, typed lifecycle phases, listeners, and reachable
branches manually. Other reviewed product files are described in its source scope.

To repeat the inventory from the repository root with Python 3.9 or newer:

```sh
python reproductions/otel_v2/inventory_events.py --output /tmp/event-inventory.json
```

The source list is intentionally fixed for this one-shot review. When comparing a
different source tree, use `--root /path/to/checkout`, record its revision, and
review the file list again. Matching search output is not evidence of feature parity.

## HTTP metadata ownership

From this directory, run:

```sh
python http_meta_demo.py
```

The example creates a span through the OTel API and calls
`set_http_meta(..., set_tracing_tags=False)` for synthetic request and response
data. It enables native header capture and client-IP resolution to check that
neither causes tracing writes in this mode. A local listener captures the existing
security event. Expected output reports unchanged span metadata, two events, and
the resolved forwarded address `8.8.8.8`.

Products are disabled in this focused example to isolate the helper's writes.
The combined `demo.py` separately exercises the real native product listeners.
See the [ownership contract](../../ddtrace/contrib/internal/v2/README.md#attribute-ownership-and-additive-products)
for product reporting and compatibility fields outside this helper.

For this change, a local comparison of the default helper against the previous
source matched tags, metrics, resource/error state, event data, and tag state at
dispatch for statuses 200, 404, 503, and invalid text, with both native semantics
modes. The repository HTTP unit-test run was attempted through `scripts/run-tests`
but stopped while Docker created its volume with a host I/O error; it did not
execute the unit tests. Validation used the published RC native wheel with the
modified Python sources overlaid, rather than a clean native source build.
