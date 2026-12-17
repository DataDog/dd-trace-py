//! Projection of a finished trace into the libdatadog v1 wire chunk.
//!
//! This logic encodes `SpanData` into a v1 native span. Every string in the chunk is a
//! [`PyBackedString`], so the worker thread reads the whole chunk without the GIL.

use pyo3::prelude::*;

use libdd_trace_model::{
    f64_to_exact_i64, COMPONENT_KEY, DECISION_MAKER_KEY, ENV_KEY, ORIGIN_KEY,
    SAMPLING_PRIORITY_KEY, SPAN_KIND_KEY, VERSION_KEY,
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

/// Marks the chunk-local root when its parent is outside the chunk.
const TOP_LEVEL_KEY: &str = "_dd.top_level";

/// Build the v1 wire chunk for one finished trace.
///
/// The chunk carries the trace id, the origin, the sampling priority and the sampling mechanism
/// in its own fields, taken by [`extract_chunk_attrs`]. A value of the wrong shape stays on the
/// span as a plain attribute.
///
/// Like [`super::wire::build_wire_span`], this reads the spans and never drains them, because
/// reading a finished span from Python is public API. It never raises: one lost attribute costs
/// less than one lost span.
pub(crate) fn build_wire_chunk_v1(
    py: Python<'_>,
    spans: &[Py<SpanData>],
    dd_origin: Option<&PyBackedString>,
) -> (V1TraceChunk<PyTraceData>, usize) {
    let mut skipped: usize = 0;
    let mut chunk = V1TraceChunk::<PyTraceData> {
        trace_id: spans
            .first()
            .and_then(|span| {
                let Ok(span) = span.bind(py).try_borrow() else {
                    return None;
                };
                Some(span.trace_id)
            })
            .unwrap_or_default()
            .to_be_bytes(),
        // The origin is a reserved internal tag, exempt from the user-tag length cap.
        origin: dd_origin
            .map(|origin| origin.clone_ref(py))
            .unwrap_or_default(),
        ..Default::default()
    };
    extract_chunk_attrs(py, spans, &mut chunk);
    let has_priority = chunk.priority.is_some();
    let has_mechanism = chunk.sampling_mechanism.is_some();
    for span in spans {
        // Hold the borrow only while this span is projected.
        let Ok(span) = span.bind(py).try_borrow() else {
            skipped += 1;
            continue;
        };
        chunk
            .spans
            .push(build_wire_span_v1(py, &span, has_priority, has_mechanism));
    }
    (chunk, skipped)
}

/// Extract the origin, the sampling priority and the sampling mechanism onto the chunk.
fn extract_chunk_attrs(
    py: Python<'_>,
    spans: &[Py<SpanData>],
    chunk: &mut V1TraceChunk<PyTraceData>,
) {
    let mut origin: Option<PyBackedString> = None;
    let mut priority: Option<i32> = None;
    let mut mechanism: Option<u32> = None;
    for span in spans {
        let mut span_origin = None;
        let mut span_priority = None;
        let mut span_mechanism = None;
        let Ok(span) = span.bind(py).try_borrow() else {
            continue;
        };
        let mut is_root = span.parent_id == 0;
        for (key, value) in &span.attributes {
            let Ok(wire_key) = PyBackedString::try_from(key.as_bound(py)) else {
                continue;
            };
            match wire_key.as_ref() {
                TOP_LEVEL_KEY => {
                    is_root = is_root
                        || matches!(value, AttributeValue::Int(1) | AttributeValue::Float(1.0))
                }
                ORIGIN_KEY => {
                    if let AttributeValue::Str(s) = value {
                        if let Ok(wire_value) = PyBackedString::try_from(s.bind(py).clone()) {
                            span_origin = Some(wire_value);
                        }
                    }
                }
                SAMPLING_PRIORITY_KEY => {
                    span_priority = match value {
                        AttributeValue::Int(i) => i32::try_from(*i).ok(),
                        AttributeValue::Float(f) => {
                            f64_to_exact_i64(*f).and_then(|v| i32::try_from(v).ok())
                        }
                        _ => None,
                    };
                }
                DECISION_MAKER_KEY => {
                    // The hyphen prefixes the mechanism: "-4" is mechanism 4.
                    if let AttributeValue::Str(s) = value {
                        if let Ok(wire_value) = PyBackedString::try_from(s.bind(py).clone()) {
                            span_mechanism = wire_value.parse::<i32>().ok().map(i32::unsigned_abs);
                        }
                    }
                }
                _ => {}
            }
        }
        if is_root {
            // The root is authoritative: its values, or their absence, replace every fallback.
            origin = span_origin;
            priority = span_priority;
            mechanism = span_mechanism;
            break;
        }
        origin = origin.or(span_origin);
        priority = priority.or(span_priority);
        mechanism = mechanism.or(span_mechanism);
    }
    if let Some(origin) = origin {
        // An empty origin means the tracer set none, and that parameter outranks the spans.
        if chunk.origin.as_ref().is_empty() {
            chunk.origin = origin;
        }
    }
    chunk.priority = priority;
    chunk.sampling_mechanism = mechanism;
}

/// Build the v1 wire span for `span`. [`extract_chunk_attrs`] took the chunk-level fields, so
/// their keys never stay on the span.
fn build_wire_span_v1(
    py: Python<'_>,
    span: &SpanData,
    has_priority: bool,
    has_mechanism: bool,
) -> V1Span<PyTraceData> {
    let mut out = V1Span {
        span_id: span.span_id,
        parent_id: span.parent_id,
        start: span.start,
        duration: span.duration.unwrap_or(0),
        error: span.error != 0,
        name: wire_str(py, span.name.clone_ref(py)),
        service: wire_str(py, span.service.clone_ref(py)),
        resource: wire_str(py, span.resource.clone_ref(py)),
        r#type: wire_str(py, span.span_type.clone_ref(py)),
        ..Default::default()
    };

    for (key, value) in &span.attributes {
        // Skip keys that are not valid utf-8.
        let Ok(wire_key) = PyBackedString::try_from(key.as_bound(py)) else {
            continue;
        };
        let key_str = wire_key.as_ref();
        // The chunk's fields carry the promoted keys, so their values never stay on the span.
        if key_str == ORIGIN_KEY
            || (key_str == SAMPLING_PRIORITY_KEY && has_priority)
            || (key_str == DECISION_MAKER_KEY && has_mechanism)
        {
            continue;
        }
        match value {
            AttributeValue::Str(s) => {
                let Ok(wire_value) = PyBackedString::try_from(s.bind(py).clone()) else {
                    continue;
                };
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
                out.attributes
                    .insert(wire_str(py, wire_key), V1AttributeValue::Int(*i));
            }
            AttributeValue::Float(f) => {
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
    // struct tag can collide.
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
