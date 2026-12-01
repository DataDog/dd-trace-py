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
# Known bug: UploaderBuilder::build() validates the tags and creates the exporter before it calls
# ddog_prof_Profile_serialize(), and serializing is the only thing that resets the profile. When validation or
# exporter creation fails, build() returns early and the profile keeps its samples. A configuration error such as
# a bad DD_TAGS value fails every upload the same way, so the profile grows for the life of the process.
# When fixed, delete this comment and the xfail marker, and turn the pytest.xfail() call below into an assert.
@pytest.mark.xfail(
    strict=True,
    raises=(),  # only the pytest.xfail() below counts; any other failure is a real failure
    reason="a failed upload keeps the profile, so its samples pile up into the next one",
)
@pytest.mark.subprocess(out=None, err=None)
def test_failed_upload_discards_its_samples() -> None:
    """Samples from a failed upload must not carry over into the next profile."""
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
# Known bug: ddup_upload() reports every UploaderBuilder::build() failure through a single static already_warned
# flag. After the first failure nothing is reported again, even when a later upload fails for a different reason
# such as a bad agent URL or a profile too large to serialize, so a profiler that has stopped exporting looks healthy.
# When fixed, delete this comment and the xfail marker, and turn the pytest.xfail() call below into an assert.
@pytest.mark.xfail(
    strict=True,
    raises=(),  # only the pytest.xfail() below counts; any other failure is a real failure
    reason="upload failures are reported once per process, so later causes are never reported",
)
@pytest.mark.subprocess(out=None, err=None)
def test_each_upload_failure_is_reported() -> None:
    """Every failed upload must be reported, not only the first one in the process."""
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
