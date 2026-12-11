from collections import deque
import time
from typing import Any
from typing import Optional

from ddtrace.internal import forksafe
from ddtrace.internal.native._native import SpanData
from ddtrace.internal.telemetry import telemetry_writer
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE
from ddtrace.llmobs._constants import DROPPED_IO_COLLECTION_ERROR
from ddtrace.llmobs._constants import ROOT_PARENT_ID
from ddtrace.llmobs._constants import LLMObsExportMode
from ddtrace.llmobs._constants import PromptSource
from ddtrace.llmobs._event_types import LLMObsSpanEvent
from ddtrace.llmobs._span import _LLMObsSpan
from ddtrace.llmobs._utils import get_llmobs_ml_app
from ddtrace.llmobs._utils import get_llmobs_model_provider
from ddtrace.llmobs._utils import get_llmobs_parent_id
from ddtrace.llmobs._utils import get_llmobs_session_id
from ddtrace.llmobs._utils import get_llmobs_span_kind
from ddtrace.llmobs._utils import get_llmobs_tags


class LLMObsTelemetryMetrics:
    INIT_TIME = "init_time"
    ENABLED = "product_enabled"
    RAW_SPAN_SIZE = "span.raw_size"
    SPAN_SIZE = "span.size"
    SPAN_STARTED = "span.start"
    SPAN_FINISHED = "span.finished"
    DROPPED_SPAN_EVENTS = "dropped_span_events"
    DROPPED_EVAL_EVENTS = "dropped_eval_events"
    ANNOTATIONS = "annotations"
    EVALS_SUBMITTED = "evals_submitted"
    FEEDBACK_SUBMITTED = "feedback_submitted"
    SPANS_EXPORTED = "spans_exported"
    USER_FLUSHES = "user_flush"
    INJECT_HEADERS = "inject_distributed_headers"
    ACTIVATE_HEADERS = "activate_distributed_headers"
    USER_PROCESSOR_CALLED = "user_processor_called"
    PROMPT_SOURCE = "prompt.source"
    PROMPT_FETCH_ERROR = "prompt.fetch.error"
    PROMPT_CRUD_ERROR = "prompt.crud.error"
    COST_TAGS_ANNOTATED = "cost_tags.annotated"
    COST_TAGS_SUBMITTED = "cost_tags.submitted"


def _find_tag_value_from_tags(tags: list[str], tag_key: str) -> Optional[str]:
    tag_string = next((tag for tag in tags if tag.startswith(f"{tag_key}:")), None)
    if not tag_string:
        return None
    return tag_string.split(f"{tag_key}:")[-1]


def _get_tags_from_span_event(event: LLMObsSpanEvent) -> list[tuple[str, str]]:
    span_kind = event.get("meta", {}).get("span", {}).get("kind", "")
    integration = _find_tag_value_from_tags(event.get("tags", []), "integration")
    ml_app = _find_tag_value_from_tags(event.get("tags", []), "ml_app")
    autoinstrumented = integration is not None
    error = event.get("status") == "error"
    return [
        ("span_kind", span_kind),
        ("autoinstrumented", str(int(autoinstrumented))),
        ("error", str(int(error))),
        ("integration", integration if integration else "N/A"),
        ("ml_app", ml_app if ml_app else "N/A"),
    ]


def _base_tags(error: Optional[str]) -> list[tuple[str, str]]:
    tags = [("error", "1" if error else "0")]
    if error:
        tags.append(("error_type", error))
    return tags


def record_llmobs_enabled(
    error: Optional[str],
    agentless_enabled: bool,
    site: str,
    start_ns: int,
    auto: bool,
    instrumented_proxy_urls: Optional[set[str]],
    ml_app: Optional[str],
    sample_rate: float,
) -> None:
    tags = _base_tags(error)
    tags.extend(
        [
            ("agentless", str(int(agentless_enabled) if agentless_enabled is not None else "N/A")),
            ("site", site),
            ("auto", str(int(auto))),
            ("instrumented_proxy_urls", "true" if instrumented_proxy_urls else "false"),
            ("ml_app", ml_app or "N/A"),
            ("sample_rate", str(sample_rate)),
        ]
    )
    init_time_ms = (time.time_ns() - start_ns) / 1e6
    telemetry_writer.add_distribution_metric(
        namespace=TELEMETRY_NAMESPACE.MLOBS, name=LLMObsTelemetryMetrics.INIT_TIME, value=init_time_ms, tags=tuple(tags)
    )
    telemetry_writer.add_count_metric(
        namespace=TELEMETRY_NAMESPACE.MLOBS, name=LLMObsTelemetryMetrics.ENABLED, value=1, tags=tuple(tags)
    )


def record_span_started() -> None:
    telemetry_writer.add_count_metric(
        namespace=TELEMETRY_NAMESPACE.MLOBS, name=LLMObsTelemetryMetrics.SPAN_STARTED, value=1
    )


def record_span_created(span: _LLMObsSpan, export_mode: LLMObsExportMode) -> None:
    is_root_span = get_llmobs_parent_id(span) == ROOT_PARENT_ID
    llmobs_tags = get_llmobs_tags(span) or {}
    has_session_id = get_llmobs_session_id(span) is not None
    integration = llmobs_tags.get("integration")
    autoinstrumented = integration is not None
    decorator = llmobs_tags.get("decorator") is not None
    span_kind = get_llmobs_span_kind(span)
    model_provider = get_llmobs_model_provider(span)
    ml_app = get_llmobs_ml_app(span)
    intake = export_mode.value

    tags = [
        ("autoinstrumented", str(int(autoinstrumented))),
        ("has_session_id", str(int(has_session_id))),
        ("is_root_span", str(int(is_root_span))),
        ("span_kind", span_kind or "N/A"),
        ("integration", integration or "N/A"),
        ("ml_app", ml_app or "N/A"),
        ("error", str(span.error)),
        ("intake", intake),
    ]
    if not autoinstrumented:
        tags.append(("decorator", str(int(decorator))))
    if model_provider:
        tags.append(("model_provider", model_provider))
    telemetry_writer.add_count_metric(
        namespace=TELEMETRY_NAMESPACE.MLOBS, name=LLMObsTelemetryMetrics.SPAN_FINISHED, value=1, tags=tuple(tags)
    )


def record_span_event_raw_size(event: LLMObsSpanEvent, raw_event_size: int) -> None:
    telemetry_writer.add_distribution_metric(
        namespace=TELEMETRY_NAMESPACE.MLOBS,
        name=LLMObsTelemetryMetrics.RAW_SPAN_SIZE,
        value=raw_event_size,
        tags=tuple(_get_tags_from_span_event(event)),
    )


def record_span_event_size(event: LLMObsSpanEvent, event_size: int) -> None:
    tags = _get_tags_from_span_event(event)
    truncated = DROPPED_IO_COLLECTION_ERROR in event.get("collection_errors", [])
    tags.append(("truncated", str(int(truncated))))
    telemetry_writer.add_distribution_metric(
        namespace=TELEMETRY_NAMESPACE.MLOBS, name=LLMObsTelemetryMetrics.SPAN_SIZE, value=event_size, tags=tuple(tags)
    )


# Drop counts for LLMObs.dropped_events(), by (event type, reason): the count tables, and a deque of the
# ones not in use. Each update takes a table from the deque and puts it back, so no two updates share one:
# the threads that drop events take no lock, a GC callback that drops events in the middle of an update
# adds to another table, and there are never more tables than updates in progress at once.
_DroppedCounts = tuple[list[dict[tuple[str, str], int]], deque[dict[tuple[str, str], int]]]


def _new_dropped_counts() -> _DroppedCounts:
    return [], deque()


_dropped_counts = _new_dropped_counts()
# Never written to, so that a forked child can switch to it (see _reset_dropped_events). None if the fork
# hook could not make them.
_next_dropped_counts: Optional[_DroppedCounts] = _new_dropped_counts()


def _reset_dropped_events() -> None:
    # A forked child starts from zero.
    global _dropped_counts, _next_dropped_counts
    if _next_dropped_counts is None:
        # The parent's fork hook could not make them. Emptying the current counts allocates nothing, so it
        # cannot fail too: a drop a GC callback records meanwhile may be missed, but none is inherited. The
        # tables go first, so that a table made between the two clears is still counted.
        _dropped_counts[0].clear()
        _dropped_counts[1].clear()
    else:
        # Nothing can run between these two stores, so no GC callback sees half of the switch. The next
        # counts are never the current ones: they stay None if making them fails.
        _dropped_counts, _next_dropped_counts = _next_dropped_counts, None
    # A drop a GC callback records while they are made adds to the child's counts.
    _next_dropped_counts = _new_dropped_counts()


forksafe.register(_reset_dropped_events)


def dropped_events() -> dict[str, dict[str, int]]:
    tables, _ = _dropped_counts
    by_type: dict[str, dict[str, int]] = {}
    # Each copy is one C call, so it sees a table before or after an update, never in the middle.
    for counts in tables.copy():
        for (event_type, error), count in counts.copy().items():
            errors = by_type.setdefault(event_type, {})
            errors[error] = errors.get(error, 0) + count
    return by_type


def record_dropped_payload(num_events: int, event_type: str, error: str) -> None:
    # Bound once, so the table goes back to the deque it came from even if a fork replaces the counts.
    tables, free_tables = _dropped_counts
    try:
        counts = free_tables.popleft()
    except IndexError:
        counts = {}
        tables.append(counts)
    try:
        key = (event_type, error)
        counts[key] = counts.get(key, 0) + num_events
    finally:
        free_tables.append(counts)
    name = (
        LLMObsTelemetryMetrics.DROPPED_EVAL_EVENTS
        if event_type == "evaluation_metric"
        else LLMObsTelemetryMetrics.DROPPED_SPAN_EVENTS
    )
    tags = [("error", error)]
    telemetry_writer.add_count_metric(
        namespace=TELEMETRY_NAMESPACE.MLOBS,
        name=name,
        value=num_events,
        tags=tuple(tags),
    )


def record_llmobs_annotate(span: Optional[_LLMObsSpan], error: Optional[str]) -> None:
    tags = _base_tags(error)
    span_kind = "N/A"
    is_root_span = "0"
    if span and isinstance(span, SpanData):
        span_kind = get_llmobs_span_kind(span) or "N/A"
        is_root_span = str(int(get_llmobs_parent_id(span) == ROOT_PARENT_ID))
    tags.extend([("span_kind", span_kind), ("is_root_span", is_root_span)])
    telemetry_writer.add_count_metric(
        namespace=TELEMETRY_NAMESPACE.MLOBS, name=LLMObsTelemetryMetrics.ANNOTATIONS, value=1, tags=tuple(tags)
    )


def record_cost_tags_annotated(span: _LLMObsSpan, source: str) -> None:
    tags = [
        ("span_kind", get_llmobs_span_kind(span) or "N/A"),
        ("source", source),
        ("ml_app", get_llmobs_ml_app(span) or "N/A"),
        ("model_provider", get_llmobs_model_provider(span) or "N/A"),
    ]
    telemetry_writer.add_count_metric(
        namespace=TELEMETRY_NAMESPACE.MLOBS,
        name=LLMObsTelemetryMetrics.COST_TAGS_ANNOTATED,
        value=1,
        tags=tuple(tags),
    )


def record_cost_tags_submitted(span: _LLMObsSpan, count: int, source: str, state: str, reason: str = "none") -> None:
    tags = [
        ("span_kind", get_llmobs_span_kind(span) or "N/A"),
        ("source", source),
        ("ml_app", get_llmobs_ml_app(span) or "N/A"),
        ("model_provider", get_llmobs_model_provider(span) or "N/A"),
        ("state", state),
        ("reason", reason),
    ]
    telemetry_writer.add_count_metric(
        namespace=TELEMETRY_NAMESPACE.MLOBS,
        name=LLMObsTelemetryMetrics.COST_TAGS_SUBMITTED,
        value=count,
        tags=tuple(tags),
    )


def record_llmobs_user_processor_called(error: bool) -> None:
    tags = [("error", "1" if error else "0")]
    telemetry_writer.add_count_metric(
        namespace=TELEMETRY_NAMESPACE.MLOBS,
        name=LLMObsTelemetryMetrics.USER_PROCESSOR_CALLED,
        value=1,
        tags=tuple(tags),
    )


def record_llmobs_submit_evaluation(join_on: dict[str, Any], metric_type: str, error: Optional[str]) -> None:
    _metric_type = metric_type if metric_type in ("categorical", "score", "boolean", "json") else "other"
    custom_joining_key = str(int(join_on.get("tag") is not None))
    tags = _base_tags(error)
    tags.extend([("metric_type", _metric_type), ("custom_joining_key", custom_joining_key)])
    telemetry_writer.add_count_metric(
        namespace=TELEMETRY_NAMESPACE.MLOBS, name=LLMObsTelemetryMetrics.EVALS_SUBMITTED, value=1, tags=tuple(tags)
    )


def record_llmobs_submit_feedback(target_type: str, metric_type: str, error: Optional[str]) -> None:
    _metric_type = metric_type if metric_type in ("categorical", "score", "boolean", "json", "text") else "other"
    _target_type = target_type if target_type in ("span_id", "trace_id", "session_id", "feedback_join_key") else "other"
    tags = _base_tags(error)
    tags.extend([("metric_type", _metric_type), ("target_type", _target_type)])
    telemetry_writer.add_count_metric(
        namespace=TELEMETRY_NAMESPACE.MLOBS,
        name=LLMObsTelemetryMetrics.FEEDBACK_SUBMITTED,
        value=1,
        tags=tuple(tags),
    )


def record_span_exported(span: Optional[_LLMObsSpan], error: Optional[str]) -> None:
    tags = _base_tags(error)
    span_kind = "N/A"
    is_root_span = "0"
    if span and isinstance(span, SpanData):
        span_kind = get_llmobs_span_kind(span) or "N/A"
        is_root_span = str(int(get_llmobs_parent_id(span) == ROOT_PARENT_ID))
    tags.extend([("span_kind", span_kind), ("is_root_span", is_root_span)])
    telemetry_writer.add_count_metric(
        namespace=TELEMETRY_NAMESPACE.MLOBS, name=LLMObsTelemetryMetrics.SPANS_EXPORTED, value=1, tags=tuple(tags)
    )


def record_user_flush(error: Optional[str]) -> None:
    tags = _base_tags(error)
    telemetry_writer.add_count_metric(
        namespace=TELEMETRY_NAMESPACE.MLOBS, name=LLMObsTelemetryMetrics.USER_FLUSHES, value=1, tags=tuple(tags)
    )


def record_inject_distributed_headers(error: Optional[str]) -> None:
    tags = _base_tags(error)
    telemetry_writer.add_count_metric(
        namespace=TELEMETRY_NAMESPACE.MLOBS, name=LLMObsTelemetryMetrics.INJECT_HEADERS, value=1, tags=tuple(tags)
    )


def record_activate_distributed_headers(error: Optional[str], carrier: Optional[str] = None) -> None:
    """carrier is the inbound carrier decision: baggage, tags, stale_baggage, or none."""
    tags = _base_tags(error)
    if carrier is not None:
        tags.append(("carrier", carrier))
    telemetry_writer.add_count_metric(
        namespace=TELEMETRY_NAMESPACE.MLOBS, name=LLMObsTelemetryMetrics.ACTIVATE_HEADERS, value=1, tags=tuple(tags)
    )


def record_prompt_source(source: PromptSource) -> None:
    """Record the source of a prompt fetch."""
    tags = [("from", source.value)]
    telemetry_writer.add_count_metric(
        namespace=TELEMETRY_NAMESPACE.MLOBS,
        name=LLMObsTelemetryMetrics.PROMPT_SOURCE,
        value=1,
        tags=tuple(tags),
    )


def record_prompt_fetch_error(error_type: str) -> None:
    """Record a prompt fetch error."""
    tags = [("error_type", error_type)]
    telemetry_writer.add_count_metric(
        namespace=TELEMETRY_NAMESPACE.MLOBS,
        name=LLMObsTelemetryMetrics.PROMPT_FETCH_ERROR,
        value=1,
        tags=tuple(tags),
    )


def record_prompt_crud_error(method: str, error_type: str, status: int) -> None:
    """Record a prompt CRUD API error."""
    tags = [("method", method), ("error_type", error_type), ("status", str(status))]
    telemetry_writer.add_count_metric(
        namespace=TELEMETRY_NAMESPACE.MLOBS,
        name=LLMObsTelemetryMetrics.PROMPT_CRUD_ERROR,
        value=1,
        tags=tuple(tags),
    )
