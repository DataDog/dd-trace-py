import os

import pytest


@pytest.mark.parametrize("disable_fork_restart", [True, False])
def test_after_fork_child_drops_worker_with_fork_restart_disabled(
    disable_fork_restart, test_agent_session, run_python_code_in_subprocess
):
    """With fork restart disabled, after_fork_child() without a fork drops the worker without a shutdown.

    The dropped worker sends nothing afterwards: no metric, no final flush and no app-closing.
    """
    code = f"""
from ddtrace.internal.native_runtime import get_native_runtime
from ddtrace.internal.runtime import get_runtime_id
from ddtrace.internal.telemetry import telemetry_writer
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE

telemetry_writer.app_started()
telemetry_writer.periodic(force_flush=True)
worker = telemetry_writer._worker

runtime = get_native_runtime()
runtime.before_fork()
if {disable_fork_restart}:
    worker.disable_fork_restart()
runtime.after_fork_child()
assert not runtime.restart_pending()

telemetry_writer.add_count_metric(TELEMETRY_NAMESPACE.TRACERS, "after_restore_probe", 1)
worker.flush()
worker.stop(send_app_closing=True)
print(get_runtime_id())
"""
    stdout, stderr, status, _ = run_python_code_in_subprocess(code, env=os.environ.copy())
    assert status == 0, stderr
    runtime_id = stdout.strip().decode("utf-8")

    events = [e for e in test_agent_session.get_events() if e["runtime_id"] == runtime_id]
    assert [e for e in events if e["request_type"] == "app-started"], "the worker reported before the pause"
    probes = [
        series
        for e in events
        if e["request_type"] == "generate-metrics"
        for series in e["payload"]["series"]
        if series["metric"] == "after_restore_probe"
    ]
    app_closing = [e for e in events if e["request_type"] == "app-closing"]
    if disable_fork_restart:
        assert probes == []
        assert app_closing == []
    else:
        assert probes, "a restarted worker keeps reporting under the snapshot's runtime ID"
