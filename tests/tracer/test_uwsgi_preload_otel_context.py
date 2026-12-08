"""End-to-end coverage for the OTel thread context product under non-lazy uWSGI.

uWSGI loads the app and runs ddtrace.auto's integration patching in the master,
but defers product startup to the workers (ddtrace.internal.uwsgi.check_uwsgi),
so the product registers its listeners after the asyncio integration was
patched. The registration must install the context-switch fallbacks the
integration skipped, or task resumptions leave another task's span -- or none --
in the OpenTelemetry thread context record that external tools read. See
tests/tracer/uwsgi-preload-otel-app.py for the scenario the workers run.
"""

import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request

import pytest

from tests.contrib.uwsgi import run_uwsgi


if sys.platform != "linux":
    pytestmark = pytest.mark.skip(reason="OTel thread context is only published on Linux")

uwsgi_app = os.path.join(os.path.dirname(__file__), "uwsgi-preload-otel-app.py")

NUM_WORKERS = 2
STARTUP_TIMEOUT = 15


def _base_cmd(port):
    # No --py-call-uwsgi-fork-hooks and no --lazy-apps: the app (and ddtrace.auto's
    # patching) load in the master, while the products start in the workers.
    return [
        "uwsgi",
        "--wsgi-file",
        uwsgi_app,
        "--master",
        "--enable-threads",
        "--processes",
        str(NUM_WORKERS),
        "--import",
        "ddtrace.auto",
        "--die-on-term",
        "--http-socket",
        "127.0.0.1:%d" % port,
    ]


def _terminate(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=STARTUP_TIMEOUT)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get_worker_pids(stdout, num_workers):
    # Non-lazy mode loads the app once, before any worker is forked, so "WSGI
    # app 0 ready" is only ever printed once regardless of num_workers.
    deadline = time.monotonic() + STARTUP_TIMEOUT
    pids = []
    ready = 0
    while time.monotonic() < deadline and (len(pids) < num_workers or ready < 1):
        line = stdout.readline()
        if not line:
            break
        m = re.match(rb"^spawned uWSGI worker \d+ .*\(pid: (\d+),", line)
        if m:
            pids.append(int(m.group(1)))
        if re.search(rb"WSGI app 0 \(mountpoint=''\) ready", line):
            ready += 1
    assert len(pids) == num_workers, "expected %d workers, saw %r" % (num_workers, pids)
    assert ready == 1, "expected app to be loaded once, saw %d" % ready
    return pids


def _request(port):
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/" % port, timeout=STARTUP_TIMEOUT) as response:
            response.read()
    except Exception:  # noqa: BLE001
        pass


def test_context_switch_fallback_installed_in_uwsgi_workers(tmp_path, monkeypatch):
    if not shutil.which("uwsgi"):
        pytest.skip("uwsgi is not installed")
    monkeypatch.setenv("DD_TEST_PRELOAD_OTEL_OUTPUT_DIR", str(tmp_path))

    port = _free_port()
    proc = run_uwsgi(_base_cmd(port))()
    try:
        worker_pids = _get_worker_pids(proc.stdout, NUM_WORKERS)

        # Without --thunder-lock uwsgi does not spread accepts evenly, so a serial
        # request loop can starve the second worker. Fire concurrent requests
        # instead, and only until every worker has written its scenario log.
        deadline = time.monotonic() + STARTUP_TIMEOUT
        while time.monotonic() < deadline:
            threads = [threading.Thread(target=_request, args=(port,)) for _ in range(NUM_WORKERS)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            if all((tmp_path / ("worker-%d.log" % pid)).exists() for pid in worker_pids):
                break
            time.sleep(0.2)

        logs = [pid for pid in worker_pids if (tmp_path / ("worker-%d.log" % pid)).exists()]
        assert logs, "no scenario log written by any worker"
        for pid in logs:
            content = (tmp_path / ("worker-%d.log" % pid)).read_text()
            assert "error" not in content, content
            values = dict(line.split() for line in content.strip().splitlines())
            # Each task's span is published when it activates.
            assert values["a_on_entry"] == values["a_span_id"], content
            assert values["b_on_entry"] == values["b_span_id"], content
            # ... and again when it resumes after the other task ran: the whole
            # point of the context-switch fallback.
            assert values["a_on_resume"] == values["a_span_id"], content
            assert values["b_on_resume"] == values["b_span_id"], content
            assert values["ok"] == "true", content
    finally:
        _terminate(proc)
