from importlib import import_module
import sys
from unittest.mock import Mock

import pytest

import ddtrace
from ddtrace.internal.profiling.tracer_hooks import profiler_hooks


def test_native_profiler_available_on_supported_wheels():
    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling import gc_pause
    from ddtrace.internal.datadog.profiling import stack

    supported = sys.platform in {"linux", "darwin"} and sys.maxsize > (1 << 32) and sys.version_info < (3, 16)
    for bridge in (ddup, stack, gc_pause):
        assert bridge.is_available is supported, bridge.failure_msg
    if not supported:
        with pytest.raises(ImportError):
            import_module("ddtrace.profiling.collector._memalloc")
        return

    # datadog-profiling binds _ddup and _stack to the public native facades, and gc_pause stays in ddtrace.
    for historic, packaged in (
        ("ddtrace.internal.datadog.profiling.ddup._ddup", "_ddtrace_native.profiling.ddup"),
        ("ddtrace.internal.datadog.profiling.stack._stack", "_ddtrace_native.profiling.stack"),
        ("ddtrace.internal.datadog.profiling.gc_pause._gc_pause", "_ddtrace_native.profiling.gc_pause._gc_pause"),
    ):
        assert import_module(historic) is import_module(packaged)
    assert import_module("ddtrace.profiling.collector._memalloc") is import_module(
        "_ddtrace_native.profiling.collector._memalloc"
    )
    assert sys.modules["ddtrace.internal.datadog.profiling.stack"] is stack
    assert ddup is not import_module("_ddtrace_native.profiling.ddup")


@pytest.mark.subprocess()
def test_unavailable_profiler_keeps_importable_packages():
    import sys

    # A wheel without the native profiler ships the _ddtrace_native.profiling packages but not their extensions.
    for name in (
        "_ddtrace_native.profiling.collector._memalloc",
        "_ddtrace_native.profiling.ddup._ddup",
        "_ddtrace_native.profiling.gc_pause._gc_pause",
        "_ddtrace_native.profiling.stack._stack",
    ):
        sys.modules[name] = None
    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling import gc_pause
    from ddtrace.internal.datadog.profiling import stack

    assert all(not bridge.is_available and bridge.failure_msg for bridge in (ddup, stack, gc_pause))
    assert sys.modules["ddtrace.internal.datadog.profiling.ddup"] is sys.modules["_datadog_profiling.internal.ddup"]
    assert sys.modules["ddtrace.internal.datadog.profiling.stack"] is sys.modules["_datadog_profiling.internal.stack"]


@pytest.mark.subprocess()
def test_missing_datadog_profiling_keeps_importable_packages():
    import sys

    import pytest

    # Windows installs neither datadog-profiling nor the native profiler.
    for name in (
        "_datadog_profiling",
        "_ddtrace_native.profiling.collector._memalloc",
        "_ddtrace_native.profiling.ddup._ddup",
        "_ddtrace_native.profiling.gc_pause._gc_pause",
        "_ddtrace_native.profiling.stack._stack",
    ):
        sys.modules[name] = None
    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling import gc_pause
    from ddtrace.internal.datadog.profiling import stack
    import ddtrace.profiling

    assert all(not bridge.is_available and bridge.failure_msg for bridge in (ddup, stack, gc_pause))
    assert not ddtrace.profiling.is_available
    with pytest.raises(ImportError):
        ddtrace.profiling.Profiler()


@pytest.mark.subprocess(env=dict(DD_PROFILING_ENABLED="true"), err=None)
def test_missing_datadog_profiling_keeps_tracing():
    import sys

    # An application can install ddtrace without datadog-profiling, as on Windows.
    sys.modules["_datadog_profiling"] = None
    import ddtrace.auto  # noqa: F401
    from ddtrace.internal.profiling import lifecycle
    from ddtrace.internal.profiling import product
    import ddtrace.profiling.auto  # noqa: F401

    # A preload that raised is not left in sys.modules.
    assert "ddtrace.bootstrap.preload" in sys.modules
    assert not product.enabled()
    assert lifecycle.current_profiler() is None


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the crashtracker runs on Linux only")
@pytest.mark.subprocess(env=dict(DD_CRASHTRACKING_ENABLED="true", DD_PROFILING_ENABLED="false"), err=None)
def test_broken_datadog_profiling_keeps_tracing():
    import importlib.abc
    import importlib.util
    import sys

    # datadog-profiling is installed but raises on import, e.g. after a partial upgrade.
    class BrokenSettings(importlib.abc.MetaPathFinder, importlib.abc.Loader):
        def find_spec(self, fullname, path, target=None):
            if fullname == "_datadog_profiling.settings":
                return importlib.util.spec_from_loader(fullname, self)
            return None

        def create_module(self, spec):
            return None

        def exec_module(self, module):
            raise RuntimeError("broken datadog-profiling")

    sys.meta_path.insert(0, BrokenSettings())
    import ddtrace.auto  # noqa: F401
    from ddtrace.internal.core import crashtracking
    from ddtrace.internal.products import manager

    # A preload that raised is not left in sys.modules.
    assert "ddtrace.bootstrap.preload" in sys.modules
    assert crashtracking.is_started()
    assert manager._failed == {"profiler"}
    assert "tracer" in manager.__products__


@pytest.mark.skipif(sys.platform == "win32", reason="datadog-profiling has no Windows wheels")
@pytest.mark.subprocess(err=None)
def test_profiler_uses_no_input_fallback():
    import sys

    from _datadog_profiling import _inputs

    from ddtrace.internal.entry_points import get_entry_points
    from ddtrace.profiling import Profiler

    profiler = Profiler()
    profiler.start()
    try:
        names = {entry_point.name for entry_point, _ in get_entry_points(_inputs.GROUP)}
        assert names == {
            "code_provenance",
            "gitmetadata",
            "heap_gotter",
            "monitoring",
            "process_tags",
            "runtime_id",
            "version",
            "wrapping",
        }
        fallbacks = {name for name in names if _inputs.is_fallback(name, _inputs.load_input(name))}
        # ddtrace.internal.monitoring needs sys.monitoring, which the profiler only uses on Python 3.12+.
        assert fallbacks == ({"monitoring"} if sys.version_info < (3, 12) else set())
    finally:
        profiler.stop()


def test_ddup_forwards_metadata_and_preserves_upload_outcome(monkeypatch):
    from ddtrace.internal.datadog.profiling import ddup

    native = Mock()
    native.upload.return_value = ("{}", "rejected")
    monkeypatch.setattr(ddup, "_ddup", native, raising=False)
    monkeypatch.setattr(ddup, "get_runtime_id", lambda: "runtime")
    monkeypatch.setattr(ddup, "get_process_role", lambda: "worker")
    monkeypatch.setattr(ddup, "get_code_provenance_file", lambda: "/tmp/provenance.json")
    tracer = Mock(agent_trace_url="http://localhost:8126")
    processor = tracer._endpoint_call_counter_span_processor
    processor.reset.return_value = ({"route": 3}, {"route": [42]})
    hooks = profiler_hooks(tracer)

    ddup.config(service="app")
    assert native.config.call_args.kwargs["profiler_version"] == ddtrace.__version__
    assert native.config.call_args.kwargs["service"] == "app"

    assert ddup.upload(
        agent_url=hooks["agent_url"],
        drain_endpoint_counts=hooks["drain_endpoint_counts"],
        enable_code_provenance=True,
    ) == ("{}", "rejected")
    processor.reset.assert_called_once_with()
    native.upload.assert_called_once_with(
        runtime_id="runtime",
        endpoint="http://localhost:8126",
        process_role="worker",
        endpoint_counts={"route": 3},
        endpoint_to_span_ids={"route": [42]},
        code_provenance_file="/tmp/provenance.json",
    )

    ddup.reset(drain_endpoint_counts=hooks["drain_endpoint_counts"])
    assert processor.reset.call_count == 2
    native.reset.assert_called_once_with()
