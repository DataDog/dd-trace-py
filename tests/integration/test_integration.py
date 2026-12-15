import itertools
import os
import sys

import pytest

from ddtrace.internal.compat import PYTHON_VERSION_INFO
from tests.integration.utils import parametrize_with_all_encodings
from tests.integration.utils import skip_if_native_buffer
from tests.integration.utils import skip_if_testagent
from tests.utils import call_program


FOUR_KB = 1 << 12


def test_import_ddtrace_generates_no_output_by_default(ddtrace_run_python_code_in_subprocess):
    out, err, status, _ = ddtrace_run_python_code_in_subprocess(
        """
import ddtrace
""".lstrip()
    )
    assert err == b""
    assert out == b""
    assert status == 0


def test_start_in_thread_generates_no_output(ddtrace_run_python_code_in_subprocess):
    out, err, status, _ = ddtrace_run_python_code_in_subprocess(
        """
import threading

def target():
    import ddtrace

t = threading.Thread(target=target)
t.start()
t.join()
""".lstrip()
    )
    assert err == b""
    assert out == b""
    assert status == 0


@pytest.mark.skip("FIXME: This test is broken. The uds socket does not exist.")
@parametrize_with_all_encodings(env={"DD_TRACE_AGENT_URL": "unix:///tmp/ddagent/trace.sock"})
def test_single_trace_uds():
    from unittest import mock

    from ddtrace.trace import tracer as t

    with mock.patch("ddtrace.internal.writer.writer.log") as log:
        t.trace("client.testing").finish()
        t.shutdown()
        log.warning.assert_not_called()
        log.error.assert_not_called()


@parametrize_with_all_encodings(env={"DD_TRACE_AGENT_URL": "unix:///tmp/ddagent/nosockethere"})
def test_uds_wrong_socket_path():
    import os
    from unittest import mock

    from ddtrace.internal.writer.writer import NativeTraceBuffer
    from ddtrace.trace import tracer as t
    from tests.integration.utils import log_native_errors_to_a_file
    from tests.integration.utils import read_native_log

    encoding = os.environ["DD_TRACE_API_VERSION"]
    native_log = log_native_errors_to_a_file()
    with mock.patch("ddtrace.internal.writer.writer.log") as log:
        t.trace("client.testing").finish()
        # libdatadog retries a failed send for about 3 seconds. A shorter shutdown ends first, and
        # the failure is then never reported.
        t.shutdown(timeout=10)

    if isinstance(t._span_aggregator.writer, NativeTraceBuffer):
        # libdatadog sends from its own worker and reports the failure through the native logger.
        assert "native trace buffer export failed" in read_native_log(native_log)
    else:
        calls = [
            mock.call(
                "failed to send, dropping %d traces to intake at %s: %s",
                1,
                "unix:///tmp/ddagent/nosockethere/{}/traces".format(encoding if encoding else "v0.5"),
                "Network error: client error (Connect)",
                extra={"send_to_telemetry": False},
            )
        ]
        log.error.assert_has_calls(calls)


@skip_if_testagent
@skip_if_native_buffer("payload limits are the buffer's own byte bounds, which test_native_trace_buffer.py exercises")
@parametrize_with_all_encodings(
    env={
        "DD_TRACE_WRITER_BUFFER_SIZE_BYTES": str(FOUR_KB),
        "DD_TRACE_WRITER_MAX_PAYLOAD_SIZE_BYTES": str(FOUR_KB),
        # use a long processing_interval to ensure a flush doesn't happen partway through
        "DD_TRACE_WRITER_INTERVAL_SECONDS": "1000",
    }
)
def test_payload_too_large():
    import os
    from unittest import mock

    from ddtrace.trace import tracer as t
    from tests.integration.test_integration import FOUR_KB
    from tests.utils import AnyInt
    from tests.utils import AnyStr

    encoding = os.environ["DD_TRACE_API_VERSION"]
    assert t._span_aggregator.writer._max_payload_size == FOUR_KB
    assert t._span_aggregator.writer._buffer_size == FOUR_KB
    with mock.patch("ddtrace.internal.writer.writer.log") as log:
        for i in range(100000 if encoding == "v0.5" else 1000):
            with t.trace("operation") as s:
                s.set_tag(str(i), "b" * 190)
                s.set_tag(str(i), "a" * 190)

        t.shutdown()
        calls = [
            mock.call(
                "trace buffer (%s traces %db/%db) cannot fit trace of size %db, dropping (writer status: %s)",
                AnyInt(),
                AnyInt(),
                AnyInt(),
                AnyInt(),
                AnyStr(),
            )
        ]
        log.warning.assert_has_calls(calls)
        log.error.assert_not_called()


@parametrize_with_all_encodings()
def test_large_payload_is_sent_without_warning_logs():
    from unittest import mock

    from ddtrace.trace import tracer as t

    with mock.patch("ddtrace.internal.writer.writer.log") as log:
        for _ in range(10000):
            with t.trace("operation"):
                pass

        t.shutdown()
        log.warning.assert_not_called()
        log.error.assert_not_called()


@parametrize_with_all_encodings()
def test_child_spans_do_not_cause_warning_logs():
    from unittest import mock

    from ddtrace.trace import tracer as t

    with mock.patch("ddtrace.internal.writer.writer.log") as log:
        spans = []
        for _ in range(10000):
            spans.append(t.trace("op"))
        for s in spans:
            s.finish()

        t.shutdown()
        log.warning.assert_not_called()
        log.error.assert_not_called()


@skip_if_native_buffer("health metrics are emitted by libdatadog directly, not via writer.dogstatsd")
@parametrize_with_all_encodings(env={"DD_TRACE_HEALTH_METRICS_ENABLED": "true"})
def test_metrics():
    from unittest import mock

    from ddtrace.trace import tracer as t
    from tests.utils import override_global_config

    assert t._span_aggregator.partial_flush_min_spans == 300

    with override_global_config(dict(_health_metrics_enabled=True)):
        statsd_mock = mock.Mock()
        t._span_aggregator.writer.dogstatsd = statsd_mock
        with mock.patch("ddtrace.internal.writer.writer.log") as log:
            for _ in range(2):
                spans = []
                for _ in range(600):
                    spans.append(t.trace("op"))
                for s in spans:
                    s.finish()

            t.shutdown()
            log.warning.assert_not_called()
            log.error.assert_not_called()

    calls = [
        mock.call("datadog.tracer.writer.accepted.traces", 1, tags=None),
        mock.call("datadog.tracer.buffer.accepted.traces", 1, tags=None),
        mock.call("datadog.tracer.buffer.accepted.spans", 300, tags=None),
        mock.call("datadog.tracer.writer.accepted.traces", 1, tags=None),
        mock.call("datadog.tracer.buffer.accepted.traces", 1, tags=None),
        mock.call("datadog.tracer.buffer.accepted.spans", 300, tags=None),
        mock.call("datadog.tracer.writer.accepted.traces", 1, tags=None),
        mock.call("datadog.tracer.buffer.accepted.traces", 1, tags=None),
        mock.call("datadog.tracer.buffer.accepted.spans", 300, tags=None),
        mock.call("datadog.tracer.writer.accepted.traces", 1, tags=None),
        mock.call("datadog.tracer.buffer.accepted.traces", 1, tags=None),
        mock.call("datadog.tracer.buffer.accepted.spans", 300, tags=None),
    ]

    statsd_mock.distribution.assert_has_calls(
        calls,
        any_order=True,
    )


@skip_if_native_buffer("health metrics are emitted by libdatadog directly, not via writer.dogstatsd")
@parametrize_with_all_encodings(
    env={"DD_TRACE_HEALTH_METRICS_ENABLED": "true", "DD_TRACE_PARTIAL_FLUSH_ENABLED": "false"}
)
def test_metrics_partial_flush_disabled():
    from unittest import mock

    from ddtrace.trace import tracer as t
    from tests.utils import override_global_config

    with override_global_config(dict(_health_metrics_enabled=True)):
        statsd_mock = mock.Mock()
        t._span_aggregator.writer.dogstatsd = statsd_mock
        with mock.patch("ddtrace.internal.writer.writer.log") as log:
            for _ in range(2):
                spans = []
                for _ in range(600):
                    spans.append(t.trace("op"))
                for s in spans:
                    s.finish()

            t.shutdown()
            log.warning.assert_not_called()
            log.error.assert_not_called()

    calls = [
        mock.call("datadog.tracer.writer.accepted.traces", 1, tags=None),
        mock.call("datadog.tracer.buffer.accepted.traces", 1, tags=None),
        mock.call("datadog.tracer.buffer.accepted.spans", 600, tags=None),
        mock.call("datadog.tracer.writer.accepted.traces", 1, tags=None),
        mock.call("datadog.tracer.buffer.accepted.traces", 1, tags=None),
        mock.call("datadog.tracer.buffer.accepted.spans", 600, tags=None),
    ]

    statsd_mock.distribution.assert_has_calls(
        calls,
        any_order=True,
    )


# Creating over two million spans can exceed the default timeout on shared runners.
@parametrize_with_all_encodings(check_logs=False, timeout=300)
def test_single_trace_too_large():
    from unittest import mock

    from ddtrace.internal.writer.writer import NativeTraceBuffer
    from ddtrace.trace import tracer as t
    from tests.utils import AnyInt
    from tests.utils import AnyStr

    assert t._span_aggregator.partial_flush_enabled is True

    class WriteCounter:
        """Count writes to the native buffer. A Mock would keep every batch alive through call_args_list."""

        def __init__(self, buffer):
            self._buffer = buffer
            self.writes = 0

        def write(self, spans, dd_origin=None):
            self.writes += 1
            return self._buffer.write(spans, dd_origin)

        def __getattr__(self, name):
            return getattr(self._buffer, name)

    write_counter = None
    if isinstance(t._span_aggregator.writer, NativeTraceBuffer):
        # Partial flush must hand the oversized trace to the buffer in pieces.
        write_counter = t._span_aggregator.writer._buffer = WriteCounter(t._span_aggregator.writer._buffer)
    with (
        mock.patch.object(t._span_aggregator.writer, "flush_queue", return_value=None),
        mock.patch("ddtrace.internal.writer.writer.log") as log,
    ):
        with t.trace("huge"):
            for i in range(1 << 20 + 1):
                t.trace("operation").finish()
        t._span_aggregator.writer.flush_queue()
        if isinstance(t._span_aggregator.writer, NativeTraceBuffer):
            # Whether the buffer's background drain keeps pace with the 1M+ finished child spans
            # is a race: under contention it falls behind and BatchFull warnings fire repeatedly,
            # otherwise the batch never fills and nothing is logged. Either is a correct outcome;
            # only a hard error would indicate an actual bug.
            for call in log.warning.call_args_list:
                assert call.args[0] == "native trace buffer dropped spans: %s"
                assert "BatchFull" in call.args[1]
            assert write_counter.writes > 1, "partial flush never split the trace into chunks"
        else:
            calls = [
                mock.call(
                    "trace buffer (%s traces %db/%db) cannot fit trace of size %db, dropping (writer status: %s)",
                    AnyInt(),
                    AnyInt(),
                    AnyInt(),
                    AnyInt(),
                    AnyStr(),
                )
            ]
            log.warning.assert_has_calls(calls)
        log.error.assert_not_called()


@skip_if_testagent
@parametrize_with_all_encodings(
    env={"DD_TRACE_PARTIAL_FLUSH_ENABLED": "false", "DD_TRACE_WRITER_BUFFER_SIZE_BYTES": str(8 << 20)}
)
def test_single_trace_too_large_partial_flush_disabled():
    from unittest import mock

    from ddtrace.trace import tracer as t
    from tests.utils import AnyInt

    assert t._span_aggregator.partial_flush_enabled is False
    with mock.patch("ddtrace.internal.writer.writer.log") as log:
        with t.trace("huge"):
            for _ in range(200000):
                with t.trace("operation") as s:
                    s.set_tag("a" * 10, "b" * 10)
        t.shutdown()

        calls = [mock.call("trace (%db) larger than payload buffer item limit (%db), dropping", AnyInt(), AnyInt())]
        log.warning.assert_has_calls(calls)
        log.error.assert_not_called()


@parametrize_with_all_encodings(
    env={"DD_TRACE_HEALTH_METRICS_ENABLED": "true", "DD_TRACE_AGENT_URL": "http://localhost:8125"}, check_logs=False
)
def test_trace_generates_error_logs_when_trace_agent_url_invalid():
    import os
    from unittest import mock

    from ddtrace.internal.writer.writer import NativeTraceBuffer
    from ddtrace.trace import tracer as t
    from tests.integration.utils import log_native_errors_to_a_file
    from tests.integration.utils import read_native_log

    native_log = log_native_errors_to_a_file()
    with mock.patch("ddtrace.internal.writer.writer.log") as log:
        t.trace("op").finish()
        # libdatadog retries a failed send for about 3 seconds. A shorter shutdown ends first, and
        # the failure is then never reported.
        t.shutdown(timeout=10)

    encoding = os.environ["DD_TRACE_API_VERSION"]

    if isinstance(t._span_aggregator.writer, NativeTraceBuffer):
        # libdatadog sends from its own worker and reports the failure through the native logger.
        assert "native trace buffer export failed" in read_native_log(native_log)
    else:
        calls = [
            mock.call(
                "failed to send, dropping %d traces to intake at %s: %s",
                1,
                "http://localhost:8125/{}/traces".format(encoding if encoding else "v0.5"),
                "Network error: client error (Connect)",
                extra={"send_to_telemetry": False},
            )
        ]
        log.error.assert_has_calls(calls)


@skip_if_testagent
@pytest.mark.subprocess(err=None)
def test_trace_with_invalid_payload_generates_error_log():
    from unittest import mock

    from tests.integration.utils import send_invalid_payload_and_get_logs

    log = send_invalid_payload_and_get_logs()
    log.error.assert_has_calls(
        [
            mock.call(
                "failed to send, dropping %d traces to intake at %s: %s",
                0,
                "http://localhost:8126/v0.5/traces",
                "Invalid format: Unable to read payload len",
                extra={"send_to_telemetry": False},
            )
        ]
    )


@skip_if_testagent
@pytest.mark.subprocess(env={"_DD_TRACE_WRITER_LOG_ERROR_PAYLOADS": "true", "DD_TRACE_API_VERSION": "v0.5"}, err=None)
def test_trace_with_invalid_payload_logs_payload_when_LOG_ERROR_PAYLOADS():
    from unittest import mock

    from tests.integration.utils import send_invalid_payload_and_get_logs

    log = send_invalid_payload_and_get_logs()
    log.error.assert_has_calls(
        [
            mock.call(
                "failed to send, dropping %d traces to intake at %s: %s, payload %s",
                0,
                "http://localhost:8126/v0.5/traces",
                "Invalid format: Unable to read payload len",
                "6261645f7061796c6f6164",
                extra={"send_to_telemetry": False},
            )
        ]
    )


@skip_if_native_buffer("encoder injection has no equivalent for the native trace buffer, which has no encoder")
@pytest.mark.subprocess(err=None)
def test_trace_with_failing_encoder_generates_error_log():
    from tests.integration.utils import BadEncoder
    from tests.integration.utils import send_invalid_payload_and_get_logs

    class ExceptionBadEncoder(BadEncoder):
        def encode(self):
            raise Exception()

        def encode_traces(self, traces):
            raise Exception()

    log = send_invalid_payload_and_get_logs(ExceptionBadEncoder)
    assert "failed to encode trace with encoder" in log.error.call_args[0][0]


@skip_if_testagent
@skip_if_native_buffer(
    "the downgrade path swaps the encoder and clients, which the native trace buffer has no equivalent of"
)
@pytest.mark.subprocess(err=None)
def test_api_version_downgrade_generates_no_warning_logs():
    from unittest import mock

    from ddtrace.internal.utils.http import Response
    from ddtrace.trace import tracer as t

    t._span_aggregator.writer.api_version = "v0.5"
    t._span_aggregator.writer._downgrade(Response(status=404), t._span_aggregator.writer._clients[0])
    assert t._span_aggregator.writer._endpoint == "v0.4/traces"
    with mock.patch("ddtrace.internal.writer.writer.log") as log:
        t.trace("operation", service="my-svc").finish()
        t.shutdown()
    log.warning.assert_not_called()
    log.error.assert_not_called()


def test_application_does_not_deadlock_when_parent_span_closes_before_child(run_python_code_in_subprocess):
    for logs_injection, debug_mode, patch_logging in itertools.product([True, False], repeat=3):
        close_parent_span_before_child = f"""
import ddtrace
ddtrace.patch(logging={str(patch_logging)})

s1 = ddtrace.tracer.trace("1")
s2 = ddtrace.tracer.trace("2")
s1.finish()
s2.finish()
"""

        env = os.environ.copy()
        env.update(
            {
                "DD_TRACE_LOGS_INJECTION": str(logs_injection).lower(),
                "DD_TRACE_DEBUG": str(debug_mode).lower(),
                # DD_TRACE_DEBUG=true makes tracer startup synchronously probe the agent's
                # /info endpoint.
                # localhost:8125 has nothing listening so the probe fails instantly and
                # doesn't block the test / consume timeout budget.
                "DD_TRACE_AGENT_URL": "http://localhost:8125",
            }
        )

        _, err, status, _ = run_python_code_in_subprocess(close_parent_span_before_child, env=env, timeout=5)
        assert status == 0, err


@pytest.mark.subprocess(
    env=dict(
        DD_TRACE_WRITER_BUFFER_SIZE_BYTES="1000",
        DD_TRACE_WRITER_MAX_PAYLOAD_SIZE_BYTES="5000",
        DD_TRACE_WRITER_INTERVAL_SECONDS="5.0",
    )
)
def test_writer_configured_correctly_from_env():
    import ddtrace
    from ddtrace.internal.writer.writer import NativeTraceBuffer

    writer = ddtrace.tracer._span_aggregator.writer
    if isinstance(writer, NativeTraceBuffer):
        assert ddtrace.config._trace_writer_buffer_size == 1000
        assert ddtrace.config._trace_writer_payload_size == 5000
        assert ddtrace.config._trace_writer_interval_seconds == 5.0
    else:
        assert writer._encoder.max_size == 1000
        assert writer._encoder.max_item_size == 1000
        assert writer._interval == 5.0


@pytest.mark.subprocess
def test_writer_configured_correctly_from_env_defaults():
    import ddtrace
    from ddtrace.internal.writer.writer import NativeTraceBuffer

    writer = ddtrace.tracer._span_aggregator.writer
    if isinstance(writer, NativeTraceBuffer):
        assert ddtrace.config._trace_writer_buffer_size == 20 << 20
        assert ddtrace.config._trace_writer_payload_size == 20 << 20
        assert ddtrace.config._trace_writer_interval_seconds == 1.0
    else:
        assert writer._encoder.max_size == 20 << 20
        assert writer._encoder.max_item_size == 20 << 20
        assert writer._interval == 1.0


def test_writer_configured_correctly_from_env_under_ddtrace_run(ddtrace_run_python_code_in_subprocess):
    env = os.environ.copy()
    env["DD_TRACE_WRITER_BUFFER_SIZE_BYTES"] = "1000"
    env["DD_TRACE_WRITER_MAX_PAYLOAD_SIZE_BYTES"] = "5000"
    env["DD_TRACE_WRITER_INTERVAL_SECONDS"] = "5.0"

    out, err, status, pid = ddtrace_run_python_code_in_subprocess(
        """
import ddtrace
from ddtrace.internal.writer.writer import NativeTraceBuffer

writer = ddtrace.tracer._span_aggregator.writer
if isinstance(writer, NativeTraceBuffer):
    assert ddtrace.config._trace_writer_buffer_size == 1000
    assert ddtrace.config._trace_writer_payload_size == 5000
    assert ddtrace.config._trace_writer_interval_seconds == 5.0
else:
    assert writer._encoder.max_size == 1000
    assert writer._encoder.max_item_size == 1000
    assert writer._interval == 5.0
""",
        env=env,
    )
    assert status == 0, (out, err)


def test_writer_configured_correctly_from_env_defaults_under_ddtrace_run(ddtrace_run_python_code_in_subprocess):
    out, err, status, pid = ddtrace_run_python_code_in_subprocess(
        """
import ddtrace
from ddtrace.internal.writer.writer import NativeTraceBuffer

writer = ddtrace.tracer._span_aggregator.writer
if isinstance(writer, NativeTraceBuffer):
    assert ddtrace.config._trace_writer_buffer_size == 20 << 20
    assert ddtrace.config._trace_writer_payload_size == 20 << 20
    assert ddtrace.config._trace_writer_interval_seconds == 1.0
else:
    assert writer._encoder.max_size == 20 << 20
    assert writer._encoder.max_item_size == 20 << 20
    assert writer._interval == 1.0
""",
    )
    assert status == 0, (out, err)


@parametrize_with_all_encodings(env={"DD_TRACE_PARTIAL_FLUSH_MIN_SPANS": "2"}, out=None)
def test_partial_flush_log():
    from unittest import mock

    from ddtrace.trace import tracer as t

    s1 = t.trace("1")
    s2 = t.trace("2")
    s3 = t.trace("3")
    t_id = s3.trace_id

    with mock.patch("ddtrace._trace.processor.log") as log:
        s3.finish()
        s2.finish()

    log.debug.assert_has_calls(
        [
            mock.call(
                "Encoding %d spans. Spans processed: %d. Spans dropped by trace processors: %d. Unfinished "
                "spans remaining in the span aggregator: %d. (trace_id: %d) (top level span: name=%s) "
                "(sampling_priority: %s) (sampling_mechanism: %s) (partial flush triggered: %s)",
                2,
                3,
                0,
                1,
                t_id,
                "2",
                1,
                "-0",
                True,
            ),
        ]
    )

    s1.finish()
    t.shutdown()


def test_logging_during_tracer_init_succeeds_when_debug_logging_and_logs_injection_enabled(
    ddtrace_run_python_code_in_subprocess,
):
    env = os.environ.copy()
    env["DD_TRACE_DEBUG"] = "true"
    env["DD_LOGS_INJECTION"] = "true"

    # DEV: We don't actually have to execute any code to validate this
    out, err, status, pid = ddtrace_run_python_code_in_subprocess("", env=env)

    assert status == 0, (out, err)
    assert out == b"", "an empty program should generate no logs under ddtrace-run"

    assert b"[dd.service=ddtrace_subprocess_dir dd.env= dd.version= dd.trace_id=0 dd.span_id=0]" not in err, (
        "stderr should not contain debug output when DD_TRACE_DEBUG is set"
    )

    assert b"KeyError: 'dd.service'" not in err, "stderr should not contain any exception logs"
    assert b"ValueError: Formatting field not found in record: 'dd.service'" not in err, (
        "stderr should not contain any exception logs"
    )


@pytest.mark.skipif(PYTHON_VERSION_INFO < (3, 10), reason="ddtrace under Python 3.9 is deprecated")
def test_no_warnings_when_Wall():
    env = os.environ.copy()
    # Have to disable sqlite3 as coverage uses it on process shutdown
    # which results in a trace being generated after the tracer shutdown
    # has been initiated which results in a deprecation warning.
    env["DD_TRACE_SQLITE3_ENABLED"] = "false"
    out, err, _, _ = call_program("ddtrace-run", sys.executable, "-Wall", "-c", "'import ddtrace'", env=env)
    assert out == b"", out
    assert err == b"", err
