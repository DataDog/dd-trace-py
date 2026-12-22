from importlib import import_module
import sys
from unittest.mock import Mock

import pytest

import ddtrace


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

    for package, extension in (("ddup", "_ddup"), ("stack", "_stack"), ("gc_pause", "_gc_pause")):
        historic = f"ddtrace.internal.datadog.profiling.{package}"
        packaged = f"_ddtrace_native.profiling.{package}"
        assert import_module(f"{historic}.{extension}") is import_module(f"{packaged}.{extension}")
    assert import_module("ddtrace.profiling.collector._memalloc") is import_module(
        "_ddtrace_native.profiling.collector._memalloc"
    )
    assert sys.modules["ddtrace.internal.datadog.profiling.stack"] is stack
    assert ddup is not import_module("_ddtrace_native.profiling.ddup")


@pytest.mark.subprocess()
def test_unavailable_profiler_keeps_importable_packages():
    import sys

    # Block the compiled extensions, not `_ddtrace_native.profiling` itself.
    # ddtrace-native 0.3.0 does `from . import profiling` in `_ddtrace_native.__init__`,
    # so poisoning the parent package breaks loading `_ddtrace_native` (and thus
    # ddtrace) before the bridge try/except can mark is_available=False.
    sys.modules["_ddtrace_native.profiling.ddup._ddup"] = None
    sys.modules["_ddtrace_native.profiling.stack._stack"] = None
    sys.modules["_ddtrace_native.profiling.gc_pause._gc_pause"] = None
    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling import gc_pause
    from ddtrace.internal.datadog.profiling import stack

    assert all(not bridge.is_available and bridge.failure_msg for bridge in (ddup, stack, gc_pause))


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

    ddup.config(service="app")
    assert native.config.call_args.kwargs["profiler_version"] == ddtrace.__version__
    assert native.config.call_args.kwargs["service"] == "app"

    assert ddup.upload(tracer=tracer, enable_code_provenance=True) == ("{}", "rejected")
    processor.reset.assert_called_once_with()
    native.upload.assert_called_once_with(
        runtime_id="runtime",
        endpoint="http://localhost:8126",
        process_role="worker",
        endpoint_counts={"route": 3},
        endpoint_to_span_ids={"route": [42]},
        code_provenance_file="/tmp/provenance.json",
    )

    ddup.reset(tracer=tracer)
    assert processor.reset.call_count == 2
    native.reset.assert_called_once_with()
