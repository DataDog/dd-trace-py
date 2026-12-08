import asyncio
from collections.abc import Iterator
import concurrent.futures
from contextvars import Context
import ctypes
import os
import sys
import threading
from typing import TYPE_CHECKING
from typing import Any

import pytest

from ddtrace._trace.context import Context as DDContext
from ddtrace._trace.provider import DefaultContextProvider
from ddtrace._trace.tracer import Tracer
from ddtrace.contrib.internal.futures.patch import patch as patch_futures
from ddtrace.contrib.internal.futures.patch import unpatch as unpatch_futures
from ddtrace.contrib.internal.wsgi.wsgi import DDWSGIMiddleware
from ddtrace.internal import core
from ddtrace.internal.opentelemetry.thread_context import register_otel_thread_context_listener


pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="OTel thread context is only published on Linux")


if sys.platform == "linux" or TYPE_CHECKING:
    from ddtrace.internal.native import _native
    from ddtrace.internal.native._native import SpanData
    from ddtrace.internal.native._native import sync_otel_thread_context

    class _ThreadContextRecord(ctypes.Structure):
        _fields_ = [
            ("trace_id", ctypes.c_ubyte * 16),
            ("span_id", ctypes.c_ubyte * 8),
            ("valid", ctypes.c_ubyte),
            ("trace_flags", ctypes.c_ubyte),
            ("attrs_data_size", ctypes.c_ushort),
            ("attrs_data", ctypes.c_ubyte * 612),
        ]

    _NATIVE_LIBRARY = ctypes.CDLL(_native.__file__)


def _published_context():
    slot = ctypes.c_void_p.in_dll(_NATIVE_LIBRARY, "otel_thread_ctx_v1")
    if slot.value is None:
        return None

    record = _ThreadContextRecord.from_address(slot.value)
    if not record.valid:
        return None

    attrs_data = bytes(record.attrs_data[: record.attrs_data_size])
    if len(attrs_data) < 18 or attrs_data[0] != 0 or attrs_data[1] != 16:
        return None
    return (
        int.from_bytes(record.trace_id, byteorder="big"),
        int.from_bytes(record.span_id, byteorder="big"),
        record.trace_flags,
        int(attrs_data[2:18], 16),
    )


def _published_span_id():
    context = _published_context()
    return None if context is None else context[1]


def _published_trace_flags():
    context = _published_context()
    return None if context is None else context[2]


@pytest.fixture(autouse=True)
def _register_otel_thread_context_listener(tracer):
    listeners = register_otel_thread_context_listener(tracer)
    assert listeners is not None
    activation_listener, context_switch_listener = listeners
    yield
    core.reset_listeners("ddtrace.context_provider.activate", activation_listener)
    core.reset_listeners("python.context.switch", context_switch_listener)


def test_span_context_is_published_and_detached(tracer: Tracer):
    with tracer.trace("test") as span:
        assert _published_span_id() == span.span_id

    assert _published_span_id() is None


def test_span_context_publishes_trace_flags(tracer: Tracer):
    with tracer.trace("test") as span:
        span.context.sampling_priority = 1
        tracer.context_provider.activate(span)
        assert _published_trace_flags() == 1

        span.context.sampling_priority = 0
        tracer.context_provider.activate(span)
        assert _published_trace_flags() == 0


def test_context_is_published_with_zero_local_root(tracer: Tracer):
    context = DDContext(trace_id=123, span_id=456, sampling_priority=1)

    tracer.context_provider.activate(context)

    assert _published_context() == (context.trace_id, context.span_id, 1, 0)

    context.sampling_priority = 0
    tracer.context_provider.activate(context)
    assert _published_context() == (context.trace_id, context.span_id, 0, 0)

    tracer.context_provider.activate(None)
    assert _published_context() is None


def test_native_sync_uses_local_root_sampling_priority():
    root = SpanData(name="test", trace_id=123, span_id=456)
    root.context.sampling_priority = 1
    child = SpanData(name="test", trace_id=123, span_id=789, context=root.context)
    child._inherit_from_parent(root)
    child.context = DDContext(trace_id=123, span_id=789, sampling_priority=0)

    sync_otel_thread_context(child)

    assert _published_context() == (123, 789, 1, 456)

    root.context.sampling_priority = 0
    child.context.sampling_priority = 1
    sync_otel_thread_context(child)
    assert _published_context() == (123, 789, 0, 456)


@pytest.mark.parametrize("use_span", [False, True])
def test_native_sync_sampling_failure_detaches(use_span):
    active = SpanData(name="active", trace_id=123, span_id=456) if use_span else DDContext(trace_id=123, span_id=456)
    sync_otel_thread_context(active)
    assert _published_span_id() == 456
    context = active.context if isinstance(active, SpanData) else active
    context.sampling_priority = "invalid"

    with pytest.raises(TypeError):
        sync_otel_thread_context(active)

    assert _published_context() is None


@pytest.mark.parametrize(
    ("trace_id", "span_id"),
    [
        (1, None),
        (None, 2),
        (0, 2),
        (1, 0),
        (1, 2**64),
    ],
)
def test_invalid_context_detaches_thread_context(tracer: Tracer, trace_id, span_id):
    tracer.context_provider.activate(DDContext(trace_id=1, span_id=2))
    assert _published_span_id() == 2

    tracer.context_provider.activate(DDContext(trace_id=trace_id, span_id=span_id))

    assert _published_span_id() is None


def test_span_context_is_thread_local(tracer: Tracer):
    barrier = threading.Barrier(2)

    def trace(name):
        with tracer.trace(name) as span:
            barrier.wait()
            return span.span_id, _published_span_id()

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        results = executor.map(trace, ("one", "two"))

    assert all(span_id == published_span_id for span_id, published_span_id in results)


def test_only_installed_context_provider_updates_thread_context(tracer: Tracer):
    uninstalled_provider = DefaultContextProvider()

    with tracer.trace("test") as span:
        uninstalled_provider.activate(None)

        assert _published_span_id() == span.span_id


# The span's flush to the (absent) agent logs to stderr.
@pytest.mark.subprocess(ddtrace_run=True, env={"DD_TRACE_OTEL_CTX_ENABLED": "false"}, err=None)
def test_thread_context_listeners_can_be_disabled():
    import sys

    from ddtrace.internal import core
    from ddtrace.internal.opentelemetry import thread_context_product
    from ddtrace.internal.products import manager
    from ddtrace.internal.settings._config import config

    assert config._otel_thread_context_enabled is False
    assert "otel-thread-context" in manager.__products__
    assert manager.is_enabled("otel-thread-context") is False
    assert thread_context_product._listeners is None
    assert core.has_listeners("python.context.switch") is False

    if sys.implementation.name == "cpython" and sys.version_info >= (3, 14):
        from ddtrace.internal.native._native import is_context_watcher_registered

        assert is_context_watcher_registered() is False


# The span's flush to the (absent) agent logs to stderr.
@pytest.mark.subprocess(err=None)
def test_importing_ddtrace_does_not_publish_thread_context():
    """Publication is a product side effect: importing ddtrace and using the global tracer does not start it."""
    import sys

    import ddtrace  # noqa: F401
    from ddtrace.internal import core
    from ddtrace.trace import tracer

    assert "ddtrace.internal.opentelemetry.thread_context" not in sys.modules
    assert core.has_listeners("ddtrace.context_provider.activate") is False
    assert core.has_listeners("python.context.switch") is False

    # Imported last: this test module imports the listener registration on import.
    from tests.tracer.test_otel_thread_context import _published_span_id

    with tracer.trace("test"):
        assert _published_span_id() is None


# The span's flush to the (absent) agent logs to stderr.
@pytest.mark.subprocess(ddtrace_run=True, err=None)
def test_ddtrace_run_publishes_global_tracer_context():
    from ddtrace.internal.opentelemetry import thread_context_product
    from ddtrace.internal.products import manager
    from ddtrace.trace import tracer
    from tests.tracer.test_otel_thread_context import _published_span_id

    assert manager.is_enabled("otel-thread-context") is True
    assert thread_context_product._listeners is not None
    with tracer.trace("test") as span:
        assert _published_span_id() == span.span_id
    assert _published_span_id() is None

    # Spans finishing during interpreter shutdown must still detach their context.
    manager.exit_products()
    assert thread_context_product._listeners is not None
    with tracer.trace("test") as span:
        assert _published_span_id() == span.span_id
    assert _published_span_id() is None


# The span's flush to the (absent) agent logs to stderr.
@pytest.mark.subprocess(env={"_DD_GLOBAL_TRACER_INIT": "false"}, err=None)
def test_thread_context_product_lifecycle():
    import ddtrace  # noqa: F401
    from ddtrace.internal import core
    from ddtrace.internal.opentelemetry import thread_context_product as product

    # Without a global tracer there is no context to publish.
    product.start()
    assert product._listeners is None
    assert core.has_listeners("ddtrace.context_provider.activate") is False

    from ddtrace.trace import tracer
    from tests.tracer.test_otel_thread_context import _published_span_id

    product.start()
    listeners = product._listeners
    assert listeners is not None
    product.start()
    assert product._listeners is listeners

    with tracer.trace("test") as span:
        assert _published_span_id() == span.span_id
    assert _published_span_id() is None

    product.stop()
    assert product._listeners is None
    # A second registration from the repeated start() would leave a listener behind.
    assert core.has_listeners("ddtrace.context_provider.activate") is False
    assert core.has_listeners("python.context.switch") is False
    with tracer.trace("test"):
        assert _published_span_id() is None

    product.stop()
    assert product._listeners is None


@pytest.mark.parametrize(
    "platform,setting,expected",
    [("linux", True, True), ("linux", False, False), ("darwin", True, False), ("win32", True, False)],
)
def test_thread_context_product_enabled(monkeypatch, platform, setting, expected):
    from ddtrace.internal.opentelemetry import thread_context_product
    from ddtrace.internal.settings._config import config

    monkeypatch.setattr(thread_context_product.sys, "platform", platform)
    monkeypatch.setattr(config, "_otel_thread_context_enabled", setting)

    assert thread_context_product.enabled() is expected


def test_python_context_switch_syncs_active_span(tracer: Tracer):
    with tracer.trace("test") as span:
        if sys.platform == "linux":
            sync_otel_thread_context(None)
        assert _published_span_id() is None

        core.dispatch("python.context.switch")
        assert _published_span_id() == span.span_id

        Context().run(core.dispatch, "python.context.switch")
        # CPython's context watcher restores the outer context after Context.run().
        if sys.implementation.name == "cpython" and sys.version_info >= (3, 14):
            assert _published_span_id() == span.span_id
        else:
            assert _published_span_id() is None

        core.dispatch("python.context.switch")
        assert _published_span_id() == span.span_id


def test_python_context_switch_syncs_active_context(tracer: Tracer):
    context = DDContext(trace_id=123, span_id=456, sampling_priority=1)
    tracer.context_provider.activate(context)
    if sys.platform == "linux":
        sync_otel_thread_context(None)

    core.dispatch("python.context.switch")

    assert _published_context() == (context.trace_id, context.span_id, 1, 0)


def test_asyncio_to_thread_clears_stale_thread_context(tracer: Tracer):
    """Do not expose native TLS left on a reused worker to an untraced to_thread call."""
    ambient_worker = tracer.start_span("ambient-worker")
    try:
        patch_futures()
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=1,
            initializer=tracer.context_provider.activate,
            initargs=(ambient_worker,),
        ) as executor:

            async def exercise():
                asyncio.get_running_loop().set_default_executor(executor)
                assert await asyncio.to_thread(_published_span_id) is None

            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(exercise())
            finally:
                loop.close()
    finally:
        unpatch_futures()
        ambient_worker.finish()


def test_span_context_is_reactivated_after_fork(tracer: Tracer):
    with tracer.trace("test") as span:
        if sys.platform == "linux":  # to satisfy the type checker outside of linux
            sync_otel_thread_context(None)
        pid = os.fork()
        if pid == 0:
            os._exit(0 if _published_span_id() == span.span_id else 1)

        tracer.context_provider.activate(span)
        _, status = os.waitpid(pid, 0)

    assert os.waitstatus_to_exitcode(status) == 0


@pytest.mark.parametrize("terminal", ["exhaustion", "early_close", "application_error", "stream_error", "close_error"])
def test_wsgi_context_transitions_publish_native_context(tracer: Tracer, terminal: str) -> None:
    class Failure(BaseException):
        pass

    failure = Failure("request failed")
    phases: list[str] = []

    def check_context(phase: str) -> None:
        # Read TLS before asking the provider for the active span: that lookup can
        # itself reactivate a parent when the current span has finished.
        published = _published_context()
        active = tracer.current_span()
        assert active is not None
        assert published is not None
        assert published[:2] == (active.trace_id, active.span_id)
        phases.append(phase)

    class Response:
        def __iter__(self) -> Iterator[bytes]:
            check_context("iteration")
            yield b"one"
            check_context("resume")
            if terminal == "stream_error":
                raise failure
            yield b"two"

        def close(self) -> None:
            check_context("close")
            if terminal == "close_error":
                raise failure

    def application(environ: dict[str, Any], start_response: Any) -> Response:
        check_context("application")
        if terminal == "application_error":
            raise failure
        start_response("200 OK", [])
        return Response()

    middleware = DDWSGIMiddleware(application)
    environ = {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": "/stream",
        "SERVER_NAME": "localhost",
        "SERVER_PORT": "80",
        "wsgi.url_scheme": "http",
    }
    with tracer.trace("caller") as caller:
        if terminal == "application_error":
            with pytest.raises(Failure) as raised:
                middleware(environ, lambda *args: None)
            assert raised.value is failure
            check_context("caller")
        else:
            response = middleware(environ, lambda *args: None)
            check_context("after_application")
            assert tracer.current_root_span() is caller
            # A different ambient span ensures reentry restores the current caller,
            # rather than the context captured when the middleware was invoked.
            with tracer.trace("other_caller") as other:
                assert next(response) == b"one"
                check_context("other_caller")
                assert tracer.current_span() is other
                if terminal == "stream_error":
                    with pytest.raises(Failure) as raised:
                        next(response)
                    assert raised.value is failure
                elif terminal == "exhaustion":
                    assert list(response) == [b"two"]
                check_context("other_caller")
                if terminal == "close_error":
                    with pytest.raises(Failure) as raised:
                        response.close()
                    assert raised.value is failure
                else:
                    response.close()
                check_context("other_caller")
                response.close()
                assert phases.count("close") == 1
            check_context("caller")
            assert tracer.current_span() is caller
    assert _published_context() is None


# The span's flush to the (absent) agent logs to stderr.
@pytest.mark.subprocess(err=None)
def test_fallback_installs_when_listeners_register_after_patching():
    """uWSGI masters patch integrations while the products start only in the workers.

    The asyncio integration skips its context-switch fallback when no listener exists at
    patch time; registering the listeners later must install it.
    """
    import asyncio
    import sys

    import ddtrace  # noqa: F401  # plain import: the product is not started
    from ddtrace.internal import core

    assert core.has_listeners("python.context.switch") is False

    from ddtrace.contrib.internal.asyncio import _context_switch
    from ddtrace.contrib.internal.asyncio.patch import patch

    # Patch as the uWSGI master does: the integration is patched, but without a listener
    # its context-switch fallback is skipped.
    patch()
    assert getattr(asyncio, "_datadog_patch", False) is True
    assert _context_switch._installed is False

    from ddtrace.internal.opentelemetry.thread_context import register_otel_thread_context_listener
    from ddtrace.trace import tracer

    listeners = register_otel_thread_context_listener(tracer)
    assert listeners is not None
    activation_listener, context_switch_listener = listeners

    if sys.implementation.name == "cpython" and sys.version_info >= (3, 14):
        # The native context watcher observes the switches, so no fallback is installed.
        from ddtrace.internal.native._native import is_context_watcher_registered

        assert is_context_watcher_registered() is True
        assert _context_switch._installed is False
    else:
        assert _context_switch._installed is True

    from ddtrace.contrib.internal.asyncio.patch import unpatch

    unpatch()
    core.reset_listeners("ddtrace.context_provider.activate", activation_listener)
    core.reset_listeners("python.context.switch", context_switch_listener)
