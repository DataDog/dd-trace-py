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
