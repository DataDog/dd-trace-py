//! Projection of a finished trace into the libdatadog v1 wire chunk.
//!
//! `write()` calls this on the application thread that ran `Span.finish()`, the same place the
//! v0.4 projection in [`super::wire`] runs. Every string in the chunk is a [`PyBackedString`], so
//! the worker thread reads the whole chunk without the GIL, which is the property that lets the
//! send overlap application threads.
//!
//! The v1 format carries the trace id, the origin, the sampling priority and the decision maker on
//! the chunk rather than on every span, and replaces the v0.4 meta/metrics split with one typed
//! attributes map. The projection lifts the chunk fields off the spans and merges the v0.4 maps
//! into the one attributes map, so the export hook sends the buffered chunks as they are.

use pyo3::prelude::*;

use libdd_trace_utils::span::v04::{
    AttributeAnyValue, AttributeArrayValue, SpanEvent as NativeSpanEvent,
    SpanLink as NativeSpanLink,
};
use libdd_trace_utils::span::v1::{
    AttributeValue as V1AttributeValue, Span as V1Span, SpanEvent as V1SpanEvent, SpanKind,
    SpanLink as V1SpanLink, TraceChunk as V1TraceChunk,
};

use super::attributes::AttributeValue;
use super::wire::wire_str;
use super::SpanData;
use crate::py_string::{PyBackedString, PyTraceData};

/// Wire key for the trace-level origin tag. Mirrors `_ORIGIN_KEY` in
/// `ddtrace/internal/constants.py`.
const ORIGIN_KEY: &str = "_dd.origin";
/// Keys the v1 format promotes off the root span onto the chunk. Mirror `PROMOTED_CHUNK_TAGS` of
/// `libdd_trace_model`, minus the origin.
const SAMPLING_PRIORITY_KEY: &str = "_sampling_priority_v1";
const DECISION_MAKER_KEY: &str = "_dd.p.dm";
/// Keys the v1 format promotes off the span attributes. Mirror `PROMOTED_SPAN_TAGS` of
/// `libdd_trace_model`: these tags live in dedicated v1 fields, never in the attributes map.
const SPAN_KIND_KEY: &str = "span.kind";
const ENV_KEY: &str = "env";
const VERSION_KEY: &str = "version";
const COMPONENT_KEY: &str = "component";

/// Build the v1 wire chunk for one finished trace.
///
/// Every span of one chunk shares the trace id, which `write()` enqueues as one chunk. The origin
/// comes from the trace-level `dd_origin` when the tracer set one. Otherwise the first `_dd.origin`
/// tag, which is where a user-set origin travels in the v0.4 wire, moves onto the chunk. The
/// sampling priority and the decision maker sit on the root span as the `_sampling_priority_v1`
/// metric and the `_dd.p.dm` tag. Lift all of them onto the chunk, which is their v1 home and
/// where the exporter's stats computation reads them. A value of the wrong shape stays on the
/// span as an attribute rather than being dropped.
///
/// Like [`super::wire::build_wire_span`], this reads the spans and never drains them, because
/// reading a finished span from Python is public API: `get_tag`, `_get_links`, `_get_struct_tag`
/// and `__repr__` all still work after a span reaches the writer. It never raises: one lost
/// attribute costs less than one lost span.
pub(crate) fn build_wire_chunk_v1(
    py: Python<'_>,
    spans: &[PyRef<'_, SpanData>],
    dd_origin: Option<&PyBackedString>,
) -> V1TraceChunk<PyTraceData> {
    let mut chunk = V1TraceChunk::<PyTraceData>::default();
    // The origin's carrier across the spans: the tracer's parameter first, then the first user
    // tag that reaches the chunk once the parameter is empty.
    let mut origin = dd_origin.map(|origin| origin.clone_ref(py));
    for span in spans {
        let mut wire_span = build_wire_span_v1(py, span, &mut chunk, &mut origin);
        // Certify every attributes map as deduped, so the exporter's `dedup()` is a no-op and
        // drops its per-map HashSet. The sources are Python dicts and hash maps, so one key holds
        // one value. One accepted exception: truncation is not injective, so two keys longer than
        // MAX_SPAN_META_VALUE_LEN that differ only past the cut point collapse to one key, and the
        // map then carries it twice. A 25000-character tag key is already pathological, so that
        // case does not justify a dedup scan of every span.
        wire_span.attributes.mark_deduped();
        for link in &mut wire_span.span_links {
            link.attributes.mark_deduped();
        }
        for event in &mut wire_span.span_events {
            event.attributes.mark_deduped();
        }
        chunk.spans.push(wire_span);
    }
    chunk.trace_id = spans
        .first()
        .map(|span| span.trace_id)
        .unwrap_or_default()
        .to_be_bytes();
    if let Some(origin) = origin {
        // The origin is a reserved internal tag, exempt from the user-tag length cap.
        chunk.origin = origin;
    }
    chunk
}

/// Build the v1 wire span for `span`. Every chunk-level field the span carries moves into `chunk`.
///
/// A promoted key that the chunk already holds, or whose value has the wrong shape, stays on the
/// span as a plain attribute.
fn build_wire_span_v1(
    py: Python<'_>,
    span: &SpanData,
    chunk: &mut V1TraceChunk<PyTraceData>,
    origin: &mut Option<PyBackedString>,
) -> V1Span<PyTraceData> {
    let mut out = V1Span {
        span_id: span.span_id,
        parent_id: span.parent_id,
        // The Cython encoder clamps a negative start or duration to 0. Keep the same wire values.
        start: span.start.max(0),
        duration: span.duration.unwrap_or(0).max(0),
        // v1 carries error as a boolean. The v1→v0.4 downgrade sends 1/0, which is what the v0.4
        // wire carries for the 0/1 values dd-trace-py sets.
        error: span.error != 0,
        name: wire_str(py, span.name.clone_ref(py)),
        service: wire_str(py, span.service.clone_ref(py)),
        resource: wire_str(py, span.resource.clone_ref(py)),
        r#type: wire_str(py, span.span_type.clone_ref(py)),
        ..Default::default()
    };

    // The value variant picks the attributes map entry: Str, Int and Float each keep their type.
    // v1 has a native Int, so an integer no longer detours through f64 or a decimal string the way
    // the v0.4 metrics map forces.
    for (key, value) in &span.attributes {
        // A key carrying lone surrogates has no valid UTF-8 wire form. Skip it rather than emit
        // bytes that the msgpack payload cannot legally carry.
        let Ok(wire_key) = PyBackedString::try_from(key.as_bound(py)) else {
            continue;
        };
        let key_str = wire_key.as_ref();
        if key_str == ORIGIN_KEY {
            // The chunk's origin is already decided when the tracer's parameter or an earlier
            // span's tag holds it. The reserved key wins over the user tag then, as in the v0.4
            // wire, so the tag leaves the span. Otherwise a string tag is the origin's only
            // carrier to the v0.4 wire, so lift it. A non-string value with no origin yet falls
            // through and stays a plain attribute.
            if origin.is_some() || lift_origin(py, value, origin) {
                continue;
            }
        }
        match value {
            AttributeValue::Str(s) => {
                let Ok(wire_value) = PyBackedString::try_from(s.bind(py).clone()) else {
                    continue;
                };
                if key_str == DECISION_MAKER_KEY && chunk.sampling_mechanism.is_none() {
                    if let Some(mechanism) = parse_decision_maker(wire_value.as_ref()) {
                        chunk.sampling_mechanism = Some(mechanism);
                        continue;
                    }
                }
                match key_str {
                    SPAN_KIND_KEY => {
                        out.span_kind = SpanKind::from_meta(wire_value.as_ref());
                        continue;
                    }
                    ENV_KEY => {
                        out.env = wire_str(py, wire_value);
                        continue;
                    }
                    VERSION_KEY => {
                        out.version = wire_str(py, wire_value);
                        continue;
                    }
                    COMPONENT_KEY => {
                        out.component = wire_str(py, wire_value);
                        continue;
                    }
                    _ => {}
                }
                out.attributes.insert(
                    wire_str(py, wire_key),
                    V1AttributeValue::String(wire_str(py, wire_value)),
                );
            }
            AttributeValue::Int(i) => {
                if key_str == SAMPLING_PRIORITY_KEY && chunk.priority.is_none() {
                    if let Ok(priority) = i32::try_from(*i) {
                        chunk.priority = Some(priority);
                        continue;
                    }
                }
                out.attributes
                    .insert(wire_str(py, wire_key), V1AttributeValue::Int(*i));
            }
            AttributeValue::Float(f) => {
                if key_str == SAMPLING_PRIORITY_KEY && chunk.priority.is_none() {
                    if let Some(priority) = f64_to_i32(*f) {
                        chunk.priority = Some(priority);
                        continue;
                    }
                }
                out.attributes
                    .insert(wire_str(py, wire_key), V1AttributeValue::Float(*f));
            }
        }
    }

    for (key, packed) in &span.meta_struct {
        out.attributes.insert(
            wire_str(py, key.clone_ref(py)),
            V1AttributeValue::Bytes(packed.clone()),
        );
    }

    out.span_links = span
        .span_links
        .iter()
        .map(|l| wire_link_v1(py, l))
        .collect();
    out.span_events = span
        .span_events
        .iter()
        .map(|e| wire_event_v1(py, e))
        .collect();

    out
}

/// Move a string `_dd.origin` tag into the chunk's origin carrier. Return whether the value left
/// the span's attributes.
fn lift_origin(
    py: Python<'_>,
    value: &AttributeValue,
    origin: &mut Option<PyBackedString>,
) -> bool {
    if let AttributeValue::Str(s) = value {
        if let Ok(wire_value) = PyBackedString::try_from(s.bind(py).clone()) {
            origin.get_or_insert(wire_value);
            return true;
        }
    }
    false
}

/// Project one span link.
///
/// The v0.4 link splits a 128-bit trace id into low and high halves. v1 carries the full id as 16
/// big-endian bytes. The flags field keeps the explicit-set sentinel bit. That bit is wire data
/// that every non-JSON format keeps raw.
fn wire_link_v1(py: Python<'_>, link: &NativeSpanLink<PyTraceData>) -> V1SpanLink<PyTraceData> {
    V1SpanLink {
        trace_id: (((link.trace_id_high as u128) << 64) | link.trace_id as u128).to_be_bytes(),
        span_id: link.span_id,
        tracestate: wire_str(py, link.tracestate.clone_ref(py)),
        flags: link.flags,
        attributes: link
            .attributes
            .iter()
            .map(|(k, v)| {
                (
                    wire_str(py, k.clone_ref(py)),
                    V1AttributeValue::String(wire_str(py, v.clone_ref(py))),
                )
            })
            .collect(),
    }
}

/// Project one span event.
fn wire_event_v1(py: Python<'_>, event: &NativeSpanEvent<PyTraceData>) -> V1SpanEvent<PyTraceData> {
    V1SpanEvent {
        time_unix_nano: event.time_unix_nano,
        name: wire_str(py, event.name.clone_ref(py)),
        attributes: event
            .attributes
            .iter()
            .map(|(k, v)| (wire_str(py, k.clone_ref(py)), wire_attr_v1(py, v)))
            .collect(),
    }
}

/// Project one event attribute. The v0.4 event value distinguishes a single value from an array
/// of values. The v1 value type holds both, and its Array variant cannot nest, so every array
/// member is a scalar.
fn wire_attr_v1(
    py: Python<'_>,
    value: &AttributeAnyValue<PyTraceData>,
) -> V1AttributeValue<PyTraceData> {
    match value {
        AttributeAnyValue::SingleValue(v) => wire_attr_scalar_v1(py, v),
        AttributeAnyValue::Array(items) => {
            V1AttributeValue::Array(items.iter().map(|v| wire_attr_scalar_v1(py, v)).collect())
        }
    }
}

/// Project one scalar event attribute value.
fn wire_attr_scalar_v1(
    py: Python<'_>,
    value: &AttributeArrayValue<PyTraceData>,
) -> V1AttributeValue<PyTraceData> {
    match value {
        AttributeArrayValue::String(s) => V1AttributeValue::String(wire_str(py, s.clone_ref(py))),
        AttributeArrayValue::Boolean(b) => V1AttributeValue::Bool(*b),
        AttributeArrayValue::Integer(i) => V1AttributeValue::Int(*i),
        AttributeArrayValue::Double(d) => V1AttributeValue::Float(*d),
    }
}

/// Parse a `_dd.p.dm` value, which dd-trace-py writes as `"-{mechanism}"`. Return None for any
/// other shape, so an unexpected value stays on the span as a plain attribute.
fn parse_decision_maker(value: &str) -> Option<u32> {
    value
        .strip_prefix('-')
        .and_then(|digits| digits.parse::<u32>().ok())
}

/// Read a sampling priority out of a float attribute. Priorities are small integers. A float is
/// accepted when exactly integral.
#[allow(clippy::cast_possible_truncation, clippy::cast_precision_loss)]
fn f64_to_i32(value: f64) -> Option<i32> {
    let truncated = value as i64;
    (truncated as f64 == value)
        .then(|| i32::try_from(truncated).ok())
        .flatten()
}
