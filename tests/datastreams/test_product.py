"""The data-streams product plugin: enablement and the exit-signal handler installed at startup."""

import os
import signal

import pytest


@pytest.mark.subprocess(
    parametrize={
        "DD_REMOTE_CONFIGURATION_ENABLED": ["true", "false"],
        "DD_DATA_STREAMS_ENABLED": ["true", "false"],
    }
)
def test_enabled_and_activated():
    import os

    from ddtrace.internal.datastreams import product

    rc_enabled = os.environ["DD_REMOTE_CONFIGURATION_ENABLED"] == "true"
    dsm_enabled = os.environ["DD_DATA_STREAMS_ENABLED"] == "true"

    # Remote config alone starts the product, but DSM is only reported active when on.
    assert product.enabled() is (rc_enabled or dsm_enabled)
    assert product.activated() is dsm_enabled


@pytest.mark.subprocess
def test_start_installs_one_exit_signal_handler_on_main_thread():
    import signal

    from ddtrace.internal.datastreams import product

    original_sigterm_handler = signal.getsignal(signal.SIGTERM)

    product.start()
    handlers = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
    assert handlers[0] is not original_sigterm_handler

    # Unchanged handlers are not chained again.
    product.start()
    assert (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)) == handlers


@pytest.mark.subprocess
def test_start_off_main_thread_is_a_noop():
    import signal
    import threading

    from ddtrace.internal.datastreams import product

    handlers = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
    worker = threading.Thread(target=product.start)
    worker.start()
    worker.join()
    assert (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)) == handlers


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX SIGTERM handling")
@pytest.mark.parametrize("trace_enabled", [None, "false"])
@pytest.mark.parametrize("rc_enabled", [True, False])
@pytest.mark.parametrize("dsm_enabled", [True, False])
def test_product_manager_startup_handler_flushes_on_sigterm(
    run_python_code_in_subprocess, trace_enabled, rc_enabled, dsm_enabled
):
    """The startup handler covers a processor created off the main thread when RC or DSM is on."""
    code = """
import os
import signal
import threading

import ddtrace.auto  # noqa: F401
from ddtrace.internal import datastreams
from ddtrace.internal.products import manager
from ddtrace.internal.settings._config import config

assert "data-streams" in manager.__products__

def create_off_main_thread():
    # What a remote config enable does on its worker thread.
    config._config["_data_streams_enabled"].set_value(True, "remote_config")
    datastreams.start_data_streams_processor()
    processor = datastreams.data_streams_processor()
    processor._flush_stats_with_backoff = lambda payload: print("flushed", flush=True)
    processor.set_checkpoint(["direction:out", "topic:startup-topic", "type:kafka"])

worker = threading.Thread(target=create_off_main_thread)
worker.start()
worker.join()
os.kill(os.getpid(), signal.SIGTERM)
"""
    env = os.environ.copy()
    env["DD_REMOTE_CONFIGURATION_ENABLED"] = str(rc_enabled).lower()
    env["DD_DATA_STREAMS_ENABLED"] = str(dsm_enabled).lower()
    env["_DD_TRACE_STATS_WRITER_INTERVAL"] = "1000"
    env.pop("DD_TRACE_ENABLED", None)
    if trace_enabled is not None:
        env["DD_TRACE_ENABLED"] = trace_enabled
    out, err, status, _ = run_python_code_in_subprocess(code, env=env, timeout=30)
    assert status == -signal.SIGTERM, (out, err)
    expected = ["flushed"] if rc_enabled or dsm_enabled else []
    assert out.decode().split("\n")[:-1] == expected, (out, err)
