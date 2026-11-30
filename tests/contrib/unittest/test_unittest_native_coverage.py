"""Native per-test line coverage under unittest, read from what a ddtrace-run unittest process sends.

The process runs agentless against a local intake that turns code coverage on, so the coverage and test-cycle
payloads are the ones the backend would receive.
"""

import email.parser
import email.policy
import gzip
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import json
import os
import subprocess
import sys
import textwrap
import threading

import msgpack
import pytest


pytestmark = pytest.mark.skipif(sys.version_info < (3, 12), reason="native line coverage needs sys.monitoring")

_SETTINGS = {
    "data": {
        "id": "1",
        "type": "ci_app_tracers_test_service_settings",
        "attributes": {
            "code_coverage": True,
            "tests_skipping": False,
            "itr_enabled": True,
            "require_git": False,
            "flaky_test_retries_enabled": False,
            "early_flake_detection": {"enabled": False},
            "known_tests_enabled": False,
            "test_management": {"enabled": False},
        },
    }
}

_PROJECT = {
    "calc/__init__.py": "",
    "calc/ops.py": """
        import threading


        def add(a, b):
            return a + b


        def mul(a, b):
            result = 0
            for _ in range(b):
                result = add(result, a)
            return result


        def in_thread(a):
            out = []

            def work():
                out.append(add(a, 1))

            thread = threading.Thread(target=work)
            thread.start()
            thread.join()
            return out[0]
        """,
    "tests/__init__.py": "",
    "tests/test_ops.py": """
        import unittest

        from calc import ops


        class TestOps(unittest.TestCase):
            def test_add(self):
                self.assertEqual(ops.add(1, 2), 3)

            def test_thread(self):
                self.assertEqual(ops.in_thread(1), 2)


        class TestClassSetup(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                cls.product = ops.mul(2, 2)

            def test_uses_class_setup(self):
                self.assertEqual(self.product, 4)
        """,
    "tests/test_module_setup.py": """
        import unittest

        from calc import ops


        STATE = {}


        def setUpModule():
            STATE["product"] = ops.mul(3, 2)


        def tearDownModule():
            ops.in_thread(9)


        class TestModuleSetup(unittest.TestCase):
            def test_uses_module_setup(self):
                self.assertEqual(STATE["product"], 6)
        """,
}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.headers.get("Content-Encoding") == "gzip" or body[:2] == b"\x1f\x8b":
            body = gzip.decompress(body)
        self.server.requests.append((self.path, self.headers.get("Content-Type") or "", body))
        if self.path.endswith("/setting"):
            payload = _SETTINGS
        elif self.path.endswith("/skippable"):
            payload = {"data": [], "meta": {"correlation_id": "1"}}
        else:
            payload = {"data": []}
        data = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _lines(bitmap):
    return {8 * index + bit for index, byte in enumerate(bitmap) for bit in range(8) if byte & (0x80 >> bit)}


def _files(record):
    return {entry["filename"].lstrip("/"): _lines(entry["bitmap"]) for entry in record["files"]}


def _coverage_records(requests):
    records = []
    for path, content_type, body in requests:
        if not path.endswith("/citestcov"):
            continue
        message = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + body
        )
        for part in message.iter_parts():
            if part.get_content_type() == "application/msgpack":
                records.extend(msgpack.unpackb(part.get_payload(decode=True), raw=False)["coverages"])
    return records


def _events(requests):
    events = []
    for path, _, body in requests:
        if path.endswith("/citestcycle"):
            events.extend(msgpack.unpackb(body, raw=False, strict_map_key=False)["events"])
    return events


@pytest.fixture
def unittest_run(tmp_path):
    for name, source in _PROJECT.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(textwrap.dedent(source).lstrip())
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.requests = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    env = {key: value for key, value in os.environ.items() if not key.startswith(("DD_", "_DD_"))}
    env.update(
        DD_API_KEY="not-a-key",
        DD_CIVISIBILITY_AGENTLESS_ENABLED="1",
        DD_CIVISIBILITY_AGENTLESS_URL="http://127.0.0.1:%d" % server.server_address[1],
        DD_CIVISIBILITY_GIT_UPLOAD_ENABLED="0",
        DD_GIT_REPOSITORY_URL="https://example.com/repo.git",
        DD_GIT_COMMIT_SHA="0" * 40,
        DD_GIT_BRANCH="main",
        DD_INSTRUMENTATION_TELEMETRY_ENABLED="0",
        DD_REMOTE_CONFIGURATION_ENABLED="0",
    )
    try:
        completed = subprocess.run(
            ["ddtrace-run", sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "."],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
    finally:
        server.shutdown()
        thread.join(timeout=5)
    assert completed.returncode == 0, completed.stderr
    return server.requests


def _shared(records):
    shared = {}
    for record in records:
        if "shared" in record:
            for path, lines in _files(record).items():
                shared.setdefault(record["shared"], {}).setdefault(path, set()).update(lines)
    return shared


def test_each_test_gets_its_own_lines(unittest_run):
    events = _events(unittest_run)
    session = next(event["content"] for event in events if event["type"] == "test_session_end")
    if "test.code_coverage.fallback" in session["meta"]:
        pytest.skip("native line coverage does not run here: %s" % session["meta"]["test.code_coverage.fallback"])
    assert "_dd.ci.code_coverage.native_lines.events" in session["meta"]

    records = _coverage_records(unittest_run)
    init = _shared(records)["init"]
    tests = {event["content"]["meta"]["test.name"]: event["content"] for event in events if event["type"] == "test"}
    by_span = {record["span_id"]: _files(record) for record in records if "span_id" in record}
    own = {}
    for name, span in tests.items():
        # A test's record also holds the initialiser lines of the files it ran, which the shared record holds too.
        files = {path: lines - init.get(path, set()) for path, lines in by_span.get(span["span_id"], {}).items()}
        own[name] = {path: lines for path, lines in files.items() if lines}

    assert own["test_add"] == {"calc/ops.py": {5}, "tests/test_ops.py": {8}}
    # A thread's lines belong to the test that started it.
    assert own["test_thread"] == {"calc/ops.py": {5, 16, 18, 19, 21, 22, 23, 24}, "tests/test_ops.py": {11}}
    # setUpClass and setUpModule are credited to the tests that depend on them.
    assert own["test_uses_class_setup"] == {"calc/ops.py": {5, 9, 10, 11, 12}, "tests/test_ops.py": {17, 20}}
    assert own["test_uses_module_setup"] == {"calc/ops.py": {5, 9, 10, 11, 12}, "tests/test_module_setup.py": {10, 19}}


def test_code_outside_tests_is_shared(unittest_run):
    shared = _shared(_coverage_records(unittest_run))
    if not shared:
        pytest.skip("native line coverage does not run here")
    # Module bodies are initialiser lines.
    assert {1, 4, 8, 15} <= shared["init"]["calc/ops.py"]
    # tearDownModule runs for no test.
    assert 14 in shared["unowned"]["tests/test_module_setup.py"]
    assert {16, 18, 19} <= shared["unowned"]["calc/ops.py"]
