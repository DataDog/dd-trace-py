"""Local v2 integration demo; requires a disposable PostgreSQL database."""

import argparse
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
import time
from typing import Any
from uuid import uuid4


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--postgres-dsn", required=True)
parser.add_argument("--output", type=Path, default=Path("v2-output"))
arguments = parser.parse_args()
arguments.output.mkdir(parents=True, exist_ok=True)
http_paths: list[str] = []


class LocalServices(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        data = b'{"version":"7.85.0","endpoints":["/debugger/v1/input"]}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        http_paths.append(self.path)
        content = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == "/guard/evaluate":
            messages = json.loads(content)["data"]["attributes"]["messages"]
            deny = any("deny-example" in str(message.get("content")) for message in messages)
            response = {
                "data": {
                    "attributes": {
                        "action": "DENY" if deny else "ALLOW",
                        "is_blocking_enabled": True,
                        "reason": "synthetic local verdict",
                    }
                }
            }
        elif self.path == "/v1/chat/completions":
            response = {
                "id": "chatcmpl-local",
                "object": "chat.completion",
                "created": 0,
                "model": "local-model",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": "local response",
                        },
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }
        else:
            response = {}
        data = json.dumps(response).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


server = ThreadingHTTPServer(("127.0.0.1", 0), LocalServices)
threading.Thread(target=server.serve_forever, daemon=True).start()
endpoint = "http://127.0.0.1:" + str(server.server_port)
os.environ.update(
    DD_TRACE_AGENT_URL=endpoint,
    DD_INSTRUMENTATION_TELEMETRY_ENABLED="false",
    DD_REMOTE_CONFIGURATION_ENABLED="false",
    DD_DATA_STREAMS_ENABLED="true",
    DD_DBM_PROPAGATION_MODE="full",
    DD_IAST_ENABLED="true",
    DD_IAST_REQUEST_SAMPLING="100",
    DD_IAST_DEDUPLICATION_ENABLED="false",
    DD_APPSEC_ENABLED="true",
    DD_APPSEC_RULES=str(Path(__file__).with_name("rules.json")),
    DD_AI_GUARD_ENABLED="true",
    DD_AI_GUARD_ENDPOINT=endpoint + "/guard",
    DD_API_KEY="local-dummy",
    DD_APP_KEY="local-dummy",
    DD_SERVICE="otel-v2-demo",
    _DD_TRACE_STATS_WRITER_INTERVAL="3600",
    _DD_IAST_PATCH_MODULES="queries",
)

from ddtrace.internal.opentelemetry.instrumentation import patch  # noqa: E402


patch()

import confluent_kafka  # noqa: E402
import fakeredis  # noqa: E402
import flask  # noqa: E402
from openai import OpenAI  # noqa: E402
import psycopg2  # noqa: E402
from queries import select_value  # noqa: E402

from ddtrace import tracer  # noqa: E402
from ddtrace._trace.processor import TraceProcessor  # noqa: E402
from ddtrace.aiguard import AIGuardAbortError  # noqa: E402
from ddtrace.internal.datastreams import data_streams_processor  # noqa: E402
from ddtrace.internal.encoding import MsgpackEncoderV04  # noqa: E402


class Capture(TraceProcessor):
    def __init__(self) -> None:
        self.traces: list[list[Any]] = []

    def process_trace(self, trace: list[Any]) -> None:
        self.traces.append(list(trace))


capture = Capture()
tracer.configure(trace_processors=[capture])
cache = fakeredis.FakeRedis()
model = OpenAI(base_url=endpoint + "/v1", api_key="local-dummy", max_retries=0)
app = flask.Flask(__name__)
queries: list[str] = []
handler_calls: list[str] = []


@app.get("/work")
def work() -> dict[str, Any]:
    handler_calls.append("work")
    value = flask.request.args["value"]
    with psycopg2.connect(arguments.postgres_dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute(select_value(value))
            selected = cursor.fetchone()[0]
            queries.append(cursor.query.decode())
    cache.set("value", selected)
    return {"value": cache.get("value").decode()}


@app.get("/model")
def completion() -> dict[str, Any]:
    handler_calls.append("model")
    try:
        result = model.chat.completions.create(
            model="local-model", messages=[{"role": "user", "content": flask.request.args["prompt"]}]
        )
    except AIGuardAbortError:
        flask.abort(403)
    return {"content": result.choices[0].message.content}


try:
    with app.test_client() as client:
        work_response = client.get("/work?value=example")
        calls_before_block = len(handler_calls)
        blocked = client.get("/work?value=blocked", headers={"User-Agent": "v2-block-me"})
        blocked_before_handler = len(handler_calls) == calls_before_block
        allowed = client.get("/model?prompt=allow-example")
        guard_blocked = client.get("/model?prompt=deny-example").status_code == 403

    producer = confluent_kafka.Producer({"test.mock.num.brokers": 1, "log_level": 0})
    brokers = producer.list_topics(timeout=5).brokers.values()
    bootstrap = ",".join(f"{broker.host}:{broker.port}" for broker in brokers)
    delivered: list[int] = []
    producer.produce("v2-demo", value=b"example", on_delivery=lambda error, message: delivered.append(message.offset()))
    producer.flush(5)
    consumer = confluent_kafka.Consumer(
        {
            "bootstrap.servers": bootstrap,
            "group.id": "v2-demo-" + uuid4().hex,
            "auto.offset.reset": "earliest",
            "enable.auto.commit": False,
        }
    )
    message = None
    try:
        consumer.subscribe(["v2-demo"])
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            candidate = consumer.poll(0.5)
            if candidate is not None and candidate.error() is None:
                message = candidate
                consumer.commit(message=message, asynchronous=False)
                break
    finally:
        consumer.close()
        producer.flush(5)

    processor = data_streams_processor()
    buckets = list(processor._buckets.values()) if processor is not None else []
    spans = [span for trace in capture.traces for span in trace]
    encoder = MsgpackEncoderV04(1 << 22, 1 << 22)
    for trace in capture.traces:
        encoder.put(trace)
    payloads = encoder.encode() or []
    for index, (payload, count) in enumerate(payloads):
        (arguments.output / f"native-traces-{index}.msgpack").write_bytes(payload)
    observations = {
        "work_status": work_response.status_code,
        "work_result": work_response.json,
        "dbm_query": queries,
        "appsec_status": blocked.status_code,
        "appsec_blocked_before_handler": blocked_before_handler,
        "ai_guard_allow_status": allowed.status_code,
        "ai_guard_denied": guard_blocked,
        "local_http_paths": http_paths,
        "kafka_deliveries": delivered,
        "kafka_headers": [key for key, value in message.headers()] if message else [],
        "dsm_pathways": sum(len(bucket.pathway_stats) for bucket in buckets),
        "dsm_produce_offsets": sum(len(bucket.latest_produce_offsets) for bucket in buckets),
        "dsm_commit_offsets": sum(len(bucket.latest_commit_offsets) for bucket in buckets),
        "native_encoded_bytes": sum(len(payload) for payload, count in payloads),
        "spans": [
            {
                "name": span.name,
                "span_id": span.span_id,
                "parent_id": span.parent_id,
                "trace_id": span.trace_id,
                "component": span.get_tag("component"),
                "type": span.span_type,
                "iast": span._get_struct_tag("iast"),
                "appsec": span.get_tag("appsec.event"),
                "ai_guard": span.get_tag("ai_guard.action"),
                "pathway": span.get_tag("pathway.hash"),
            }
            for span in spans
        ],
    }
    (arguments.output / "observations.json").write_text(json.dumps(observations, indent=2) + "\n")
    print(json.dumps({key: value for key, value in observations.items() if key != "spans"}, indent=2))
finally:
    processor = data_streams_processor()
    if processor is not None:
        processor.periodic()
    model.close()
    tracer.shutdown(timeout=1)
    server.shutdown()
    server.server_close()
