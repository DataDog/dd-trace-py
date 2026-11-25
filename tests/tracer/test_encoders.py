import contextlib
import json
import random
import string
import threading
from unittest import TestCase

from hypothesis import given
from hypothesis import settings
from hypothesis.strategies import dictionaries
from hypothesis.strategies import floats
from hypothesis.strategies import integers
from hypothesis.strategies import text
import msgpack
import pytest

from ddtrace._trace._span_link import SpanLink
from ddtrace._trace._span_pointer import _SpanPointerDirection
from ddtrace.constants import _ORIGIN_KEY as ORIGIN_KEY
from ddtrace.ext import SpanTypes
from ddtrace.ext.ci import CI_APP_TEST_ORIGIN
from ddtrace.internal._encoding import BufferFull
from ddtrace.internal._encoding import BufferItemTooLarge
from ddtrace.internal._encoding import ListStringTable
from ddtrace.internal._encoding import MsgpackStringTable
from ddtrace.internal.encoding import MSGPACK_ENCODERS
from ddtrace.internal.encoding import JSONEncoder
from ddtrace.internal.encoding import JSONEncoderV2
from ddtrace.internal.encoding import MsgpackEncoderV04
from ddtrace.internal.encoding import MsgpackEncoderV05
from ddtrace.internal.encoding import _EncoderBase
from ddtrace.trace import Context
from ddtrace.trace import Span


_ORIGIN_KEY = ORIGIN_KEY.encode()


def span_to_tuple(span: Span) -> tuple:
    return (
        span.service,
        span.name,
        span.resource,
        span._trace_id_64bits or 0,
        span.span_id or 0,
        span.parent_id or 0,
        span.start_ns or 0,
        span.duration_ns or 0,
        int(bool(span.error)),
        span.get_tags() or {},
        span.get_metrics() or {},
        span.span_type,
    )


def rands(size=6, chars=string.ascii_uppercase + string.digits):
    return "".join(random.choice(chars) for _ in range(size))


def gen_trace(nspans=1000, ntags=50, key_size=15, value_size=20, nmetrics=10):
    root = None
    trace = []
    for i in range(0, nspans):
        parent_id = root.span_id if root else None
        with Span(
            "span_name",
            resource="/fsdlajfdlaj/afdasd%s" % i,
            service="myservice",
            parent_id=parent_id,
            # All spans in a trace must share a trace_id
            trace_id=root.trace_id if root else None,
        ) as span:
            span._parent = root
            span.set_tags({rands(key_size): rands(value_size) for _ in range(0, ntags)})

            # only apply a span type to the root span
            if not root:
                span.span_type = "web"

            for _ in range(0, nmetrics):
                span.set_tag(rands(key_size), random.randint(0, 2**16))

            trace.append(span)

            if not root:
                root = span

    return trace


class RefMsgpackEncoder(_EncoderBase):
    content_type = "application/msgpack"

    def normalize(self, span):
        raise NotImplementedError()

    def encode_traces(self, traces):
        normalized_traces = [[self.normalize(span) for span in trace] for trace in traces]
        return self.encode(normalized_traces)[0][0]

    def encode(self, obj):
        return [(msgpack.packb(obj), len(obj))]

    @staticmethod
    def decode(data):
        return msgpack.unpackb(data, raw=True, strict_map_key=False)


class RefMsgpackEncoderV04(RefMsgpackEncoder):
    def normalize(self, span):
        d = RefMsgpackEncoderV04._span_to_dict(span)
        if not d["error"]:
            del d["error"]
        if not d["parent_id"]:
            del d["parent_id"]
        return d


class RefMsgpackEncoderV05(RefMsgpackEncoder):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.string_table = ListStringTable()
        self.string_table.index(ORIGIN_KEY)

    def _index_or_value(self, value):
        if value is None:
            return 0

        if isinstance(value, str):
            return self.string_table.index(value)

        if isinstance(value, dict):
            return {self._index_or_value(k): self._index_or_value(v) for k, v in value.items()}

        return value

    def normalize(self, span):
        return tuple(self._index_or_value(_) for _ in span_to_tuple(span))

    def encode(self, obj):
        try:
            return super().encode([list(self.string_table), obj])
        finally:
            self.string_table = ListStringTable()
            self.string_table.index(ORIGIN_KEY)


REF_MSGPACK_ENCODERS = {
    "v0.4": RefMsgpackEncoderV04,
    "v0.5": RefMsgpackEncoderV05,
}


class TestEncoders(TestCase):
    """
    Ensures that Encoders serialize the payload as expected.
    """

    def test_encode_traces_json(self):
        # test encoding for JSON format
        traces = [
            [
                Span(name="client.testing", links=[SpanLink(trace_id=12345, span_id=678990)]),
                Span(name="client.testing"),
            ],
            [
                Span(name="client.testing"),
                Span(name="client.testing"),
            ],
            [
                Span(name=b"client.testing"),
                Span(name=b"client.testing"),
            ],
        ]

        encoder = JSONEncoder()
        spans = encoder.encode_traces(traces)
        items = json.loads(spans)

        # test the encoded output that should be a string
        # and the output must be flatten
        assert isinstance(spans, str)
        assert len(items) == 3
        assert len(items[0]) == 2
        assert len(items[0][0]["span_links"]) == 1
        assert len(items[1]) == 2
        assert len(items[2]) == 2
        for i in range(3):
            for j in range(2):
                assert "client.testing" == items[i][j]["name"]

    def test_encode_traces_json_v2(self):
        # test encoding for JSON format
        traces = [
            [
                Span(name="client.testing", span_id=0xAAAAAA, links=[SpanLink(trace_id=12345, span_id=67890)]),
                Span(name="client.testing", span_id=0xAAAAAA),
            ],
            [
                Span(name="client.testing", span_id=0xAAAAAA),
                Span(name="client.testing", span_id=0xAAAAAA),
            ],
            [
                Span(name=b"client.testing", span_id=0xAAAAAA),
                Span(name=b"client.testing", span_id=0xAAAAAA),
            ],
        ]

        encoder = JSONEncoderV2()
        spans = encoder.encode_traces(traces)
        items = json.loads(spans)["traces"]
        # test the encoded output that should be a string
        # and the output must be flatten
        assert isinstance(spans, str)
        assert len(items) == 3
        assert len(items[0]) == 2
        assert len(items[0][0]["span_links"]) == 1
        assert len(items[1]) == 2
        assert len(items[2]) == 2
        for i in range(3):
            for j in range(2):
                assert "client.testing" == items[i][j]["name"]
                assert isinstance(items[i][j]["span_id"], str)
                assert items[i][j]["span_id"] == "0000000000AAAAAA"


def test_encode_meta_struct():
    # test encoding for MsgPack format
    # Add error case with recovery
    encoder = MSGPACK_ENCODERS["v0.4"](1 << 11, 1 << 11)
    super_span = Span(name="client.testing", trace_id=1)

    class T:
        pass

    payload = {
        "tttt": {"iuopç": [{"abcd": 1, "bcde": True}, {}]},
        "zzzz": b"\x93\x01\x02\x03",
        "ZZZZ": [1, 2, 3],
        "error_object": object(),
        "error_integer": 1 << 129,
        "list": [{}, {"x": "a"}, {"error_custom": T()}],
    }
    payload_expected = {
        "tttt": {"iuopç": [{"abcd": 1, "bcde": True}, {}]},
        "zzzz": b"\x93\x01\x02\x03",
        "ZZZZ": [1, 2, 3],
        "error_object": "Can not serialize [object] object",
        "error_integer": "Integer value out of range",
        "list": [{}, {"x": "a"}, {"error_custom": "Can not serialize [T] object"}],
    }

    super_span._set_struct_tag("payload", payload)
    super_span.set_tag("payload", "meta_payload")
    encoder.put(
        [
            super_span,
            Span(name="client.testing", trace_id=1),
        ]
    )

    encoded_traces = encoder.encode()
    assert encoded_traces, "Expected encoded traces but got empty list"
    [(spans, _)] = encoded_traces
    items = decode(spans)
    assert isinstance(spans, bytes)
    assert len(items) == 1
    assert len(items[0]) == 2
    assert items[0][0][b"trace_id"] == items[0][1][b"trace_id"]
    for j in range(2):
        assert b"client.testing" == items[0][j][b"name"]
    assert msgpack.unpackb(items[0][0][b"meta_struct"][b"payload"]) == payload_expected


def decode(obj, reconstruct=True):
    unpacked = msgpack.unpackb(obj, raw=True, strict_map_key=False)

    if not unpacked or not unpacked[0]:
        return unpacked

    if isinstance(unpacked[0][0], bytes) and reconstruct:
        # v0.5
        table, _traces = unpacked

        def resolve(span):
            return (
                table[span[0]],
                table[span[1]],
                table[span[2]],
                span[3],
                span[4],
                span[5],
                span[6],
                span[7],
                span[8],
                {table[k]: table[v] for k, v in span[9].items()},
                {table[k]: v for k, v in span[10].items()},
                table[span[11]],
            )

        traces = [[resolve(span) for span in trace] for trace in _traces]
    else:
        traces = unpacked

    return traces


def allencodings(f):
    return pytest.mark.parametrize("encoding", MSGPACK_ENCODERS.keys())(f)


def test_msgpack_encoding_after_an_exception_was_raised():
    """Ensure that the encoder's state is consistent after an Exception is raised during encoding"""
    # Encode a trace after a rollback/BufferFull occurs exception
    rolledback_encoder = MsgpackEncoderV05(1 << 12, 1 << 12)
    trace = gen_trace(nspans=1, ntags=100, nmetrics=100, key_size=10, value_size=10)
    rand_string = rands(size=20, chars=string.ascii_letters)
    # trace only has one span
    trace[0]._set_attribute("some_tag", rand_string)
    try:
        # Encode a trace that will trigger a rollback/BufferItemTooLarge exception
        # BufferFull is not raised since only one span is being encoded
        rolledback_encoder.put(trace)
    except BufferItemTooLarge:
        pass
    else:
        pytest.fail("Encoding the trace did not overflow the trace buffer. We should increase the size of the span.")
    # Successfully encode a small trace
    small_trace = gen_trace(nspans=1, ntags=0, nmetrics=0)
    # Add a tag to the small trace that was previously encoded in the encoder's StringTable
    small_trace[0]._set_attribute("previously_encoded_string", rand_string)
    rolledback_encoder.put(small_trace)

    # Encode a trace without triggering a rollback/BufferFull exception
    ref_encoder = MsgpackEncoderV05(1 << 20, 1 << 20)
    ref_encoder.put(small_trace)

    # Ensure the two encoders have the same state
    assert rolledback_encoder.encode() == ref_encoder.encode()


@allencodings
def test_custom_msgpack_encode(encoding):
    encoder = MSGPACK_ENCODERS[encoding](1 << 20, 1 << 20)
    refencoder = REF_MSGPACK_ENCODERS[encoding]()

    trace = gen_trace(nspans=50)

    # Note that we assert on the decoded versions because the encoded
    # can vary due to non-deterministic map key/value positioning
    encoder.put(trace)
    encoded_traces = encoder.encode()
    assert encoded_traces, "Expected non-empty traces"
    assert decode(refencoder.encode_traces([trace])) == decode(encoded_traces[0][0])

    ref_encoded = refencoder.encode_traces([trace, trace])
    encoder.put(trace)
    encoder.put(trace)
    encoded_traces = encoder.encode()
    assert encoded_traces, "Expected encoded traces but got empty list"
    [(encoded, _)] = encoded_traces
    assert decode(encoded) == decode(ref_encoded)

    # Empty trace (not that this should be done in practice)
    encoder.put([])
    encoded_traces = encoder.encode()
    assert encoded_traces, "Expected non-empty traces"
    assert decode(refencoder.encode_traces([[]])) == decode(encoded_traces[0][0])

    s = Span(None)
    # Need to .finish() to have a duration since the old implementation will not encode
    # duration_ns, the new one will encode as None
    s.finish()
    encoder.put([s])
    encoded_traces = encoder.encode()
    assert encoded_traces, "Expected non-empty traces"
    assert decode(refencoder.encode_traces([[s]])) == decode(encoded_traces[0][0])


def span_type_span():
    s = Span("span_name")
    s.span_type = SpanTypes.WEB
    return s


@allencodings
@pytest.mark.parametrize(
    "span",
    [
        Span("span_name", span_type=SpanTypes.WEB),
        Span("span_name", resource="/my-resource"),
        Span("span_name", service="my-svc"),
        span_type_span(),
    ],
)
def test_msgpack_span_property_variations(encoding, span):
    refencoder = REF_MSGPACK_ENCODERS[encoding]()
    encoder = MSGPACK_ENCODERS[encoding](1 << 10, 1 << 10)

    # Finish the span to ensure a duration exists.
    span.finish()

    trace = [span]
    encoder.put(trace)
    encoded_traces = encoder.encode()
    assert encoded_traces, "Expected non-empty traces"
    assert decode(refencoder.encode_traces([trace])) == decode(encoded_traces[0][0])


@allencodings
def test_long_span_start(encoding):
    encoder = MSGPACK_ENCODERS[encoding](1 << 10, 1 << 10)

    # Start a span a very long time ago
    span = Span(None)
    span.start = -62135596700
    span.finish()

    trace = [span]
    encoder.put(trace)
    assert decode(encoder.encode()[0][0]) is not None


@allencodings
def test_span_encoding_large_resource(encoding):
    encoder = MSGPACK_ENCODERS[encoding](1 << 20, 1 << 20)
    postgres_query = (
        "INSERT INTO table VALUES "
        '(\'x\' * 25001, \'{"top_left": {"x": 0.29411766, "y": 0.123786405}, '
        '"top_right": {"x": 0.38886696, "y": 0.123786405}, '
        '"bottom_right": {"x": 0.38886696, "y": 0.13288835}, '
        '"bottom_left": {"x": 0.29411766, "y": 0.13288835}}\'), '
        '(\'y\' * 25001, \'{"top_left": {"x": 0.12345678, "y": 0.23456789}, '
        '"top_right": {"x": 0.34567890, "y": 0.23456789}, '
        '"bottom_right": {"x": 0.34567890, "y": 0.45678901}, '
        '"bottom_left": {"x": 0.12345678, "y": 0.45678901}}\'), '
        '(\'z\' * 25001, \'{"top_left": {"x": 0.56789012, "y": 0.67890123}, '
        '"top_right": {"x": 0.78901234, "y": 0.67890123}, '
        '"bottom_right": {"x": 0.78901234, "y": 0.89012345}, '
        '"bottom_left": {"x": 0.56789012, "y": 0.89012345}}\'), '
        '(\'a\' * 25001, \'{"top_left": {"x": 0.11111111, "y": 0.22222222}, '
        '"top_right": {"x": 0.33333333, "y": 0.22222222}, '
        '"bottom_right": {"x": 0.33333333, "y": 0.44444444}, '
        '"bottom_left": {"x": 0.11111111, "y": 0.44444444}}\'), '
        '(\'b\' * 25001, \'{"top_left": {"x": 0.55555555, "y": 0.66666666}, '
        '"top_right": {"x": 0.77777777, "y": 0.66666666}, '
        '"bottom_right": {"x": 0.77777777, "y": 0.88888888}, '
        '"bottom_left": {"x": 0.55555555, "y": 0.88888888}}\'), '
        '(\'c\' * 25001, \'{"top_left": {"x": 0.99999999, "y": 0.10101010}, '
        '"top_right": {"x": 0.20202020, "y": 0.10101010}, '
        '"bottom_right": {"x": 0.20202020, "y": 0.30303030}, '
        '"bottom_left": {"x": 0.99999999, "y": 0.30303030}}\'), '
        '(\'d\' * 25001, \'{"top_left": {"x": 0.40404040, "y": 0.50505050}, '
        '"top_right": {"x": 0.60606060, "y": 0.50505050}, '
        '"bottom_right": {"x": 0.60606060, "y": 0.70707070}, '
        '"bottom_left": {"x": 0.40404040, "y": 0.70707070}}\'), '
        '(\'e\' * 25001, \'{"top_left": {"x": 0.80808080, "y": 0.90909090}, '
        '"top_right": {"x": 0.12121212, "y": 0.90909090}, '
        '"bottom_right": {"x": 0.12121212, "y": 0.13131313}, '
        '"bottom_left": {"x": 0.80808080, "y": 0.13131313}}\'), '
        '(\'f\' * 25001, \'{"top_left": {"x": 0.14141414, "y": 0.15151515}, '
        '"top_right": {"x": 0.16161616, "y": 0.15151515}, '
        '"bottom_right": {"x": 0.16161616, "y": 0.17171717}, '
        '"bottom_left": {"x": 0.14141414, "y": 0.17171717}}\'), '
        '(\'g\' * 25001, \'{"top_left": {"x": 0.18181818, "y": 0.19191919}, '
        '"top_right": {"x": 0.20202020, "y": 0.19191919}, '
        '"bottom_right": {"x": 0.20202020, "y": 0.21212121}, '
        '"bottom_left": {"x": 0.18181818, "y": 0.21212121}}\'), '
        '(\'h\' * 25001, \'{"top_left": {"x": 0.22222222, "y": 0.23232323}, '
        '"top_right": {"x": 0.24242424, "y": 0.23232323}, '
        '"bottom_right": {"x": 0.24242424, "y": 0.25252525}, '
        '"bottom_left": {"x": 0.22222222, "y": 0.25252525}}\'), '
        '(\'i\' * 25001, \'{"top_left": {"x": 0.26262626, "y": 0.27272727}, '
        '"top_right": {"x": 0.28282828, "y": 0.27272727}, '
        '"bottom_right": {"x": 0.28282828, "y": 0.29292929}, '
        '"bottom_left": {"x": 0.26262626, "y": 0.29292929}}\'), '
        '(\'j\' * 25001, \'{"top_left": {"x": 0.30303030, "y": 0.31313131}, '
        '"top_right": {"x": 0.32323232, "y": 0.31313131}, '
        '"bottom_right": {"x": 0.32323232, "y": 0.33333333}, '
        '"bottom_left": {"x": 0.30303030, "y": 0.33333333}}\')' * 10
    )
    span = Span(name="test-span", resource=postgres_query.encode("utf-8"))
    trace = [span]
    encoder.put(trace)


class SubString(str):
    pass


class SubInt(int):
    pass


class SubFloat(float):
    pass


@allencodings
@pytest.mark.parametrize(
    "span, tags",
    [
        (Span("name"), {"int": SubInt(123)}),
        (Span("name"), {"float": SubFloat(123.213)}),
        (Span(SubString("name")), {SubString("test"): SubString("test")}),
        (Span("name"), {"unicode": "😐"}),
        (Span("name"), {"😐": "😐"}),
        (
            Span("span_name", service="test-service", resource="test-resource", span_type=SpanTypes.WEB),
            {"metric1": 123, "metric2": "1", "metric3": 12.3, "metric4": "12.0", "tag1": "test", "tag2": "unicode"},
        ),
    ],
)
def test_span_types(encoding, span, tags):
    refencoder = REF_MSGPACK_ENCODERS[encoding]()
    encoder = MSGPACK_ENCODERS[encoding](1 << 10, 1 << 10)

    span.set_tags(tags)

    # Finish the span to ensure a duration exists.
    span.finish()

    trace = [span]
    encoder.put(trace)
    encoded_traces = encoder.encode()
    assert encoded_traces, "Expected non-empty traces"
    assert decode(refencoder.encode_traces([trace])) == decode(encoded_traces[0][0])


def test_span_link_v04_encoding():
    encoder = MSGPACK_ENCODERS["v0.4"](1 << 20, 1 << 20)

    span = Span(
        "s1",
        links=[
            SpanLink(trace_id=1, span_id=2),
            SpanLink(trace_id=3, span_id=4, flags=0),
            SpanLink(
                trace_id=(123 << 64) + 456,
                span_id=6,
                tracestate="congo=t61rcWkgMzE",
                flags=1,
                attributes={
                    "moon": "ears",
                    "link.name": "link_name",
                    "link.kind": "link_kind",
                    "someval": 1,
                    "key_other": [True, 2, ["hello", 4, {"5"}]],
                },
            ),
        ],
    )
    span._add_span_pointer(
        pointer_kind="some-kind",
        pointer_direction=_SpanPointerDirection.DOWNSTREAM,
        pointer_hash="some-hash",
        extra_attributes={"some": "extra"},
    )
    assert span._get_links()
    # Finish the span to ensure a duration exists.
    span.finish()

    encoder.put([span])
    encoded_traces = encoder.encode()
    assert encoded_traces, "Expected non-empty traces"
    decoded_trace = decode(encoded_traces[0][0])
    # ensure one trace was decoded
    assert len(decoded_trace) == 1
    # ensure trace has one span
    assert len(decoded_trace[0]) == 1

    decoded_span = decoded_trace[0][0]
    assert b"span_links" in decoded_span
    assert decoded_span[b"span_links"] == [
        {
            b"trace_id": 1,
            b"span_id": 2,
        },
        {
            b"trace_id": 3,
            b"span_id": 4,
            b"flags": 0 | (1 << 31),
        },
        {
            b"trace_id": 456,
            b"span_id": 6,
            b"attributes": {
                b"moon": b"ears",
                b"link.name": b"link_name",
                b"link.kind": b"link_kind",
                b"someval": b"1",
                b"key_other.0": b"true",
                b"key_other.1": b"2",
                b"key_other.2.0": b"hello",
                b"key_other.2.1": b"4",
                b"key_other.2.2.0": b"5",
            },
            b"tracestate": b"congo=t61rcWkgMzE",
            b"flags": 1 | (1 << 31),
            b"trace_id_high": 123,
        },
        {
            b"trace_id": 0,
            b"span_id": 0,
            b"attributes": {
                b"link.kind": b"span-pointer",
                b"ptr.kind": b"some-kind",
                b"ptr.dir": b"d",
                b"ptr.hash": b"some-hash",
                b"some": b"extra",
            },
        },
    ]


@pytest.mark.subprocess(
    parametrize={"DD_TRACE_API_VERSION": ["v0.4", "v0.5"], "DD_TRACE_NATIVE_SPAN_EVENTS": ["True", "False"]}, err=None
)
def test_span_event_encoding_msgpack():
    import json
    import os

    from ddtrace.internal.encoding import MSGPACK_ENCODERS
    from ddtrace.trace import Span
    from tests.tracer.test_encoders import decode

    expected_top_level_span_encoding = [
        {
            b"name": b"Something went so wrong",
            b"time_unix_nano": 1,
            b"attributes": {b"type": {b"type": 0, b"string_value": b"error"}},
        },
        {
            b"name": b"I can sing!!! acbdefggnmdfsdv k 2e2ev;!|=xxx",
            b"time_unix_nano": 17353464354546,
            b"attributes": {
                b"emotion": {b"type": 0, b"string_value": b"happy"},
                b"rating": {b"type": 3, b"double_value": 9.8},
                b"other": {
                    b"type": 4,
                    b"array_value": {
                        b"values": [
                            {b"type": 2, b"int_value": 1},
                            {b"type": 3, b"double_value": 9.5},
                            {b"type": 2, b"int_value": 1},
                        ]
                    },
                },
                b"idol": {b"type": 1, b"bool_value": False},
            },
        },
        {b"name": b"We are going to the moon", b"time_unix_nano": 2234567890123456},
    ]
    span = Span("s1")
    span._add_event("Something went so wrong", {"type": "error"}, 1)
    span._add_event(
        "I can sing!!! acbdefggnmdfsdv k 2e2ev;!|=xxx",
        {"emotion": "happy", "rating": 9.8, "other": [1, 9.5, 1], "idol": False},
        17353464354546,
    )
    span._add_event("We are going to the moon", time_unix_nano=2234567890123456)

    # Get test parameters from environment variables
    version = os.getenv("DD_TRACE_API_VERSION")
    trace_native_span_events = os.getenv("DD_TRACE_NATIVE_SPAN_EVENTS") == "True"

    encoder = MSGPACK_ENCODERS[version](1 << 20, 1 << 20)
    encoder.put([span])
    encoded_traces = encoder.encode()
    assert encoded_traces, "Expected encoded traces but got empty list"
    [data] = encoded_traces
    decoded_trace = decode(data[0])
    # ensure one trace was decoded
    assert len(decoded_trace) == 1
    # ensure trace has one span
    assert len(decoded_trace[0]) == 1

    expected_events_json = [
        {"name": "Something went so wrong", "time_unix_nano": 1, "attributes": {"type": "error"}},
        {
            "name": "I can sing!!! acbdefggnmdfsdv k 2e2ev;!|=xxx",
            "time_unix_nano": 17353464354546,
            "attributes": {"emotion": "happy", "rating": 9.8, "other": [1, 9.5, 1], "idol": False},
        },
        {"name": "We are going to the moon", "time_unix_nano": 2234567890123456},
    ]

    if version == "v0.5":
        encoded_span_meta = decoded_trace[0][0][9]
        assert b"events" in encoded_span_meta
        decoded_events = json.loads(encoded_span_meta[b"events"])
        assert decoded_events == expected_events_json
    elif trace_native_span_events:
        encoded_span_meta = decoded_trace[0][0]
        assert b"span_events" in encoded_span_meta
        assert encoded_span_meta[b"span_events"] == expected_top_level_span_encoding
    else:
        encoded_span_meta = decoded_trace[0][0][b"meta"]
        assert b"events" in encoded_span_meta
        decoded_events = json.loads(encoded_span_meta[b"events"])
        assert decoded_events == expected_events_json


def test_span_link_v05_encoding():
    encoder = MSGPACK_ENCODERS["v0.5"](1 << 20, 1 << 20)

    span = Span(
        "s1",
        context=Context(sampling_priority=1),
        links=[
            SpanLink(trace_id=16, span_id=17),
            SpanLink(
                trace_id=(2**127) - 1,
                span_id=(2**64) - 1,
                tracestate="congo=t61rcWkgMzE",
                flags=0,
                attributes={
                    "moon": "ears",
                    "link.name": "link_name",
                    "link.kind": "link_kind",
                    "key2": ["false", 2, ["hello", 4, {"5"}]],
                },
            ),
        ],
    )
    span._add_span_pointer(
        pointer_kind="some-kind",
        pointer_direction=_SpanPointerDirection.UPSTREAM,
        pointer_hash="some-hash",
    )

    assert len(span._get_links()) == 3

    # Finish the span to ensure a duration exists.
    span.finish()

    encoder.put([span])
    encoded_traces = encoder.encode()
    assert encoded_traces, "Expected non-empty traces"
    decoded_trace = decode(encoded_traces[0][0])
    assert len(decoded_trace) == 1
    assert len(decoded_trace[0]) == 1

    encoded_span_meta = decoded_trace[0][0][9]
    assert b"_dd.span_links" in encoded_span_meta
    # Parse the JSON so the comparison is order-independent for attribute keys
    # (HashMap iteration order in Rust is non-deterministic).
    decoded_links = json.loads(encoded_span_meta[b"_dd.span_links"])
    assert decoded_links == [
        {"trace_id": "00000000000000000000000000000010", "span_id": "0000000000000011"},
        {
            "trace_id": "7fffffffffffffffffffffffffffffff",
            "span_id": "ffffffffffffffff",
            "attributes": {
                "key2.0": "false",
                "key2.1": "2",
                "key2.2.0": "hello",
                "key2.2.1": "4",
                "key2.2.2.0": "5",
                "link.kind": "link_kind",
                "link.name": "link_name",
                "moon": "ears",
            },
            "tracestate": "congo=t61rcWkgMzE",
            "flags": 0,
        },
        {
            "trace_id": "00000000000000000000000000000000",
            "span_id": "0000000000000000",
            "attributes": {
                "link.kind": "span-pointer",
                "ptr.dir": "u",
                "ptr.hash": "some-hash",
                "ptr.kind": "some-kind",
            },
        },
    ]


@pytest.mark.parametrize(
    "Encoder,item",
    [
        (MsgpackEncoderV04, b"meta"),
        (MsgpackEncoderV05, 9),
    ],
)
def test_encoder_propagates_dd_origin(tracer, Encoder, item):
    encoder = Encoder(1 << 20, 1 << 20)
    with tracer.trace("Root") as root:
        root.context.dd_origin = CI_APP_TEST_ORIGIN
        for _ in range(999):
            with tracer.trace("child"):
                pass

    trace = tracer._span_aggregator.writer.pop()
    assert trace, "DummyWriter failed to encode the trace"

    encoder.put(trace)
    encoded_traces = encoder.encode()
    assert encoded_traces, "Expected non-empty traces"
    decoded_trace = decode(encoded_traces[0][0])
    assert len(decoded_trace) == 1
    assert decoded_trace[0]

    # Ensure encoded trace contains dd_origin tag in all spans
    assert all(_[item][_ORIGIN_KEY] == b"ciapp-test" for _ in decoded_trace[0])


@allencodings
@given(
    trace_id=integers(min_value=1, max_value=2**128 - 1),
    name=text(),
    service=text(),
    resource=text(),
    meta=dictionaries(text(), text()),
    metrics=dictionaries(text(), floats()),
    error=integers(min_value=-(2**31), max_value=2**31 - 1),
    span_type=text(),
)
@settings(max_examples=200)
def test_custom_msgpack_encode_trace_size(encoding, trace_id, name, service, resource, meta, metrics, error, span_type):
    encoder = MSGPACK_ENCODERS[encoding](1 << 20, 1 << 20)
    span = Span(trace_id=trace_id, name=name, service=service, resource=resource)
    span.set_tags(meta)
    span.set_metrics(metrics)
    span.error = error
    span.span_type = span_type
    trace = [span, span, span]

    encoder.put(trace)

    assert encoder.size == len(encoder.encode()[0][0])


@pytest.mark.parametrize("encoder_cls", [MsgpackEncoderV05])
def test_encoder_buffer_size_limit(encoder_cls):
    buffer_size = 1 << 10
    encoder = encoder_cls(buffer_size, buffer_size)

    trace = [Span(name="test")]
    encoder.put(trace)
    base_size = encoder.size
    encoder.put(trace)

    trace_size = encoder.size - base_size

    for _ in range(1, int((buffer_size - base_size) / trace_size)):
        encoder.put(trace)

    with pytest.raises(BufferFull):
        encoder.put(trace)

    with pytest.raises(BufferFull):
        encoder.put(trace)


@pytest.mark.parametrize("encoder_cls", [MsgpackEncoderV05])
def test_encoder_buffer_item_size_limit(encoder_cls):
    max_item_size = 1 << 10
    encoder = encoder_cls(max_item_size << 1, max_item_size)

    span = Span(name="test")
    encoder.put([span])
    with pytest.raises(BufferItemTooLarge):
        span.set_tag("test", "a" * (max_item_size + 1))
        encoder.put([span])


def test_v05_encoding_string_table_between_65536_and_131072_entries():
    # A string table with 65536 to 131071 entries needs a 5-byte array32 header, not a
    # 3-byte array16 header. A narrower header overwrites the start of the table and
    # corrupts the payload.
    encoder = MsgpackEncoderV05(128 << 20, 128 << 20)

    span = Span("s1", service="svc", resource="res")
    for i in range(35000):
        span.set_tag("k%d" % i, "v%d" % i)
    span.finish()

    encoder.put([span])
    [(payload, num_traces)] = encoder.encode()
    assert num_traces == 1

    string_table = msgpack.unpackb(payload, raw=True, strict_map_key=False)[0]
    assert 65536 <= len(string_table) < 131072

    decoded_trace = decode(payload)
    assert len(decoded_trace) == 1
    decoded_tags = decoded_trace[0][0][9]
    for i in range(35000):
        assert decoded_tags[("k%d" % i).encode()] == ("v%d" % i).encode()


def test_custom_msgpack_encode_v05():
    encoder = MsgpackEncoderV05(2 << 20, 2 << 20)
    assert encoder.max_size == 2 << 20
    assert encoder.max_item_size == 2 << 20
    trace = [
        Span(name="v05-test", service="foo", resource="GET"),
        Span(name="v05-test", service="foo", resource="POST"),
        Span(name=None, service="bar"),
    ]

    encoder.put(trace)
    assert len(encoder) == 1

    num_bytes = encoder.size
    flush_traces = encoder.flush()
    assert flush_traces, "Expected flush traces but got empty list"
    [(encoded, num_traces)] = flush_traces
    assert num_traces == 1
    assert num_bytes == len(encoded)
    st, ts = decode(encoded, reconstruct=False)

    def filter_mut(ts):
        return [[[s[i] for i in [0, 1, 2, 5, 7, 8, 9, 10, 11]] for s in t] for t in ts]

    assert st == [b"", _ORIGIN_KEY, b"foo", b"v05-test", b"GET", b"POST", b"bar"]
    assert filter_mut(ts) == [
        [
            [2, 3, 4, 0, 0, 0, {}, {}, 0],
            [2, 3, 5, 0, 0, 0, {}, {}, 0],
            [6, 0, 0, 0, 0, 0, {}, {}, 0],
        ]
    ]


def string_table_test(t, origin_key=False):
    assert len(t) == 1 + origin_key

    assert 0 == t.index("")
    if origin_key:
        assert 1 == t.index(ORIGIN_KEY)

    id1 = t.index("foobar")
    assert len(t) == 2 + origin_key
    assert id1 == t.index("foobar")
    assert len(t) == 2 + origin_key
    id2 = t.index("foobaz")
    assert len(t) == 3 + origin_key
    assert id2 == t.index("foobaz")
    assert len(t) == 3 + origin_key
    assert id1 != id2


def test_msgpack_string_table():
    t = MsgpackStringTable(1 << 10)

    string_table_test(t, origin_key=1)

    size = t.size
    encoded = t.flush()
    assert size == len(encoded)
    assert decode(encoded + b"\xc0", reconstruct=False) == [[b"", _ORIGIN_KEY, b"foobar", b"foobaz"], None]

    assert len(t) == 2
    assert "foobar" not in t


def test_list_string_table():
    t = ListStringTable()

    string_table_test(t)

    assert list(t) == ["", "foobar", "foobaz"]


@contextlib.contextmanager
def _value():
    yield "value"


@pytest.mark.parametrize(
    "field,invalid_value,expected_value,span_name",
    [
        ("service", True, None, "test"),  # Invalid service type -> None
        ("name", [1, 2, 3], "", "test"),  # Invalid name type -> "" (default)
        ("service", {"dict": "value"}, None, "test"),  # Invalid service type -> None
        ("name", 123, "", "test"),  # Invalid name type -> ""
        ("resource", 50, "", "test"),  # Invalid resource type -> "" (empty string)
        ("resource", [1, 2, 3], "", "test"),  # Invalid resource type -> "" (empty string)
        ("resource", {"dict": "value"}, "", "my-name"),  # Invalid resource type -> "" (empty string)
        ("span_type", 100, None, "test"),  # Invalid span_type -> None
        ("span_type", True, None, "test"),  # Invalid span_type -> None
        ("span_type", {"dict": "value"}, None, "test"),  # Invalid span_type -> None
        ("start_ns", [], 0, "test"),  # Invalid start_ns type -> 0 (default)
        ("start_ns", {}, 0, "test"),  # Invalid start_ns type -> 0 (default)
        ("duration_ns", {}, None, "test"),  # Invalid duration_ns type -> None (sentinel -1)
        ("duration_ns", [], None, "test"),  # Invalid duration_ns type -> None (sentinel -1)
    ],
)
def test_encoding_invalid_rust_string_fields_handled_gracefully(field, invalid_value, expected_value, span_name):
    """Test that invalid data types for Rust-backed string fields are handled gracefully.

    Since name, service, resource, span_type, start_ns, and duration_ns are now backed by Rust, invalid types
    are converted at setter time rather than raising during encoding.

    - Invalid name types -> "" (empty string)
    - Invalid service types -> None (allows inheritance from parent/config)
    - Invalid resource types -> "" (empty string)
      Note: fallback to name only happens when resource=None in __new__, not on setter
    - Invalid span_type types -> None
    - Invalid start_ns types -> 0 (default)
    - Invalid duration_ns types -> None (sentinel -1 for "not set")
    """
    encoder = MsgpackEncoderV04(1 << 20, 1 << 20)

    span = Span(name=span_name)
    setattr(span, field, invalid_value)

    # Ensure name is never None (must always be a string)
    assert span.name is not None
    assert isinstance(span.name, str)

    # Should not raise - invalid types are converted gracefully
    trace = [span]
    encoder.put(trace)

    encoded_traces = encoder.encode()
    assert encoded_traces is not None
    # Verify the span field was converted to the expected value
    assert getattr(span, field) == expected_value


@allencodings
def test_custom_msgpack_encode_thread_safe(encoding):
    class TracingThread(threading.Thread):
        def __init__(self, encoder, span_count, trace_count):
            super().__init__()
            trace = [Span(name=f"span-{self.name}-{_}", service="threads", resource="TEST") for _ in range(span_count)]
            self._encoder = encoder
            self._trace = trace
            self._trace_count = trace_count

        def run(self):
            for _ in range(self._trace_count):
                self._encoder.put(self._trace)

    THREADS = 40
    SPANS = 15
    TRACES = 10
    encoder = MSGPACK_ENCODERS[encoding](2 << 20, 2 << 20)

    ts = [TracingThread(encoder, random.randint(1, SPANS), random.randint(1, TRACES)) for _ in range(THREADS)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    encoded_traces = encoder.encode()
    assert encoded_traces, "Expected non-empty traces"
    unpacked = decode(encoded_traces[0][0], reconstruct=True)
    assert unpacked is not None


@pytest.mark.subprocess(parametrize={"encoder_cls": ["JSONEncoder", "JSONEncoderV2"]})
def test_json_encoder_traces_bytes():
    """
    Regression test for: https://github.com/DataDog/dd-trace-py/issues/3115

    Ensure we properly handle `bytes` objects when encoding with the JSONEncoder.

    Note: Invalid UTF-8 bytes are converted to empty string at the Rust layer,
    as we only accept valid str/bytes/None types for span names.
    """
    import json
    import os

    import ddtrace.internal.encoding as encoding
    from ddtrace.trace import Span

    encoder_class_name = os.getenv("encoder_cls")

    encoder = getattr(encoding, encoder_class_name)()
    data = encoder.encode_traces(
        [
            [
                Span(name=b"\x80span.a"),  # Invalid UTF-8 bytes -> empty string
                Span(name="\x80span.b"),
                Span(name="\x80span.b"),
            ]
        ]
    )
    traces = json.loads(data)
    if encoder_class_name == "JSONEncoderV2":
        traces = traces["traces"]

    assert len(traces) == 1
    span_a, span_b, span_c = traces[0]

    # Invalid UTF-8 bytes are converted to empty string
    assert "" == span_a["name"]
    assert "\x80span.b" == span_b["name"]
    assert "\x80span.b" == span_c["name"]


@pytest.mark.parametrize("extra_tags,offset", [(0, 0), (0, 1), (0, 2), (0, 3), (0, 4), (10, 0), (10, 1), (10, 2)])
def test_v05_flush_near_max_size_does_not_brick_encoder(extra_tags, offset):
    span = Span("op", service="svc", resource="res")
    for i in range(extra_tags):
        span.set_tag(f"k{i}", f"v{i}")
    span.finish()

    probe = MsgpackEncoderV05(1 << 16, 1 << 16)
    probe.put([span])
    exact_size = probe.size

    max_size = exact_size + offset
    encoder = MsgpackEncoderV05(max_size, max_size)
    encoder.put([span])
    assert encoder.size == exact_size

    encoded = encoder.encode()
    assert len(encoded) == 1
    payload, num_traces = encoded[0]
    assert num_traces == 1
    assert len(payload) == exact_size
    decoded = decode(payload)
    assert len(decoded) == 1
    assert decoded[0][0][1] == b"op"

    # Subsequent puts and flushes must continue working after reset.
    followup = Span("ok", service="sv", resource="rs")
    followup.finish()
    encoder.put([followup])
    encoded_after = encoder.encode()
    assert len(encoded_after) == 1
    decoded_after = decode(encoded_after[0][0])
    assert len(decoded_after) == 1
    assert decoded_after[0][0][1] == b"ok"


def test_v05_put_16th_trace_array_prefix_growth_respects_max_size():
    span = Span("op", service="svc", resource="res")
    span.finish()

    probe = MsgpackEncoderV05(1 << 16, 1 << 16)
    for _ in range(15):
        probe.put([span])
    size_15 = probe.size
    probe.put([span])
    size_16 = probe.size
    # Crossing from 15 to 16 traces grows the traces array prefix from 1 byte to 3 bytes.
    assert size_16 - size_15 > (size_15 // 15)

    # Choose max_size between the underestimated pre-increment size (size_16 - 2) and true size_16.
    max_size = size_16 - 1
    encoder = MsgpackEncoderV05(max_size, max_size)
    for _ in range(15):
        encoder.put([span])
    assert len(encoder) == 15

    with pytest.raises(BufferFull):
        encoder.put([span])

    assert len(encoder) == 15
    assert encoder.size <= max_size
    [(payload, num_traces)] = encoder.encode()
    assert num_traces == 15
    assert len(payload) <= max_size
    assert len(decode(payload)) == 15


@pytest.mark.parametrize("offset", [0, 1, 2, 3])
def test_msgpack_string_table_flush_near_max_size(offset):
    probe = MsgpackStringTable(1 << 12)
    probe.index("hello")
    exact_size = probe.size

    max_size = exact_size + offset
    table = MsgpackStringTable(max_size)
    table.index("hello")
    assert table.size == exact_size

    encoded = table.flush()
    assert len(encoded) == exact_size
    assert len(table) == 2

    table.index("world")
    encoded_after = table.flush()
    assert decode(encoded_after + b"\xc0", reconstruct=False) == [[b"", _ORIGIN_KEY, b"world"], None]


@pytest.mark.parametrize(
    "sample",
    [
        "😀" * 20,  # 20 codepoints, 80 UTF-8 bytes (+2B str8 header)
        "中" * 25,  # 25 codepoints, 75 UTF-8 bytes (+2B str8 header)
        "é" * 40,  # 40 codepoints, 80 UTF-8 bytes (+2B str8 header)
    ],
)
def test_msgpack_string_table_utf8_byte_length_accounting(sample):
    utf8_len = len(sample.encode("utf-8"))
    header_len = 1 if utf8_len < 32 else 2 if utf8_len < 256 else 3

    # Base empty MsgpackStringTable size is 14 bytes (root + array + "" + "_dd.origin").
    base_size = MsgpackStringTable(1 << 10).size

    # Too small by 1 byte (even though codepoint len(sample) easily fits).
    tight_table = MsgpackStringTable(base_size + utf8_len + header_len - 1)
    assert base_size + len(sample) <= base_size + utf8_len + header_len - 1
    with pytest.raises(BufferFull):
        tight_table.index(sample)
    assert sample not in tight_table
    assert tight_table.size == base_size
    assert len(tight_table.flush()) == base_size

    # Exact fit succeeds and flushes cleanly.
    exact_table = MsgpackStringTable(base_size + utf8_len + header_len)
    idx = exact_table.index(sample)
    assert idx == 2
    assert exact_table.size == base_size + utf8_len + header_len
    encoded = exact_table.flush()
    assert len(encoded) == base_size + utf8_len + header_len


@pytest.mark.parametrize("str_len,header_len", [(10, 1), (32, 2), (256, 3)])
def test_msgpack_string_table_header_prefix_accounting(str_len, header_len):
    sample = "a" * str_len
    base_size = MsgpackStringTable(1 << 10).size

    # Room for raw bytes only (missing header_len) must be rejected.
    too_small = MsgpackStringTable(base_size + str_len + header_len - 1)
    with pytest.raises(BufferFull):
        too_small.index(sample)
    assert sample not in too_small
    assert too_small.size == base_size

    # Exact room for header + bytes must succeed.
    exact = MsgpackStringTable(base_size + str_len + header_len)
    assert exact.index(sample) == 2
    assert exact.size == base_size + str_len + header_len
    assert len(exact.flush()) == base_size + str_len + header_len


def test_msgpack_string_table_16th_entry_array_prefix_growth():
    probe = MsgpackStringTable(1 << 10)
    # 2 initial entries ("", "_dd.origin") + 13 entries = 15 entries (1-byte array prefix).
    for i in range(13):
        probe.index(f"s{i:02d}")
    assert len(probe) == 15
    size_15 = probe.size
    # 16th entry grows the array prefix from 1 byte to 3 bytes (+2 bytes) plus 1B header + 3B payload = +6 bytes.
    probe.index("s13")
    assert len(probe) == 16
    size_16 = probe.size
    assert size_16 - size_15 == 6

    # Too small by 1 byte for the 3-byte array16 header growth must be rejected cleanly.
    tight = MsgpackStringTable(size_16 - 1)
    for i in range(13):
        tight.index(f"s{i:02d}")
    with pytest.raises(BufferFull):
        tight.index("s13")
    assert "s13" not in tight
    assert len(tight) == 15
    assert tight.size == size_15
    assert len(tight.flush()) == size_15

    # Exact fit accepts the 16th entry and flushes cleanly.
    exact = MsgpackStringTable(size_16)
    for i in range(13):
        exact.index(f"s{i:02d}")
    assert exact.index("s13") == 15
    assert exact.size == size_16
    assert len(exact.flush()) == size_16


def test_v05_string_table_overflow_empty_buffer_raises_buffer_item_too_large():
    encoder = MsgpackEncoderV05(256, 256)
    huge = Span("op", service="svc", resource="res")
    huge.set_tag("big", "x" * 500)
    huge.finish()

    with pytest.raises(BufferItemTooLarge) as exc_info:
        encoder.put([huge])
    assert isinstance(exc_info.value.args[0], int)
    assert exc_info.value.args[0] > 256
    assert len(encoder) == 0
    assert encoder.encode() == []

    small = Span("ok", service="svc", resource="res")
    small.finish()
    encoder.put([small])

    ref = MsgpackEncoderV05(1 << 16, 1 << 16)
    ref.put([small])
    assert encoder.encode() == ref.encode()


def test_v05_string_table_overflow_nonempty_buffer_raises_buffer_full_and_rolls_back():
    first = Span("first", service="svc", resource="res")
    first.set_tag("t1", "a" * 180)
    first.finish()

    second = Span("second", service="svc", resource="res")
    second.set_tag("t2", "b" * 180)
    second.finish()

    encoder = MsgpackEncoderV05(380, 380)
    encoder.put([first])
    assert len(encoder) == 1

    with pytest.raises(BufferFull) as exc_info:
        encoder.put([second])
    assert isinstance(exc_info.value.args[0], int)
    assert exc_info.value.args[0] > 0
    assert len(encoder) == 1

    ref = MsgpackEncoderV05(1 << 16, 1 << 16)
    ref.put([first])
    assert encoder.encode() == ref.encode()


def test_v05_string_table_overflow_nonempty_buffer_huge_item_raises_buffer_item_too_large():
    first = Span("first", service="svc", resource="res")
    first.finish()

    huge = Span("huge", service="svc", resource="res")
    huge.set_tag("big", "x" * 600)
    huge.finish()

    encoder = MsgpackEncoderV05(512, 256)
    encoder.put([first])

    with pytest.raises(BufferItemTooLarge) as exc_info:
        encoder.put([huge])
    assert isinstance(exc_info.value.args[0], int)
    assert exc_info.value.args[0] > 256
    assert len(encoder) == 1

    ref = MsgpackEncoderV05(1 << 16, 1 << 16)
    ref.put([first])
    assert encoder.encode() == ref.encode()


def test_v05_string_table_overflow_mid_trace_and_dd_origin_roll_back_cleanly():
    first = Span("first", service="svc", resource="res")
    first.finish()

    # Multi-span trace: span 0 inserts strings, span 1 overflows string table.
    s0 = Span("span0", service="svc", resource="res0", trace_id=42)
    s0.set_tag("k0", "p" * 120)
    s0.finish()
    s1 = Span("span1", service="svc", resource="res1", trace_id=42)
    s1.set_tag("k1", "😀" * 100)  # 400 UTF-8 bytes
    s1.finish()

    encoder = MsgpackEncoderV05(400, 400)
    encoder.put([first])

    with pytest.raises(BufferItemTooLarge) as exc_info:
        encoder.put([s0, s1])
    assert isinstance(exc_info.value.args[0], int)
    assert exc_info.value.args[0] > 400
    assert len(encoder) == 1

    # Overflow during dd_origin insertion must also raise BufferFull/BufferItemTooLarge and roll back.
    origin_span = Span("origin_span", service="svc", resource="res", context=Context(dd_origin="o" * 450))
    origin_span.finish()
    with pytest.raises(BufferItemTooLarge) as exc_info:
        encoder.put([origin_span])
    assert isinstance(exc_info.value.args[0], int)
    assert exc_info.value.args[0] > 400
    assert len(encoder) == 1

    ref = MsgpackEncoderV05(1 << 16, 1 << 16)
    ref.put([first])
    assert encoder.encode() == ref.encode()


def test_v05_dd_origin_overflow_propagates_and_rolls_back():
    # Empty buffer + oversized dd_origin raises BufferItemTooLarge without unraisable error.
    empty_encoder = MsgpackEncoderV05(256, 256)
    huge_origin_span = Span("op", service="svc", resource="res", context=Context(dd_origin="o" * 300))
    huge_origin_span.finish()
    with pytest.raises(BufferItemTooLarge) as exc_info:
        empty_encoder.put([huge_origin_span])
    assert isinstance(exc_info.value.args[0], int)
    assert exc_info.value.args[0] > 256
    assert len(empty_encoder) == 0

    # Non-empty buffer + dd_origin fitting max_item_size raises BufferFull and preserves prior trace.
    first = Span("first", service="svc", resource="res")
    first.set_tag("t1", "a" * 200)
    first.finish()

    encoder = MsgpackEncoderV05(360, 360)
    encoder.put([first])
    assert len(encoder) == 1

    overflow_origin_span = Span("second", service="svc", resource="res", context=Context(dd_origin="o" * 180))
    overflow_origin_span.finish()
    with pytest.raises(BufferFull) as exc_info:
        encoder.put([overflow_origin_span])
    assert isinstance(exc_info.value.args[0], int)
    assert exc_info.value.args[0] > 0
    assert len(encoder) == 1

    ref = MsgpackEncoderV05(1 << 16, 1 << 16)
    ref.put([first])
    assert encoder.encode() == ref.encode()

    # Empty dd_origin maps to string table index 0 (NULL pointer) and must still succeed under except? NULL.
    empty_origin_span = Span("ok", service="svc", resource="res", context=Context(dd_origin=""))
    empty_origin_span.finish()
    empty_encoder.put([empty_origin_span])
    [(payload, num_traces)] = empty_encoder.encode()
    assert num_traces == 1
    assert decode(payload)[0][0][1] == b"ok"
