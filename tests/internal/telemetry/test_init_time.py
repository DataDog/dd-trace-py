import http.server
import json
import os
import subprocess
import sys
import threading
from unittest import mock

from ddtrace._monkey import _patch_all
from ddtrace._trace.tracer import Tracer
from ddtrace.internal.native import MetricNamespace
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE
from ddtrace.internal.telemetry.metrics import _native_metric_enums


def test_general_namespace_native_mapping():
    assert TELEMETRY_NAMESPACE.GENERAL.value == "general"
    assert _native_metric_enums()["namespace"][TELEMETRY_NAMESPACE.GENERAL] == MetricNamespace.general


def test_patch_all_records_init_time():
    with (
        mock.patch("ddtrace._monkey.patch"),
        mock.patch("ddtrace._monkey.telemetry.telemetry_writer.add_distribution_metric") as add_dist,
    ):
        _patch_all()

    add_dist.assert_called_once()
    namespace, name, value, tags = add_dist.call_args.args
    assert namespace is TELEMETRY_NAMESPACE.GENERAL
    assert name == "init_time"
    assert isinstance(value, float)
    assert value > 0
    assert tags == (("component", "patch_all"),)


def test_global_tracer_init_records_init_time():
    prev_instance = Tracer._instance
    Tracer._instance = None
    tracer = None
    try:
        with mock.patch("ddtrace._trace.tracer.telemetry_writer.add_distribution_metric") as add_dist:
            tracer = Tracer()

        add_dist.assert_called_once()
        namespace, name, value, tags = add_dist.call_args.args
        assert namespace is TELEMETRY_NAMESPACE.GENERAL
        assert name == "init_time"
        assert isinstance(value, float)
        assert value > 0
        assert tags == (("component", "tracer"),)
    finally:
        if tracer is not None:
            tracer.shutdown()
        Tracer._instance = prev_instance


def test_subclass_tracer_does_not_record_init_time():
    class SubTracer(Tracer):
        pass

    prev_instance = Tracer._instance
    Tracer._instance = None
    sub = None
    try:
        with mock.patch("ddtrace._trace.tracer.telemetry_writer.add_distribution_metric") as add_dist:
            sub = SubTracer()

        add_dist.assert_not_called()
    finally:
        if sub is not None:
            sub.shutdown()
        Tracer._instance = prev_instance


def test_import_and_patch_all_record_exact_positive_ms_values():
    script = """
import importlib.abc
import json
import sys

recorded = []

class _WrapTelemetryWriterFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname != "ddtrace.internal.telemetry.writer":
            return None
        sys.meta_path.remove(self)
        spec = importlib.util.find_spec(fullname)
        orig_exec = spec.loader.exec_module

        def wrapped_exec(module):
            orig_exec(module)
            orig_add = module.TelemetryWriter.add_distribution_metric

            def spy(self, namespace, name, value, tags=None):
                recorded.append({
                    "namespace": namespace.value,
                    "name": name,
                    "value": value,
                    "tags": [list(t) for t in (tags or ())],
                })
                return orig_add(self, namespace, name, value, tags=tags)

            module.TelemetryWriter.add_distribution_metric = spy

        spec.loader.exec_module = wrapped_exec
        return spec

sys.meta_path.insert(0, _WrapTelemetryWriterFinder())

import ddtrace
ddtrace._monkey._patch_all()
print(json.dumps(recorded))
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "true"},
        timeout=30,
    )
    recorded = [m for m in json.loads(proc.stdout) if m["name"] == "init_time"]
    by_component = {dict(m["tags"])["component"]: m for m in recorded}
    assert set(by_component.keys()) == {"import", "tracer", "patch_all"}
    for component, metric in by_component.items():
        assert metric["namespace"] == "general"
        assert metric["name"] == "init_time"
        assert metric["tags"] == [["component", component]]
        assert isinstance(metric["value"], float)
        assert metric["value"] > 0
    assert by_component["import"]["value"] >= by_component["tracer"]["value"]


def test_import_and_patch_all_emit_native_sketches_payload():
    received = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            if self.path == "/telemetry/proxy/api/v2/apmtelemetry":
                received.append(json.loads(body))
            self.send_response(202)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        script = """
import ddtrace
ddtrace._monkey._patch_all()
ddtrace.internal.telemetry.telemetry_writer.periodic(force_flush=True)
"""
        subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=True,
            env={
                **os.environ,
                "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "true",
                "DD_TRACE_AGENT_URL": f"http://127.0.0.1:{port}",
            },
            timeout=30,
        )
    finally:
        server.shutdown()
        server.server_close()

    series = []
    for payload in received:
        if payload.get("request_type") == "message-batch":
            for item in payload.get("payload", []):
                if item.get("request_type") == "sketches":
                    series.extend(item.get("payload", {}).get("series", []))
        elif payload.get("request_type") == "sketches":
            series.extend(payload.get("payload", {}).get("series", []))

    init_time_series = [s for s in series if s.get("namespace") == "general" and s.get("metric") == "init_time"]
    tags_seen = {tuple(s.get("tags", [])) for s in init_time_series}
    assert tags_seen == {
        ("component:import",),
        ("component:tracer",),
        ("component:patch_all",),
    }
    for s in init_time_series:
        assert s["type"] == "distribution"
        assert s["common"] is True
        assert s["sketch_b64"]


def test_init_time_when_telemetry_disabled():
    script = """
import ddtrace
from ddtrace.internal.telemetry import telemetry_writer
from ddtrace.internal.telemetry.noop_writer import NoOpTelemetryWriter

assert isinstance(telemetry_writer, NoOpTelemetryWriter)
ddtrace._monkey._patch_all()
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env={**os.environ, "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "false"},
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
