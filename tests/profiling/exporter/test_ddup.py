import sys
from typing import Any
from typing import Optional
from typing import cast

import pytest

from ddtrace.internal.datadog.profiling import ddup
from ddtrace.trace import Span


class MockSpan:
    """Mock span object for testing"""

    def __init__(self, span_id: Optional[int] = None, local_root: Any = None) -> None:
        if span_id is not None:
            self.span_id = span_id
        if local_root is not None:
            self._local_root = local_root


class MockLocalRoot:
    """Mock local root span object for testing"""

    def __init__(self, span_id: Optional[int] = None, span_type: Optional[str] = None) -> None:
        if span_id is not None:
            self.span_id = span_id
        if span_type is not None:
            self.span_type = span_type


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_libdd_available() -> None:
    """
    Tests that the libdd module can be loaded
    """

    assert ddup.is_available


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_ddup_start() -> None:
    """
    Tests that the the libdatadog exporter can be enabled
    """

    try:
        ddup.config(
            env="my_env",
            service="my_service",
            version="my_version",
            tags={},
        )
        ddup.start()
    except Exception as e:
        pytest.fail(str(e))


@pytest.mark.subprocess()
def test_code_provenance_uploaded() -> None:
    from http.server import BaseHTTPRequestHandler
    from http.server import HTTPServer
    import queue
    import threading
    from typing import cast

    from ddtrace._trace.tracer import Tracer as DDTracer
    from ddtrace.internal.datadog.profiling import ddup

    requests: queue.Queue[tuple[str, bytes]] = queue.Queue()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            requests.put((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, _format: str, *args: object) -> None:
            pass

    class EndpointProcessor:
        def reset(self) -> tuple[dict[str, int], dict[str, list[int]]]:
            return {}, {}

    class Tracer:
        _endpoint_call_counter_span_processor: EndpointProcessor = EndpointProcessor()

        def __init__(self, agent_trace_url: str) -> None:
            self.agent_trace_url: str = agent_trace_url

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        server_thread: threading.Thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        url: str = f"http://127.0.0.1:{server.server_address[1]}"

        ddup.config(env="my_env", service="my_service", version="my_version", tags={})
        ddup.start()
        sample = ddup.SampleHandle()
        sample.push_walltime(1, 1)
        sample.flush_sample()
        ddup.upload(tracer=cast(DDTracer, Tracer(url)), enable_code_provenance=True)

        path, body = requests.get(timeout=5)
        server.shutdown()
        server_thread.join()

    assert path == "/profiling/v1/input"
    assert b'filename="code-provenance.json"' in body


@pytest.mark.subprocess(
    env=dict(
        DD_TAGS="hello:world",
        DD_PROFILING_TAGS="foo:bar,hello:python",
    )
)
def test_tags_propagated() -> None:
    import sys
    from unittest.mock import Mock

    mock_ddup = Mock()
    sys.modules["ddtrace.internal.datadog.profiling.ddup"] = mock_ddup

    from ddtrace.profiling.profiler import Profiler  # noqa: I001
    from ddtrace.internal.settings.profiling import config

    # DD_PROFILING_TAGS should override DD_TAGS
    assert config.tags["hello"] == "python"
    assert config.tags["foo"] == "bar"

    # When the profiler is started and libdd is enabled, it should call ddup.config
    # Collectors are disabled: this test only covers the exporter configuration, and
    # starting the native collectors with a mocked ddup module would crash them.
    prof = Profiler(
        _memory_collector_enabled=False,
        _stack_collector_enabled=False,
        _lock_collector_enabled=False,
        _pytorch_collector_enabled=False,
        _exception_profiling_enabled=False,
    )
    prof.start()
    prof.stop(flush=False)

    mock_ddup.config.assert_called()

    tags = mock_ddup.config.call_args.kwargs["tags"]

    # Profiler could add tags, so check that tags is a superset of config.tags
    for k, v in config.tags.items():
        assert tags[k] == v


@pytest.mark.subprocess()
def test_process_tags_propagated() -> None:
    import sys
    from unittest.mock import Mock

    sys.modules["ddtrace.internal.datadog.profiling.ddup"] = Mock()

    from ddtrace.profiling.profiler import Profiler  # noqa: I001
    from ddtrace.internal.datadog.profiling import ddup

    # When the profiler is started and libdd is enabled, it should call ddup.config
    # Collectors are disabled: this test only covers the exporter configuration, and
    # starting the native collectors with a mocked ddup module would crash them.
    prof = Profiler(
        _memory_collector_enabled=False,
        _stack_collector_enabled=False,
        _lock_collector_enabled=False,
        _pytorch_collector_enabled=False,
        _exception_profiling_enabled=False,
    )
    prof.start()
    prof.stop(flush=False)

    ddup.config.assert_called()

    assert "process_tags" in ddup.config.call_args.kwargs


@pytest.mark.skipif(not ddup.is_available, reason="ddup not available")
@pytest.mark.subprocess(out=None, err=None)
def test_serialize_failures_are_counted_in_next_profile() -> None:
    import base64
    import json
    import os
    import tempfile

    from ddtrace.internal.datadog.profiling import ddup
    from tests.profiling.collector import pprof_utils

    def push_samples(count: int, frame_name_bytes: int) -> None:
        for _ in range(count):
            handle = ddup.SampleHandle()
            handle.push_walltime(1, 1)
            handle.push_frame(base64.b64encode(os.urandom(frame_name_bytes)).decode(), "f.py", 0, 1)
            handle.flush_sample()

    prefix = os.path.join(tempfile.mkdtemp(), "profile")
    ddup.config(service="test", output_filename=prefix)
    ddup.start()
    for _ in range(2):
        # Random frame names do not compress: about 20 MiB of them exceeds libdatadog's 16 MiB limit on
        # the encoded profile, so serializing fails.
        push_samples(20, 1024 * 1024)
        ddup.upload()
    for _ in range(2):
        push_samples(1, 16)
        ddup.upload()

    counts = []
    for path in pprof_utils.get_internal_metadata_files(prefix + "." + str(os.getpid())):
        with open(path) as f:
            counts.append(json.load(f)["serialize_failed_count"])
    assert counts == [2, 0]


@pytest.mark.skipif(not ddup.is_available, reason="ddup not available")
@pytest.mark.subprocess(out=None, err=None)
def test_serialize_failures_are_not_counted_in_forked_child() -> None:
    import base64
    import json
    import os
    import tempfile

    from ddtrace.internal.datadog.profiling import ddup
    from tests.profiling.collector import pprof_utils

    def push_samples(count: int, frame_name_bytes: int) -> None:
        for _ in range(count):
            handle = ddup.SampleHandle()
            handle.push_walltime(1, 1)
            handle.push_frame(base64.b64encode(os.urandom(frame_name_bytes)).decode(), "f.py", 0, 1)
            handle.flush_sample()

    def serialize_failed_counts(pid: int) -> list[int]:
        counts = []
        for path in pprof_utils.get_internal_metadata_files(prefix + "." + str(pid)):
            with open(path) as f:
                counts.append(json.load(f)["serialize_failed_count"])
        return counts

    prefix = os.path.join(tempfile.mkdtemp(), "profile")
    ddup.config(service="test", output_filename=prefix)
    ddup.start()
    push_samples(20, 1024 * 1024)  # too large to serialize, see test_serialize_failures_are_counted_in_next_profile
    ddup.upload()

    pid = os.fork()
    if pid == 0:
        push_samples(1, 16)
        ddup.upload()
        os._exit(0 if serialize_failed_counts(os.getpid()) == [0] else 1)
    _, status = os.waitpid(pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, serialize_failed_counts(pid)

    push_samples(1, 16)
    ddup.upload()
    assert serialize_failed_counts(os.getpid()) == [1]


@pytest.mark.skipif(not ddup.is_available, reason="ddup not available")
@pytest.mark.subprocess(out=None, err=None)
def test_serialize_failure_is_reported_to_telemetry() -> None:
    import base64
    import os
    import tempfile
    from unittest import mock

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.telemetry import telemetry_writer
    from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE

    def push_samples(count: int, frame_name_bytes: int) -> None:
        for _ in range(count):
            handle = ddup.SampleHandle()
            handle.push_walltime(1, 1)
            handle.push_frame(base64.b64encode(os.urandom(frame_name_bytes)).decode(), "f.py", 0, 1)
            handle.flush_sample()

    ddup.config(service="test", output_filename=os.path.join(tempfile.mkdtemp(), "profile"))
    ddup.start()
    with mock.patch.object(telemetry_writer, "add_count_metric") as add_count_metric:
        push_samples(20, 1024 * 1024)  # too large to serialize, see test_serialize_failures_are_counted_in_next_profile
        ddup.upload()
        add_count_metric.assert_called_once_with(
            TELEMETRY_NAMESPACE.PROFILER, "upload_failed", 1, (("reason", "serialize"),)
        )

        push_samples(1, 16)
        ddup.upload()
        add_count_metric.assert_called_once()


@pytest.mark.skipif(not ddup.is_available, reason="ddup not available")
@pytest.mark.subprocess(out=None, err=None)
def test_build_failure_is_reported_to_telemetry() -> None:
    import os
    import tempfile
    from unittest import mock

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.telemetry import telemetry_writer
    from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE

    prefix = os.path.join(tempfile.mkdtemp(), "profile")
    ddup.config(service="test", tags={"key": "bad:"}, output_filename=prefix)  # libdatadog rejects a trailing ":"
    ddup.start()
    with mock.patch.object(telemetry_writer, "add_count_metric") as add_count_metric:
        ddup.upload()
        add_count_metric.assert_called_once_with(
            TELEMETRY_NAMESPACE.PROFILER, "upload_failed", 1, (("reason", "build"),)
        )


@pytest.mark.skipif(not ddup.is_available, reason="ddup not available")
@pytest.mark.subprocess(out=None, err=None)
def test_export_failure_is_reported_to_telemetry() -> None:
    import socket
    from typing import cast
    from unittest import mock

    from ddtrace._trace.tracer import Tracer as DDTracer
    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.telemetry import telemetry_writer
    from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE

    class EndpointProcessor:
        def reset(self) -> tuple[dict[str, int], dict[str, list[int]]]:
            return {}, {}

    class Tracer:
        _endpoint_call_counter_span_processor: EndpointProcessor = EndpointProcessor()

        def __init__(self, agent_trace_url: str) -> None:
            self.agent_trace_url: str = agent_trace_url

    # A port that was just released, so that connecting to it is refused.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    ddup.config(service="test", timeout=2000)
    ddup.start()
    with mock.patch.object(telemetry_writer, "add_count_metric") as add_count_metric:
        ddup.upload(tracer=cast(DDTracer, Tracer(f"http://127.0.0.1:{port}")))
        add_count_metric.assert_called_once_with(
            TELEMETRY_NAMESPACE.PROFILER, "upload_failed", 1, (("reason", "export"),)
        )


@pytest.mark.skipif(not ddup.is_available, reason="ddup not available")
@pytest.mark.subprocess(out=None, err=None)
def test_rejected_upload_is_reported_to_telemetry() -> None:
    from http.server import BaseHTTPRequestHandler
    from http.server import HTTPServer
    import threading
    from typing import cast
    from unittest import mock

    from ddtrace._trace.tracer import Tracer as DDTracer
    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.telemetry import telemetry_writer
    from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(500)
            self.end_headers()

        def log_message(self, _format: str, *args: object) -> None:
            pass

    class EndpointProcessor:
        def reset(self) -> tuple[dict[str, int], dict[str, list[int]]]:
            return {}, {}

    class Tracer:
        _endpoint_call_counter_span_processor: EndpointProcessor = EndpointProcessor()

        def __init__(self, agent_trace_url: str) -> None:
            self.agent_trace_url: str = agent_trace_url

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        url = f"http://127.0.0.1:{server.server_address[1]}"

        ddup.config(service="test", timeout=2000)
        ddup.start()
        with mock.patch.object(telemetry_writer, "add_count_metric") as add_count_metric:
            ddup.upload(tracer=cast(DDTracer, Tracer(url)))
        server.shutdown()
        server_thread.join()

    add_count_metric.assert_called_once_with(
        TELEMETRY_NAMESPACE.PROFILER, "upload_failed", 1, (("reason", "rejected"),)
    )


@pytest.mark.skipif(not ddup.is_available, reason="ddup not available")
def test_push_span_without_span_id() -> None:
    """
    Test that push_span handles span objects without span_id attribute gracefully.
    This can happen when profiling collector encounters mock span objects in tests.
    Regression test for issue where AttributeError was raised when accessing span.span_id.
    """

    ddup.config(
        env="my_env",
        service="my_service",
        version="my_version",
        tags={},
    )
    ddup.start()

    # Create a sample handle
    handle = ddup.SampleHandle()

    # Test 1: Span without span_id attribute
    span_no_id = cast(Span, MockSpan())
    # Should not raise AttributeError
    handle.push_span(span_no_id)

    # Test 2: Span without _local_root attribute
    span_no_local_root = cast(Span, MockSpan(span_id=12345))
    # Should not raise AttributeError
    handle.push_span(cast(Span, span_no_local_root))

    # Test 3: Span with _local_root but local_root without span_id
    local_root_no_id = MockLocalRoot()
    span_with_incomplete_root = cast(Span, MockSpan(span_id=12345, local_root=local_root_no_id))
    # Should not raise AttributeError
    handle.push_span(span_with_incomplete_root)

    # Test 4: Span with _local_root but local_root without span_type
    local_root_no_type = MockLocalRoot(span_id=67890)
    span_with_root_no_type = cast(Span, MockSpan(span_id=12345, local_root=local_root_no_type))
    # Should not raise AttributeError
    handle.push_span(span_with_root_no_type)

    # Test 5: Complete span (should work as before)
    complete_local_root = MockLocalRoot(span_id=67890, span_type="web")
    complete_span = cast(Span, MockSpan(span_id=12345, local_root=complete_local_root))
    # Should not raise AttributeError
    handle.push_span(complete_span)

    # Test 6: None span (should handle gracefully)
    handle.push_span(None)

    ddup.upload()


@pytest.mark.skipif(not ddup.is_available, reason="ddup not available")
@pytest.mark.xfail(
    strict=True,
    raises=(),
    reason="UploaderBuilder::build() returns before the profile is reset, so a failed upload's samples carry over",
)
@pytest.mark.subprocess(out=None, err=None)
def test_failed_upload_discards_its_samples() -> None:
    import os
    import tempfile

    import pytest

    from ddtrace.internal.datadog.profiling import ddup
    from tests.profiling.collector import pprof_utils

    def push_samples(count: int) -> None:
        for _ in range(count):
            handle = ddup.SampleHandle()
            handle.push_walltime(1, 1)
            handle.push_frame("f", "f.py", 0, 1)
            handle.flush_sample()

    prefix = os.path.join(tempfile.mkdtemp(), "profile")
    ddup.config(service="test", tags={"key": "bad:"}, output_filename=prefix)  # libdatadog rejects a trailing ":"
    ddup.start()
    for _ in range(3):
        push_samples(10)
        ddup.upload()

    ddup.config(service="test", tags={"key": "good"}, output_filename=prefix)
    push_samples(10)
    ddup.upload()

    profile = pprof_utils.parse_newest_profile(prefix + "." + str(os.getpid()))
    wall_samples_idx = pprof_utils.get_sample_type_index(profile, "wall-samples")
    uploaded = sum(sample.value[wall_samples_idx] for sample in profile.sample)
    if uploaded != 10:
        pytest.xfail(f"the uploaded profile has {uploaded} samples, expected only the last upload's 10")


@pytest.mark.skipif(not ddup.is_available, reason="ddup not available")
@pytest.mark.xfail(
    strict=True,
    raises=(),
    reason="ddup_upload() reports build failures through one static already_warned flag, so only the first is reported",
)
@pytest.mark.subprocess(out=None, err=None)
def test_each_upload_failure_is_reported() -> None:
    import os
    import tempfile

    import pytest

    from ddtrace.internal.datadog.profiling import ddup

    class _Processor:
        def reset(self) -> tuple[dict[str, int], dict[str, list[int]]]:
            return {}, {}

    class _Tracer:
        """The tracer attributes ddup.upload() reads. The real tracer rejects a malformed agent URL itself."""

        def __init__(self, agent_trace_url: str) -> None:
            self.context_provider = None
            self.agent_trace_url = agent_trace_url
            self._endpoint_call_counter_span_processor = _Processor()

    ddup.config(service="test", tags={"key": "bad:"})  # libdatadog rejects a trailing ":"
    ddup.start()

    with tempfile.TemporaryFile() as stderr:
        # The failures are written to the C++ std::cerr, so capture file descriptor 2 rather than sys.stderr.
        saved_fd = os.dup(2)
        os.dup2(stderr.fileno(), 2)
        try:
            ddup.upload(tracer=_Tracer("http://localhost:8126"))  # fails: bad tag
            ddup.config(service="test", tags={"key": "good"})
            ddup.upload(tracer=_Tracer("http://[::1"))  # fails: the exporter rejects the URL
        finally:
            os.dup2(saved_fd, 2)
            os.close(saved_fd)
        stderr.seek(0)
        reported = stderr.read().decode()

    failures = reported.count("Failed to create uploader")
    if failures != 2:
        pytest.xfail(f"2 failed uploads, {failures} reported:\n{reported}")
