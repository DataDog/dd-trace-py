"""OTLP capture of meta_struct through both trace writers.

libdatadog exports a meta_struct entry as an OTLP span attribute named after the entry whose value is
a bytes value (``AnyValue.bytes_value``) holding the msgpack the product encoded
(libdd-trace-utils/src/otlp_encoder/mapper.rs, ``collect_span_attributes``). Both writers have to hand
libdatadog the same entries: NativeWriter packs them while encoding the span (``_packed_struct_tags``),
NativeTraceBuffer stores them in the native span when it takes it (``_encode_struct_tags``). Each test
runs against both and asserts on the payload that a collector receives.

The helpers sit at module level because a subprocess test only runs the body of its function.
"""

import importlib.util

import pytest


def _has_otlp_protobuf():
    try:
        return importlib.util.find_spec("opentelemetry.proto") is not None
    except ModuleNotFoundError:
        return False


requires_otlp_protobuf = pytest.mark.skipif(
    not _has_otlp_protobuf(), reason="opentelemetry-proto is not available in this environment"
)
requires_grpc_test_server = pytest.mark.skipif(
    importlib.util.find_spec("grpc") is None,
    reason="The gRPC test receiver is not available in this environment",
)

# The endpoint is fixed because ddtrace reads it when it is first imported, which a test does before it
# can know the port of a receiver bound to a free one. A gRPC test uses the default endpoint instead.
_HTTP_PORT = 14320
_OTLP_ENV = {
    "OTEL_TRACES_EXPORTER": "otlp",
    "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/protobuf",
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": f"http://127.0.0.1:{_HTTP_PORT}/v1/traces",
    "DD_TRACE_SAMPLE_RATE": "1",
}
# NativeWriter is the default writer; the native trace buffer is opt in.
_WRITERS = {"_DD_TRACE_NATIVE_BUFFER_ENABLED": ["false", "true"]}


def _logs_one_drop(stderr):
    # Each span drops two tags, and the process logs only the first drop. The message names the entry and
    # the error type, never the value, which can hold user data.
    return (
        stderr is not None
        and stderr.count("dropped the meta_struct entry") == 1
        and "'ms.unencodable'" in stderr
        and "UnicodeEncodeError" in stderr
        and "lone" not in stderr
    )


def export_spans(build, protocol="http/protobuf", processors=()):
    """Run ``build(tracer)`` against a tracer that exports OTLP and return what a collector received.

    The result maps the name of each exported span to its bytes attributes, the ones libdatadog writes
    for meta_struct entries. The writer that handled the spans is checked against the environment, so a
    test cannot pass on the wrong implementation.
    """
    from tests.opentelemetry.utils import capture_otlp_traces

    with capture_otlp_traces(protocol, port=_HTTP_PORT if protocol == "http/protobuf" else None) as requests:
        from ddtrace.internal.settings._config import config
        from ddtrace.trace import tracer

        if processors:
            tracer.configure(trace_processors=list(processors))
        expected_writer = "NativeTraceBuffer" if config._trace_native_buffer_enabled else "NativeWriter"
        assert type(tracer._span_aggregator.writer).__name__ == expected_writer
        build(tracer)
        tracer.flush()

    return {
        span.name: {
            attribute.key: attribute.value.bytes_value
            for attribute in span.attributes
            if attribute.value.WhichOneof("value") == "bytes_value"
        }
        for request in requests
        for resource_spans in request.resource_spans
        for scope_spans in resource_spans.scope_spans
        for span in scope_spans.spans
    }


@requires_otlp_protobuf
@pytest.mark.subprocess(env=_OTLP_ENV, parametrize=_WRITERS)
def test_pre_encoded_meta_struct_is_exported_byte_identical():
    from ddtrace.internal.native._msgpack import packb
    from tests.opentelemetry.test_otlp_meta_struct import export_spans

    packed = packb({"nested": {"list": [1, 2.5, "three", None], "flag": True}})
    # Bytes that are not msgpack and hold NUL and non-UTF-8 values show that the value stays opaque.
    opaque = bytes(range(256)) + b"\x00\xff"

    def build(tracer):
        with tracer.trace("pre-encoded") as span:
            span._set_meta_struct("ms.packed", packed)
            span._set_meta_struct("ms.opaque", opaque)

    attributes = export_spans(build)
    assert attributes == {"pre-encoded": {"ms.packed": packed, "ms.opaque": opaque}}, attributes


@requires_otlp_protobuf
@requires_grpc_test_server
@pytest.mark.subprocess(
    env={**_OTLP_ENV, "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "grpc", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": None},
    parametrize=_WRITERS,
)
def test_meta_struct_is_exported_over_grpc():
    from ddtrace.internal.native._msgpack import packb
    from tests.opentelemetry.test_otlp_meta_struct import export_spans

    packed = packb({"over": "grpc"})

    def build(tracer):
        with tracer.trace("grpc-span") as span:
            span._set_meta_struct("ms.packed", packed)
            span._set_struct_tag("ms.live", {"edited": False})
            span._get_struct_tag("ms.live")["edited"] = True

    attributes = export_spans(build, protocol="grpc")
    assert set(attributes) == {"grpc-span"}
    assert attributes["grpc-span"].keys() == {"ms.packed", "ms.live"}
    assert attributes["grpc-span"]["ms.packed"] == packed
    assert attributes["grpc-span"]["ms.live"] == packb({"edited": True})


@requires_otlp_protobuf
@pytest.mark.subprocess(env=_OTLP_ENV, parametrize=_WRITERS)
def test_struct_tag_edited_before_finish_exports_final_value():
    from ddtrace.internal.native._msgpack import packb
    from tests.opentelemetry.test_otlp_meta_struct import export_spans

    def build(tracer):
        with tracer.trace("edited") as span:
            span._set_struct_tag("ms.mutated", {"stage": "first"})
            # The dict is live: an edit after the set must reach the payload.
            span._get_struct_tag("ms.mutated")["stage"] = "second"
            span._get_struct_tag("ms.mutated")["added"] = [1, 2]
            span._set_struct_tag("ms.replaced", {"stage": "first"})
            span._set_struct_tag("ms.replaced", {"stage": "replaced"})

    attributes = export_spans(build)
    assert attributes.keys() == {"edited"}
    assert attributes["edited"].keys() == {"ms.mutated", "ms.replaced"}
    assert attributes["edited"]["ms.mutated"] == packb({"stage": "second", "added": [1, 2]})
    assert attributes["edited"]["ms.replaced"] == packb({"stage": "replaced"})


@requires_otlp_protobuf
@pytest.mark.subprocess(env=_OTLP_ENV, parametrize=_WRITERS)
def test_struct_tag_edited_in_trace_processor_exports_final_value():
    from ddtrace.internal.native._msgpack import packb
    from ddtrace.trace import TraceFilter
    from tests.opentelemetry.test_otlp_meta_struct import export_spans

    class EditStructs(TraceFilter):
        def process_trace(self, trace):
            for span in trace:
                span._get_struct_tag("ms.edited")["edited_by"] = "processor"
                span._set_struct_tag("ms.replaced", {"stage": "processor"})
                span._set_struct_tag("ms.added", {"stage": "processor"})
                span._set_meta_struct("ms.pre_replaced", packb({"stage": "processor"}))
            return trace

    def build(tracer):
        with tracer.trace("processed") as span:
            span._set_struct_tag("ms.edited", {"edited_by": "span"})
            span._set_struct_tag("ms.replaced", {"stage": "span"})
            span._set_meta_struct("ms.pre_replaced", packb({"stage": "span"}))

    attributes = export_spans(build, processors=[EditStructs()])
    assert attributes.keys() == {"processed"}
    assert attributes["processed"].keys() == {"ms.edited", "ms.replaced", "ms.added", "ms.pre_replaced"}
    assert attributes["processed"]["ms.edited"] == packb({"edited_by": "processor"})
    assert attributes["processed"]["ms.replaced"] == packb({"stage": "processor"})
    assert attributes["processed"]["ms.added"] == packb({"stage": "processor"})
    assert attributes["processed"]["ms.pre_replaced"] == packb({"stage": "processor"})


@requires_otlp_protobuf
@pytest.mark.subprocess(env=_OTLP_ENV, parametrize=_WRITERS)
def test_removed_meta_struct_before_finish_is_not_exported():
    from ddtrace.internal.native._msgpack import packb
    from tests.opentelemetry.test_otlp_meta_struct import export_spans

    kept = packb({"kept": "pre-encoded"})

    def build(tracer):
        with tracer.trace("removed") as span:
            span._set_struct_tag("ms.removed_live", {"gone": True})
            span._set_struct_tag("ms.kept_live", {"kept": "live"})
            span._set_meta_struct("ms.removed_pre", packb({"gone": True}))
            span._set_meta_struct("ms.kept_pre", kept)
            assert span._remove_struct_tag("ms.removed_live") == {"gone": True}
            assert span._remove_meta_struct("ms.removed_pre") == packb({"gone": True})

    attributes = export_spans(build)
    assert attributes.keys() == {"removed"}
    assert attributes["removed"].keys() == {"ms.kept_live", "ms.kept_pre"}
    assert attributes["removed"]["ms.kept_live"] == packb({"kept": "live"})
    assert attributes["removed"]["ms.kept_pre"] == kept


@requires_otlp_protobuf
@pytest.mark.subprocess(env=_OTLP_ENV, parametrize=_WRITERS)
def test_removed_meta_struct_in_trace_processor_is_not_exported():
    from ddtrace.internal.native._msgpack import packb
    from ddtrace.trace import TraceFilter
    from tests.opentelemetry.test_otlp_meta_struct import export_spans

    kept = packb({"kept": "pre-encoded"})

    class RemoveStructs(TraceFilter):
        def process_trace(self, trace):
            for span in trace:
                span._remove_struct_tag("ms.removed_live")
                span._remove_meta_struct("ms.removed_pre")
            return trace

    def build(tracer):
        with tracer.trace("removed") as span:
            span._set_struct_tag("ms.removed_live", {"gone": True})
            span._set_struct_tag("ms.kept_live", {"kept": "live"})
            span._set_meta_struct("ms.removed_pre", packb({"gone": True}))
            span._set_meta_struct("ms.kept_pre", kept)

    attributes = export_spans(build, processors=[RemoveStructs()])
    assert attributes.keys() == {"removed"}
    assert attributes["removed"].keys() == {"ms.kept_live", "ms.kept_pre"}
    assert attributes["removed"]["ms.kept_live"] == packb({"kept": "live"})
    assert attributes["removed"]["ms.kept_pre"] == kept


@requires_otlp_protobuf
@pytest.mark.subprocess(env=_OTLP_ENV, parametrize=_WRITERS)
def test_live_struct_tag_wins_over_pre_encoded_value_with_the_same_key():
    from ddtrace.internal.native._msgpack import packb
    from ddtrace.trace import TraceFilter
    from tests.opentelemetry.test_otlp_meta_struct import export_spans

    class RemoveLive(TraceFilter):
        def process_trace(self, trace):
            for span in trace:
                if span.name == "live-removed":
                    span._remove_struct_tag("ms.same")
            return trace

    def build(tracer):
        with tracer.trace("live-first") as span:
            span._set_struct_tag("ms.same", {"from": "live"})
            span._set_meta_struct("ms.same", packb({"from": "pre-encoded"}))
        with tracer.trace("pre-first") as span:
            span._set_meta_struct("ms.same", packb({"from": "pre-encoded"}))
            span._set_struct_tag("ms.same", {"from": "live"})
        with tracer.trace("live-removed") as span:
            span._set_meta_struct("ms.same", packb({"from": "pre-encoded"}))
            span._set_struct_tag("ms.same", {"from": "live"})

    attributes = export_spans(build, processors=[RemoveLive()])
    assert attributes.keys() == {"live-first", "pre-first", "live-removed"}
    assert {name: value["ms.same"] for name, value in attributes.items()} == {
        "live-first": packb({"from": "live"}),
        "pre-first": packb({"from": "live"}),
        # Once the live tag is gone, nothing hides the pre-encoded value any more.
        "live-removed": packb({"from": "pre-encoded"}),
    }
    assert all(value.keys() == {"ms.same"} for value in attributes.values())


@requires_otlp_protobuf
@pytest.mark.subprocess(env=_OTLP_ENV, parametrize=_WRITERS, err=_logs_one_drop)
def test_unencodable_struct_tag_is_dropped_and_span_is_still_exported():
    from ddtrace.internal.native._msgpack import packb
    from tests.opentelemetry.test_otlp_meta_struct import export_spans

    pre_encoded = packb({"survives": True})

    def build(tracer):
        for name in ("first", "second"):
            with tracer.trace(name) as span:
                # The packer rejects a string that is not valid UTF-8, as a value and as a key.
                span._set_struct_tag("ms.unencodable", {"value": "lone\ud800surrogate"})
                span._set_struct_tag("ms.bad\ud800key", {"value": 1})
                span._set_struct_tag("ms.live", {"survives": name})
                span._set_meta_struct("ms.pre", pre_encoded)

    attributes = export_spans(build)
    assert attributes.keys() == {"first", "second"}
    for name in ("first", "second"):
        assert attributes[name].keys() == {"ms.live", "ms.pre"}
        assert attributes[name]["ms.live"] == packb({"survives": name})
        assert attributes[name]["ms.pre"] == pre_encoded
