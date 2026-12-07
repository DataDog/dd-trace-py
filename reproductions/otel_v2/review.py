"""Compare a focused v1/v2 behavior in a fresh process using local fixtures."""

import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("mode", choices=("v1", "v2"))
parser.add_argument("case", choices=("redis", "flask-redirect", "openai-iterable"))
parser.add_argument("--output", type=Path)
arguments = parser.parse_args()
workspace = TemporaryDirectory(prefix="otel-v2-review-")
os.environ.update(
    DD_INSTRUMENTATION_TELEMETRY_ENABLED="false",
    DD_REMOTE_CONFIGURATION_ENABLED="false",
    DD_TRACE_AGENT_URL="http://127.0.0.1:9",
    DD_SERVICE="otel-v2-review",
    DD_TRACE_SAMPLE_RATE="1",
    DD_APPSEC_ENABLED="true" if arguments.case == "flask-redirect" else "false",
    DD_IAST_ENABLED="false",
    DD_AI_GUARD_ENABLED="false",
    DD_LLMOBS_ENABLED="true" if arguments.case == "openai-iterable" else "false",
    DD_LLMOBS_AGENTLESS_ENABLED="false",
)
integration = {"redis": "redis", "flask-redirect": "flask", "openai-iterable": "openai"}[arguments.case]
if arguments.case == "flask-redirect":
    rules = json.loads(Path(__file__).with_name("rules.json").read_text())
    rules["actions"] = [
        {
            "id": "block",
            "type": "redirect_request",
            "parameters": {"status_code": 302, "location": "https://example.invalid/blocked"},
        }
    ]
    rules_path = Path(workspace.name) / "rules.json"
    rules_path.write_text(json.dumps(rules))
    os.environ["DD_APPSEC_RULES"] = str(rules_path)

# Select instrumentation before constructing any application objects.
if arguments.mode == "v2":
    from ddtrace.internal.opentelemetry.instrumentation import patch as otel_patch

    otel_patch(integration)
else:
    from ddtrace import patch as native_patch

    if arguments.case == "flask-redirect":
        from ddtrace.internal.products import manager

        manager.run_protocol()
    native_patch(**{integration: True})

from ddtrace import tracer  # noqa: E402
from ddtrace._trace.processor import TraceProcessor  # noqa: E402
from ddtrace.llmobs import LLMObs  # noqa: E402


class Capture(TraceProcessor):
    def __init__(self) -> None:
        self.spans: list[Any] = []

    def process_trace(self, trace: list[Any]) -> None:
        self.spans.extend(trace)


capture = Capture()
tracer.configure(trace_processors=[capture])
result: dict[str, Any] = {"mode": arguments.mode, "case": arguments.case}
try:
    if arguments.case == "redis":
        import fakeredis

        cache = fakeredis.FakeRedis()
        try:
            cache.set("one", "1")
            cache.get("one")
            pipeline = cache.pipeline()
            pipeline.set("two", "2")
            pipeline.get("two")
            result["pipeline_result"] = [
                value.decode() if isinstance(value, bytes) else value for value in pipeline.execute()
            ]
            result["spans"] = [
                {
                    "name": span.name,
                    "resource": span.resource,
                    "type": span.span_type,
                    "component": span.get_tag("component"),
                    "rowcount": span.get_metric("db.row_count"),
                }
                for span in capture.spans
            ]
        finally:
            cache.close()
    elif arguments.case == "flask-redirect":
        import flask

        app = flask.Flask(__name__)
        calls: list[str] = []

        def handler() -> str:
            calls.append("called")
            return "allowed"

        app.add_url_rule("/", view_func=handler)
        with app.test_client() as client:
            response = client.get("/", headers={"User-Agent": "v2-block-me"})
        result.update(
            status=response.status_code,
            location=response.headers.get("Location"),
            body=response.data.decode(),
            handler_calls=calls,
        )
    else:
        import httpx
        import openai

        if arguments.mode == "v1":
            LLMObs.enable(integrations_enabled=False, agent_service="otel-v2-review")
        wire: list[Any] = []

        def transport(request: httpx.Request) -> httpx.Response:
            wire.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "id": "local-completion",
                    "object": "chat.completion",
                    "created": 0,
                    "model": "local-model",
                    "choices": [
                        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "output"}}
                    ],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                },
            )

        with openai.OpenAI(
            api_key="local-dummy", http_client=httpx.Client(transport=httpx.MockTransport(transport))
        ) as model:
            model.chat.completions.create(
                model="local-model",
                messages=[{"role": "user", "content": ({"type": "text", "text": text} for text in ("alpha", "beta"))}],
            )
        spans = [span for span in capture.spans if span.get_tag("component") == "openai"]
        result.update(wire=wire, llmobs_input=spans[0]._get_struct_tag("_llmobs")["meta"]["input"])
    serialized = json.dumps(result, indent=2) + "\n"
    if arguments.output is not None:
        arguments.output.parent.mkdir(parents=True, exist_ok=True)
        arguments.output.write_text(serialized)
    print(serialized, end="")
finally:
    tracer.shutdown()
    if LLMObs.enabled:
        LLMObs.disable()
    workspace.cleanup()
