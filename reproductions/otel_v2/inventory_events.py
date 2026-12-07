"""Create a curated syntactic event-search inventory; this is not a dependency graph."""

import argparse
import ast
import hashlib
import json
from pathlib import Path
import subprocess


SOURCE_PATHS = [
    "ddtrace/_trace/http_meta.py",
    "ddtrace/_trace/propagation.py",
    "ddtrace/_trace/subscribers/_base.py",
    "ddtrace/_trace/subscribers/kafka.py",
    "ddtrace/_trace/subscribers/llm.py",
    "ddtrace/_trace/subscribers/messaging.py",
    "ddtrace/_trace/trace_handlers.py",
    "ddtrace/aiguard/_listener.py",
    "ddtrace/appsec/_contrib/dbapi/subscribers.py",
    "ddtrace/appsec/_contrib/flask/__init__.py",
    "ddtrace/appsec/_contrib/openai/handlers.py",
    "ddtrace/appsec/_iast/_handlers.py",
    "ddtrace/appsec/_iast/_listener.py",
    "ddtrace/contrib/_events/__init__.py",
    "ddtrace/contrib/_events/aws_durable.py",
    "ddtrace/contrib/_events/aws_sdk_bedrock_runtime.py",
    "ddtrace/contrib/_events/dbapi.py",
    "ddtrace/contrib/_events/exception.py",
    "ddtrace/contrib/_events/http.py",
    "ddtrace/contrib/_events/http_client.py",
    "ddtrace/contrib/_events/kafka.py",
    "ddtrace/contrib/_events/llm.py",
    "ddtrace/contrib/_events/messaging.py",
    "ddtrace/contrib/_events/molten.py",
    "ddtrace/contrib/_events/openai_realtime.py",
    "ddtrace/contrib/_events/ray.py",
    "ddtrace/contrib/_events/subprocess.py",
    "ddtrace/contrib/_events/web_framework.py",
    "ddtrace/contrib/dbapi.py",
    "ddtrace/contrib/dbapi_async.py",
    "ddtrace/contrib/internal/flask/__init__.py",
    "ddtrace/contrib/internal/flask/patch.py",
    "ddtrace/contrib/internal/flask/wrappers.py",
    "ddtrace/contrib/internal/kafka/__init__.py",
    "ddtrace/contrib/internal/kafka/patch.py",
    "ddtrace/contrib/internal/openai/__init__.py",
    "ddtrace/contrib/internal/openai/_constants.py",
    "ddtrace/contrib/internal/openai/_endpoint_hooks.py",
    "ddtrace/contrib/internal/openai/_realtime.py",
    "ddtrace/contrib/internal/openai/patch.py",
    "ddtrace/contrib/internal/openai/utils.py",
    "ddtrace/contrib/internal/psycopg/__init__.py",
    "ddtrace/contrib/internal/psycopg/async_connection.py",
    "ddtrace/contrib/internal/psycopg/async_cursor.py",
    "ddtrace/contrib/internal/psycopg/connection.py",
    "ddtrace/contrib/internal/psycopg/cursor.py",
    "ddtrace/contrib/internal/psycopg/extensions.py",
    "ddtrace/contrib/internal/psycopg/patch.py",
    "ddtrace/contrib/internal/redis/__init__.py",
    "ddtrace/contrib/internal/redis/asyncio_patch.py",
    "ddtrace/contrib/internal/redis/patch.py",
    "ddtrace/contrib/internal/redis_utils.py",
    "ddtrace/contrib/internal/trace_utils.py",
    "ddtrace/contrib/internal/v2/__init__.py",
    "ddtrace/contrib/internal/v2/_utils.py",
    "ddtrace/contrib/internal/v2/flask/__init__.py",
    "ddtrace/contrib/internal/v2/flask/patch.py",
    "ddtrace/contrib/internal/v2/kafka/__init__.py",
    "ddtrace/contrib/internal/v2/kafka/patch.py",
    "ddtrace/contrib/internal/v2/openai/__init__.py",
    "ddtrace/contrib/internal/v2/openai/patch.py",
    "ddtrace/contrib/internal/v2/psycopg/__init__.py",
    "ddtrace/contrib/internal/v2/psycopg/patch.py",
    "ddtrace/contrib/internal/v2/redis/__init__.py",
    "ddtrace/contrib/internal/v2/redis/patch.py",
    "ddtrace/contrib/internal/wsgi/wsgi.py",
    "ddtrace/internal/core/__init__.py",
    "ddtrace/internal/core/span_lifecycle.py",
    "ddtrace/internal/datastreams/kafka.py",
    "ddtrace/internal/opentelemetry/context.py",
    "ddtrace/internal/opentelemetry/instrumentation.py",
    "ddtrace/internal/opentelemetry/span.py",
    "ddtrace/internal/opentelemetry/trace.py",
    "ddtrace/llmobs/_contrib/openai/__init__.py",
    "ddtrace/llmobs/_integrations/openai.py",
    "ddtrace/llmobs/_integrations/utils.py",
    "ddtrace/llmobs/_llmobs.py",
    "ddtrace/llmobs/_subscribers.py",
    "ddtrace/propagation/_database_monitoring.py",
]
CALLS = {
    "core.dispatch",
    "core.dispatch_with_results",
    "core.dispatch_event",
    "dispatch",
    "dispatch_event",
    "core.context_with_data",
    "core.context_with_event",
    "core.on",
    "core.reset_listeners",
}
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--root", type=Path, default=Path.cwd())
parser.add_argument("--output", type=Path, default=Path("event-inventory.json"))
arguments = parser.parse_args()
root = arguments.root.resolve()
entries = []
files = []
for name in SOURCE_PATHS:
    path = root / name
    source = path.read_text()
    files.append({"path": name, "sha256": hashlib.sha256(source.encode()).hexdigest()})
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        function = ast.unparse(node.func)
        if function not in CALLS:
            continue
        item = {
            "path": name,
            "line": node.lineno,
            "call": function,
            "event_expression": ast.unparse(node.args[0]) if node.args else None,
            "arguments": [ast.unparse(a) for a in node.args[1:]],
            "keywords": {k.arg: ast.unparse(k.value) for k in node.keywords if k.arg},
        }
        if (
            function == "core.context_with_data"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            item["generated_events"] = ["context.started." + node.args[0].value, "context.ended." + node.args[0].value]
        entries.append(item)
sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
result = {
    "sha": sha,
    "scope": (
        "Curated syntactic search inventory, not all distinct events or a complete transitive dependency graph. "
        "Shared files contain unrelated branches. Resolve dynamic expressions, typed events, aliases and "
        "reachability manually using the audit."
    ),
    "files": files,
    "entries": entries,
}
arguments.output.write_text(json.dumps(result, indent=2) + "\n")
print(f"{len(files)} curated source files; {len(entries)} syntactic call sites")
