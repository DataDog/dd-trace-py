//! Projection of a finished trace into the libdatadog v1 wire chunk.
//!
//! This logic encodes `SpanData` into a v1 native span. Every string in the chunk is a
//! [`PyBackedString`], so the worker thread reads the whole chunk without the GIL.

use pyo3::prelude::*;

use libdd_trace_model::{
    COMPONENT_KEY, DECISION_MAKER_KEY, ENV_KEY, ORIGIN_KEY, SAMPLING_PRIORITY_KEY, SPAN_KIND_KEY,
    VERSION_KEY,
};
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

/// Build the v1 wire chunk for one finished trace.
///
/// The chunk carries the trace id, the origin, the sampling priority and the sampling mechanism
/// in its own fields. The origin comes from the trace-level `dd_origin`, otherwise from the first
/// `_dd.origin` tag. The other three come from span attributes. A value of the wrong shape stays
/// on the span as a plain attribute.
///
/// Like [`super::wire::build_wire_span`], this reads the spans and never drains them, because
/// reading a finished span from Python is public API. It never raises: one lost attribute costs
/// less than one lost span.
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
        let wire_span = build_wire_span_v1(py, span, &mut chunk, &mut origin);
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
        start: span.start.max(0),
        duration: span.duration.unwrap_or(0).max(0),
        error: span.error != 0,
        name: wire_str(py, span.name.clone_ref(py)),
        service: wire_str(py, span.service.clone_ref(py)),
        resource: wire_str(py, span.resource.clone_ref(py)),
        r#type: wire_str(py, span.span_type.clone_ref(py)),
        ..Default::default()
    };

    for (key, value) in &span.attributes {
        // A key carrying lone surrogates has no valid UTF-8 wire form. Skip it rather than emit
        // bytes that the msgpack payload cannot legally carry.
        let Ok(wire_key) = PyBackedString::try_from(key.as_bound(py)) else {
            continue;
        };
        let key_str = wire_key.as_ref();
        if key_str == ORIGIN_KEY {
            // The tracer's parameter or an earlier span's tag wins, so a later `_dd.origin` tag
            // leaves the span. A non-string value with no origin yet stays a plain attribute.
            if origin.is_some() || promote_origin(py, value, origin) {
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

    // The attributes map merges two sources, tags and meta_struct, so a same-named tag and
    // struct tag can collide. Dedup for real: the struct value wins as the later insert.
    // The link and event maps have one source, so marking them deduped is sound.
    out.attributes.dedup();
    for link in &mut out.span_links {
        link.attributes.mark_deduped();
    }
    for event in &mut out.span_events {
        event.attributes.mark_deduped();
    }

    out
}

/// Promote a string `_dd.origin` tag into the chunk's origin carrier. Return whether the value
/// left the span's attributes.
fn promote_origin(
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

/// Project one event attribute.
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
/// Read a sampling priority out of a float attribute. Priorities are small integers. A float is
/// accepted when exactly integral.
#[allow(clippy::cast_possible_truncation, clippy::cast_precision_loss)]
fn f64_to_i32(value: f64) -> Option<i32> {
    let truncated = value as i64;
    (truncated as f64 == value)
        .then(|| i32::try_from(truncated).ok())
        .flatten()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_negated_decision_makers() {
        assert_eq!(parse_decision_maker("-4"), Some(4));
        assert_eq!(parse_decision_maker("0"), None);
        assert_eq!(parse_decision_maker("-"), None);
        assert_eq!(parse_decision_maker("foo"), None);
        assert_eq!(parse_decision_maker("-foo"), None);
    }

    #[test]
    fn reads_priorities_from_integral_floats_only() {
        assert_eq!(f64_to_i32(2.0), Some(2));
        assert_eq!(f64_to_i32(-1.0), Some(-1));
        assert_eq!(f64_to_i32(0.0), Some(0));
        assert_eq!(f64_to_i32(1.5), None);
        assert!(f64_to_i32(f64::NAN).is_none());
        assert!(f64_to_i32(f64::INFINITY).is_none());
        assert_eq!(f64_to_i32(2.0e9), Some(2_000_000_000));
        assert!(f64_to_i32(3.0e9).is_none());
    }
}
