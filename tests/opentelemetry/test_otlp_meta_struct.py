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

# The exporter reads OTEL_EXPORTER_OTLP_TRACES_ENDPOINT when ddtrace is first imported, so
# export_spans points it at the receiver's port before that import. Each receiver binds an ephemeral
# port: parallel subprocess cases never compete for one, and an inherited endpoint or agent hostname
# cannot redirect the spans away from the local receiver.
_OTLP_ENV = {
    "OTEL_TRACES_EXPORTER": "otlp",
    "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/protobuf",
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


def export_spans(build, protocol="http/protobuf", processors=None):
    """Run ``build(tracer)`` against a tracer that exports OTLP and return what a collector received.

    Returns the bytes attributes of each exported span, keyed by span name, paired with whatever
    ``build`` returned, which is where a test keeps the values it expects to find in the payload.
    ``processors`` is an optional zero-argument callable returning the trace processors to install;
    like ``build``, it only runs once ddtrace has been imported, so both may import from it.

    No test code may import ddtrace before this helper is entered: the OTLP endpoint is read at first
    import, so the receiver's port can only be configured ahead of it. The writer that handled the
    spans is checked against the environment parameter the subprocess was spawned with, so a test
    cannot pass on the wrong implementation, and the tracer is shut down while the receiver is still
    up so the writer's in-flight sends are awaited.
    """
    import os
    import sys

    if "ddtrace" in sys.modules:
        raise AssertionError("ddtrace is already imported: export_spans must pin the OTLP endpoint first")

    from tests.opentelemetry.utils import capture_otlp_traces

    with capture_otlp_traces(protocol, port=0) as requests:
        # The signal-specific endpoint wins over any inherited OTLP setting, and the path is only
        # appended for the HTTP protocols: a gRPC endpoint is used verbatim.
        path = "" if protocol == "grpc" else "/v1/traces"
        os.environ["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] = f"http://127.0.0.1:{requests.port}{path}"

        from ddtrace.trace import tracer

        if processors:
            tracer.configure(trace_processors=list(processors()))
        native_buffer_requested = os.environ["_DD_TRACE_NATIVE_BUFFER_ENABLED"] == "true"
        expected_writer = "NativeTraceBuffer" if native_buffer_requested else "NativeWriter"
        assert type(tracer._span_aggregator.writer).__name__ == expected_writer
        expected = build(tracer)
        tracer.flush()
        # flush() can return while NativeWriter's periodic worker is still sending; shutdown waits for
        # the writer before the receiver closes.
        tracer.shutdown()

    spans = (
        span
        for request in requests
        for resource_spans in request.resource_spans
        for scope_spans in resource_spans.scope_spans
        for span in scope_spans.spans
    )
    attributes_by_span = {}
    for span in spans:
        attributes = {}
        for attribute in span.attributes:
            value_type = attribute.value.WhichOneof("value")
            if attribute.key.startswith("ms."):
                # A meta_struct entry must ship as a single bytes attribute: collapsing them without
                # checking hides a duplicate key and a removed one re-exported as another type.
                assert value_type == "bytes_value", (span.name, attribute.key, value_type)
                assert attribute.key not in attributes, (span.name, attribute.key)
            if value_type == "bytes_value":
                attributes[attribute.key] = attribute.value.bytes_value
        attributes_by_span[span.name] = attributes
    return attributes_by_span, expected


@requires_otlp_protobuf
@pytest.mark.subprocess(env=_OTLP_ENV, parametrize=_WRITERS)
def test_pre_encoded_meta_struct_is_exported_byte_identical():
    from tests.opentelemetry.test_otlp_meta_struct import export_spans

    def build(tracer):
        from ddtrace.internal.native._msgpack import packb

        packed = packb({"nested": {"list": [1, 2.5, "three", None], "flag": True}})
        # Bytes that are not msgpack and hold NUL and non-UTF-8 values show that the value stays opaque.
        opaque = bytes(range(256)) + b"\x00\xff"
        with tracer.trace("pre-encoded") as span:
            span._set_meta_struct("ms.packed", packed)
            span._set_meta_struct("ms.opaque", opaque)
        return {"ms.packed": packed, "ms.opaque": opaque}

    attributes, expected = export_spans(build)
    assert attributes == {"pre-encoded": expected}, attributes


@requires_otlp_protobuf
@requires_grpc_test_server
@pytest.mark.subprocess(env={**_OTLP_ENV, "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "grpc"}, parametrize=_WRITERS)
def test_meta_struct_is_exported_over_grpc():
    from tests.opentelemetry.test_otlp_meta_struct import export_spans

    def build(tracer):
        from ddtrace.internal.native._msgpack import packb

        packed = packb({"over": "grpc"})
        with tracer.trace("grpc-span") as span:
            span._set_meta_struct("ms.packed", packed)
            span._set_struct_tag("ms.live", {"edited": False})
            span._get_struct_tag("ms.live")["edited"] = True
        return {"ms.packed": packed, "ms.live": packb({"edited": True})}

    attributes, expected = export_spans(build, protocol="grpc")
    assert attributes.keys() == {"grpc-span"}
    assert attributes["grpc-span"] == expected, attributes


@requires_otlp_protobuf
@pytest.mark.subprocess(env=_OTLP_ENV, parametrize=_WRITERS)
def test_struct_tag_edited_before_finish_exports_final_value():
    from tests.opentelemetry.test_otlp_meta_struct import export_spans

    def build(tracer):
        from ddtrace.internal.native._msgpack import packb

        with tracer.trace("edited") as span:
            span._set_struct_tag("ms.mutated", {"stage": "first"})
            # The dict is live: an edit after the set must reach the payload.
            span._get_struct_tag("ms.mutated")["stage"] = "second"
            span._get_struct_tag("ms.mutated")["added"] = [1, 2]
            span._set_struct_tag("ms.replaced", {"stage": "first"})
            span._set_struct_tag("ms.replaced", {"stage": "replaced"})
        return {
            "ms.mutated": packb({"stage": "second", "added": [1, 2]}),
            "ms.replaced": packb({"stage": "replaced"}),
        }

    attributes, expected = export_spans(build)
    assert attributes.keys() == {"edited"}
    assert attributes["edited"] == expected, attributes


@requires_otlp_protobuf
@pytest.mark.subprocess(env=_OTLP_ENV, parametrize=_WRITERS)
def test_struct_tag_edited_in_trace_processor_exports_final_value():
    from tests.opentelemetry.test_otlp_meta_struct import export_spans

    def processors():
        from ddtrace.trace import TraceFilter

        class EditStructs(TraceFilter):
            def process_trace(self, trace):
                from ddtrace.internal.native._msgpack import packb

                for span in trace:
                    span._get_struct_tag("ms.edited")["edited_by"] = "processor"
                    span._set_struct_tag("ms.replaced", {"stage": "processor"})
                    span._set_struct_tag("ms.added", {"stage": "processor"})
                    span._set_meta_struct("ms.pre_replaced", packb({"stage": "processor"}))
                return trace

        return [EditStructs()]

    def build(tracer):
        from ddtrace.internal.native._msgpack import packb

        with tracer.trace("processed") as span:
            span._set_struct_tag("ms.edited", {"edited_by": "span"})
            span._set_struct_tag("ms.replaced", {"stage": "span"})
            span._set_meta_struct("ms.pre_replaced", packb({"stage": "span"}))
        return {
            "ms.edited": packb({"edited_by": "processor"}),
            "ms.replaced": packb({"stage": "processor"}),
            "ms.added": packb({"stage": "processor"}),
            "ms.pre_replaced": packb({"stage": "processor"}),
        }

    attributes, expected = export_spans(build, processors=processors)
    assert attributes.keys() == {"processed"}
    assert attributes["processed"] == expected, attributes


@requires_otlp_protobuf
@pytest.mark.subprocess(env=_OTLP_ENV, parametrize=_WRITERS)
def test_removed_meta_struct_before_finish_is_not_exported():
    from tests.opentelemetry.test_otlp_meta_struct import export_spans

    def build(tracer):
        from ddtrace.internal.native._msgpack import packb

        kept = packb({"kept": "pre-encoded"})
        with tracer.trace("removed") as span:
            span._set_struct_tag("ms.removed_live", {"gone": True})
            span._set_struct_tag("ms.kept_live", {"kept": "live"})
            span._set_meta_struct("ms.removed_pre", packb({"gone": True}))
            span._set_meta_struct("ms.kept_pre", kept)
            assert span._remove_struct_tag("ms.removed_live") == {"gone": True}
            assert span._remove_meta_struct("ms.removed_pre") == packb({"gone": True})
        return {"ms.kept_live": packb({"kept": "live"}), "ms.kept_pre": kept}

    attributes, expected = export_spans(build)
    assert attributes.keys() == {"removed"}
    assert attributes["removed"] == expected, attributes


@requires_otlp_protobuf
@pytest.mark.subprocess(env=_OTLP_ENV, parametrize=_WRITERS)
def test_removed_meta_struct_in_trace_processor_is_not_exported():
    from tests.opentelemetry.test_otlp_meta_struct import export_spans

    def processors():
        from ddtrace.trace import TraceFilter

        class RemoveStructs(TraceFilter):
            def process_trace(self, trace):
                for span in trace:
                    span._remove_struct_tag("ms.removed_live")
                    span._remove_meta_struct("ms.removed_pre")
                return trace

        return [RemoveStructs()]

    def build(tracer):
        from ddtrace.internal.native._msgpack import packb

        kept = packb({"kept": "pre-encoded"})
        with tracer.trace("removed") as span:
            span._set_struct_tag("ms.removed_live", {"gone": True})
            span._set_struct_tag("ms.kept_live", {"kept": "live"})
            span._set_meta_struct("ms.removed_pre", packb({"gone": True}))
            span._set_meta_struct("ms.kept_pre", kept)
        return {"ms.kept_live": packb({"kept": "live"}), "ms.kept_pre": kept}

    attributes, expected = export_spans(build, processors=processors)
    assert attributes.keys() == {"removed"}
    assert attributes["removed"] == expected, attributes


@requires_otlp_protobuf
@pytest.mark.subprocess(env=_OTLP_ENV, parametrize=_WRITERS)
def test_live_struct_tag_wins_over_pre_encoded_value_with_the_same_key():
    from tests.opentelemetry.test_otlp_meta_struct import export_spans

    def processors():
        from ddtrace.trace import TraceFilter

        class RemoveLive(TraceFilter):
            def process_trace(self, trace):
                for span in trace:
                    if span.name == "live-removed":
                        span._remove_struct_tag("ms.same")
                return trace

        return [RemoveLive()]

    def build(tracer):
        from ddtrace.internal.native._msgpack import packb

        with tracer.trace("live-first") as span:
            span._set_struct_tag("ms.same", {"from": "live"})
            span._set_meta_struct("ms.same", packb({"from": "pre-encoded"}))
        with tracer.trace("pre-first") as span:
            span._set_meta_struct("ms.same", packb({"from": "pre-encoded"}))
            span._set_struct_tag("ms.same", {"from": "live"})
        with tracer.trace("live-removed") as span:
            span._set_meta_struct("ms.same", packb({"from": "pre-encoded"}))
            span._set_struct_tag("ms.same", {"from": "live"})
        return {
            "live-first": packb({"from": "live"}),
            "pre-first": packb({"from": "live"}),
            # Once the live tag is gone, nothing hides the pre-encoded value any more.
            "live-removed": packb({"from": "pre-encoded"}),
        }

    attributes, expected = export_spans(build, processors=processors)
    assert attributes.keys() == expected.keys()
    assert all(value.keys() == {"ms.same"} for value in attributes.values())
    assert {name: value["ms.same"] for name, value in attributes.items()} == expected


@requires_otlp_protobuf
@pytest.mark.subprocess(env=_OTLP_ENV, parametrize=_WRITERS, err=_logs_one_drop)
def test_unencodable_struct_tag_is_dropped_and_span_is_still_exported():
    from tests.opentelemetry.test_otlp_meta_struct import export_spans

    def build(tracer):
        from ddtrace.internal.native._msgpack import packb

        pre_encoded = packb({"survives": True})
        for name in ("first", "second"):
            with tracer.trace(name) as span:
                # The packer rejects a string that is not valid UTF-8, as a value and as a key.
                span._set_struct_tag("ms.unencodable", {"value": "lone\ud800surrogate"})
                span._set_struct_tag("ms.bad\ud800key", {"value": 1})
                span._set_struct_tag("ms.live", {"survives": name})
                span._set_meta_struct("ms.pre", pre_encoded)
        return {name: {"ms.live": packb({"survives": name}), "ms.pre": pre_encoded} for name in ("first", "second")}

    attributes, expected = export_spans(build)
    assert attributes.keys() == {"first", "second"}
    assert attributes == expected, attributes
