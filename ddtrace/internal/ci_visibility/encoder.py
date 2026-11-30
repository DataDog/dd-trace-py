from __future__ import annotations

from collections.abc import Mapping
import json
from typing import Any
from typing import NoReturn
from typing import Optional
from typing import Protocol
from typing import Union
from typing import cast
from uuid import uuid4

from ddtrace.constants import ERROR_MSG
from ddtrace.constants import ERROR_STACK
from ddtrace.ext import SpanTypes
from ddtrace.internal._encoding import BufferedEncoder
from ddtrace.internal._encoding import packb as msgpack_packb
from ddtrace.internal.ci_visibility.constants import COVERAGE_TAG_NAME
from ddtrace.internal.ci_visibility.constants import EVENT_TYPE
from ddtrace.internal.ci_visibility.constants import ITR_CORRELATION_ID_TAG_NAME
from ddtrace.internal.ci_visibility.constants import MODULE_ID
from ddtrace.internal.ci_visibility.constants import MODULE_TYPE
from ddtrace.internal.ci_visibility.constants import SESSION_ID
from ddtrace.internal.ci_visibility.constants import SESSION_TYPE
from ddtrace.internal.ci_visibility.constants import SHARED_COVERAGE_TAG_NAME
from ddtrace.internal.ci_visibility.constants import SUITE_ID
from ddtrace.internal.ci_visibility.constants import SUITE_TYPE
from ddtrace.internal.ci_visibility.telemetry.payload import ENDPOINT
from ddtrace.internal.ci_visibility.telemetry.payload import record_endpoint_payload_events_count
from ddtrace.internal.ci_visibility.telemetry.payload import record_endpoint_payload_events_serialization_time
from ddtrace.internal.encoding import JSONEncoderV2
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native._native import Context
from ddtrace.internal.native._native import SpanData
from ddtrace.internal.settings import env
from ddtrace.internal.threads import RLock
from ddtrace.internal.utils.time import StopWatch
from ddtrace.internal.writer.writer import NoEncodableSpansError


log = get_logger(__name__)


class _EncodableSpanProtocol(Protocol):
    """Structural span interface CI Visibility encoding needs.

    Lets this module type-annotate spans without a runtime dependency on the concrete
    ddtrace._trace.span.Span class.
    """

    span_id: int
    parent_id: Optional[int]
    span_type: Optional[str]
    duration_ns: Optional[int]

    @property
    def context(self) -> Context: ...

    def _get_str_attribute(self, key: str) -> Optional[str]: ...
    def _get_str_attributes(self) -> Mapping[str, str]: ...
    def _get_numeric_attributes(self) -> Mapping[str, Union[int, float]]: ...
    def _get_struct_tag(self, key: str) -> Optional[dict[str, Any]]: ...


class CIVisibilityEncoderV01(BufferedEncoder):
    content_type = "application/msgpack"
    PAYLOAD_FORMAT_VERSION = 1
    TEST_SUITE_EVENT_VERSION = 1
    TEST_EVENT_VERSION = 2
    ENDPOINT_TYPE = ENDPOINT.TEST_CYCLE
    _MAX_PAYLOAD_SIZE = 5 * 1024 * 1024  # 5MB
    _MAX_META_TAG_VALUE_LENGTH = 5000
    # The most useful part of an error (the failing frame and exception line) is at the end.
    _TAIL_TRUNCATED_META_KEYS = frozenset({ERROR_STACK, ERROR_MSG})

    def __init__(self, *args: Any) -> None:
        # DEV: args are not used here, but are used by BufferedEncoder's __cinit__() method,
        #      which is called implicitly by Cython.
        super().__init__()  # type: ignore[call-arg]
        self._metadata: dict[str, dict[str, str]] = {}
        self._lock = RLock()
        self._is_xdist_worker = env.get("PYTEST_XDIST_WORKER") is not None
        self._init_buffer()

    def __len__(self) -> int:
        with self._lock:
            return len(self.buffer)

    def set_metadata(self, event_type: str, metadata: dict[str, str]) -> None:
        self._metadata.setdefault(event_type, {}).update(metadata)

    def _init_buffer(self) -> None:
        with self._lock:
            self.buffer: list[Any] = []

    def put(self, item: Any) -> None:
        with self._lock:
            self.buffer.append(item)

    def encode_traces(self, traces: Any) -> NoReturn:
        """
        Only used for LogWriter, not called for CI Visibility currently
        """
        raise NotImplementedError()

    def encode(self) -> list[tuple[Optional[bytes], int]]:
        with self._lock:
            if not self.buffer:
                return []
            payloads = []
            with StopWatch() as sw:
                payloads = self._build_payload(self.buffer)
            record_endpoint_payload_events_serialization_time(endpoint=self.ENDPOINT_TYPE, seconds=sw.elapsed())
            self._init_buffer()
            return payloads

    def _get_parent_session(self, traces: list[list[_EncodableSpanProtocol]]) -> int:
        for trace in traces:
            for span in trace:
                if span._get_str_attribute(EVENT_TYPE) == SESSION_TYPE and span.parent_id is not None:
                    return span.parent_id
        return 0

    def _build_payload(self, traces: list[list[_EncodableSpanProtocol]]) -> list[tuple[Optional[bytes], int]]:
        """
        Build multiple payloads from traces, splitting when necessary to stay under size limits.
        Uses index-based recursive approach to avoid copying slices.

        Returns a list of (payload_bytes, trace_count) tuples, where each payload contains
        as many traces as possible without exceeding _MAX_PAYLOAD_SIZE.
        """
        if not traces:
            return []

        new_parent_session_span_id = self._get_parent_session(traces)
        return self._build_payloads_recursive(traces, 0, len(traces), new_parent_session_span_id)

    def _build_payloads_recursive(
        self, traces: list[list[_EncodableSpanProtocol]], start_idx: int, end_idx: int, new_parent_session_span_id: int
    ) -> list[tuple[Optional[bytes], int]]:
        """
        Recursively build payloads using start/end indexes to avoid slice copying.

        Args:
            traces: Full list of traces
            start_idx: Start index (inclusive)
            end_idx: End index (exclusive)
            new_parent_session_span_id: Parent session span ID

        Returns:
            list of (payload_bytes, trace_count) tuples
        """
        if start_idx >= end_idx:
            return []

        trace_count = end_idx - start_idx

        # Convert traces to spans with filtering (using indexes)
        all_spans_with_trace_info = self._convert_traces_to_spans_indexed(
            traces, start_idx, end_idx, new_parent_session_span_id
        )

        # Get all spans (flattened)
        all_spans = [span for _, trace_spans in all_spans_with_trace_info for span in trace_spans]

        if not all_spans:
            log.debug("No spans to encode after filtering, skipping chunk")
            return []

        # Try to create payload from all spans
        payload = self._create_payload_from_spans(all_spans)

        if len(payload) <= self._MAX_PAYLOAD_SIZE or trace_count == 1:
            # Payload fits or we can't split further (single trace)
            record_endpoint_payload_events_count(endpoint=self.ENDPOINT_TYPE, count=len(all_spans))
            return [(payload, trace_count)]
        else:
            # Payload is too large, split in half recursively
            mid_idx = start_idx + (trace_count + 1) // 2

            # Process both halves recursively
            left_payloads = self._build_payloads_recursive(traces, start_idx, mid_idx, new_parent_session_span_id)
            right_payloads = self._build_payloads_recursive(traces, mid_idx, end_idx, new_parent_session_span_id)

            # Combine results
            return left_payloads + right_payloads

    def _convert_traces_to_spans_indexed(
        self, traces: list[list[_EncodableSpanProtocol]], start_idx: int, end_idx: int, new_parent_session_span_id: int
    ) -> list[tuple[int, list[dict[str, Any]]]]:
        """Convert traces to spans with xdist filtering applied, using indexes to avoid slicing."""
        all_spans_with_trace_info = []
        for trace_idx in range(start_idx, end_idx):
            trace = traces[trace_idx]
            trace_spans = [
                self._convert_span(span, trace[0].context.dd_origin, new_parent_session_span_id)
                for span in trace
                if (not self._is_xdist_worker) or (span._get_str_attribute(EVENT_TYPE) != SESSION_TYPE)
            ]
            all_spans_with_trace_info.append((trace_idx, trace_spans))

        return all_spans_with_trace_info

    def _create_payload_from_spans(self, spans: list[dict[str, Any]]) -> bytes:
        """Create a payload from the given spans."""
        return CIVisibilityEncoderV01._pack_payload(
            {
                "version": self.PAYLOAD_FORMAT_VERSION,
                "metadata": self._truncate_payload_metadata(self._metadata),
                "events": spans,
            }
        )

    @staticmethod
    def _pack_payload(payload: Any) -> bytes:
        return msgpack_packb(payload)

    def _convert_span(
        self, span: _EncodableSpanProtocol, dd_origin: Optional[str] = None, new_parent_session_span_id: int = 0
    ) -> dict[str, Any]:
        sp = JSONEncoderV2._span_to_dict(cast(SpanData, span))
        sp = JSONEncoderV2._normalize_span(sp)
        sp["type"] = span._get_str_attribute(EVENT_TYPE) or span.span_type
        sp["duration"] = span.duration_ns
        sp["meta"] = dict(sorted(span._get_str_attributes().items()))
        sp["metrics"] = dict(sorted(span._get_numeric_attributes().items()))
        if dd_origin is not None:
            sp["meta"].update({"_dd.origin": dd_origin})
        sp = CIVisibilityEncoderV01._filter_ids(sp, new_parent_session_span_id)
        sp["meta"] = CIVisibilityEncoderV01._truncate_meta_string_values(sp["meta"])

        version = CIVisibilityEncoderV01.TEST_SUITE_EVENT_VERSION
        if span._get_str_attribute(EVENT_TYPE) == "test":
            version = CIVisibilityEncoderV01.TEST_EVENT_VERSION

        if span.span_type == "test":
            event_type = span._get_str_attribute(EVENT_TYPE)
        else:
            event_type = "span"

        return {"version": version, "type": event_type, "content": sp}

    @staticmethod
    def _filter_ids(sp: dict[str, Any], new_parent_session_span_id: int = 0) -> dict[str, Any]:
        """
        Remove trace/span/parent IDs if non-test event, move session/module/suite IDs from meta to outer content layer.
        """
        if sp["meta"].get(EVENT_TYPE) in [SESSION_TYPE, MODULE_TYPE, SUITE_TYPE]:
            del sp["trace_id"]
            del sp["span_id"]
            del sp["parent_id"]
        else:
            sp["trace_id"] = int(sp.get("trace_id") or "1")
            sp["parent_id"] = int(sp.get("parent_id") or "1")
            sp["span_id"] = int(sp.get("span_id") or "1")
        if sp["meta"].get(EVENT_TYPE) in [SESSION_TYPE, MODULE_TYPE, SUITE_TYPE, SpanTypes.TEST]:
            test_session_id = new_parent_session_span_id or sp["meta"].get(SESSION_ID)
            if test_session_id:
                sp[SESSION_ID] = int(test_session_id)
                del sp["meta"][SESSION_ID]
        if sp["meta"].get(EVENT_TYPE) in [MODULE_TYPE, SUITE_TYPE, SpanTypes.TEST]:
            test_module_id = sp["meta"].get(MODULE_ID)
            if test_module_id:
                sp[MODULE_ID] = int(test_module_id)
                del sp["meta"][MODULE_ID]
        if sp["meta"].get(EVENT_TYPE) in [SUITE_TYPE, SpanTypes.TEST]:
            test_suite_id = sp["meta"].get(SUITE_ID)
            if test_suite_id:
                sp[SUITE_ID] = int(test_suite_id)
                del sp["meta"][SUITE_ID]
        if COVERAGE_TAG_NAME in sp["meta"]:
            del sp["meta"][COVERAGE_TAG_NAME]
        if ITR_CORRELATION_ID_TAG_NAME in sp["meta"]:
            sp[ITR_CORRELATION_ID_TAG_NAME] = sp["meta"][ITR_CORRELATION_ID_TAG_NAME]
            del sp["meta"][ITR_CORRELATION_ID_TAG_NAME]
        return sp

    @staticmethod
    def _truncate_meta_string_values(meta: dict[str, Any]) -> dict[str, Any]:
        max_length = CIVisibilityEncoderV01._MAX_META_TAG_VALUE_LENGTH
        tail_keys = CIVisibilityEncoderV01._TAIL_TRUNCATED_META_KEYS
        return {
            key: (value[-max_length:] if key in tail_keys else value[:max_length]) if isinstance(value, str) else value
            for key, value in meta.items()
        }

    @staticmethod
    def _truncate_payload_metadata(metadata: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
        return {
            event_type: CIVisibilityEncoderV01._truncate_meta_string_values(event_metadata)
            for event_type, event_metadata in metadata.items()
        }


class CIVisibilityCoverageEncoderV02(CIVisibilityEncoderV01):
    PAYLOAD_FORMAT_VERSION = 2
    ENDPOINT_TYPE = ENDPOINT.CODE_COVERAGE
    boundary = uuid4().hex
    content_type = "multipart/form-data; boundary=%s" % boundary
    itr_suite_skipping_mode = False

    def _set_itr_suite_skipping_mode(self, new_value: bool) -> None:
        self.itr_suite_skipping_mode = new_value

    def put(self, item: list[_EncodableSpanProtocol]) -> None:
        spans_with_coverage = [
            span
            for span in item
            if COVERAGE_TAG_NAME in span._get_str_attributes() or span._get_struct_tag(COVERAGE_TAG_NAME) is not None
        ]
        # Also include session span for parent session ID lookup, and for its shared coverage record
        session_span = next((span for span in item if span._get_str_attribute(EVENT_TYPE) == SESSION_TYPE), None)
        if session_span and session_span not in spans_with_coverage:
            spans_with_coverage.append(session_span)

        if not spans_with_coverage:
            raise NoEncodableSpansError()
        return super().put(spans_with_coverage)

    def _build_coverage_attachment(self, data: bytes) -> list[bytes]:
        return [
            b"--%s" % self.boundary.encode("utf-8"),
            b'Content-Disposition: form-data; name="coverage1"; filename="coverage1.msgpack"',
            b"Content-Type: application/msgpack",
            b"",
            data,
        ]

    def _build_event_json_attachment(self) -> list[bytes]:
        return [
            b"--%s" % self.boundary.encode("utf-8"),
            b'Content-Disposition: form-data; name="event"; filename="event.json"',
            b"Content-Type: application/json",
            b"",
            b'{"dummy":true}',
        ]

    def _build_body(self, data: bytes) -> list[bytes]:
        return (
            self._build_coverage_attachment(data)
            + self._build_event_json_attachment()
            + [b"--%s--" % self.boundary.encode("utf-8")]
        )

    def _build_data(self, traces: list[list[_EncodableSpanProtocol]]) -> Optional[bytes]:
        new_parent_session_span_id = self._get_parent_session(traces)
        normalized_covs = [
            self._convert_span(span, new_parent_session_span_id=new_parent_session_span_id)
            for trace in traces
            for span in trace
            if (COVERAGE_TAG_NAME in span._get_str_attributes() or span._get_struct_tag(COVERAGE_TAG_NAME) is not None)
        ]
        for trace in traces:
            for span in trace:
                shared = span._get_struct_tag(SHARED_COVERAGE_TAG_NAME)
                if shared is not None:
                    normalized_covs.extend(self._convert_shared(span, shared, new_parent_session_span_id))
        if not normalized_covs:
            return None
        record_endpoint_payload_events_count(endpoint=ENDPOINT.CODE_COVERAGE, count=len(normalized_covs))
        # TODO: Split the events in several payloads as needed to avoid hitting the intake's maximum payload size.
        return msgpack_packb({"version": self.PAYLOAD_FORMAT_VERSION, "coverages": normalized_covs})

    def _build_payload(self, traces: list[list[_EncodableSpanProtocol]]) -> list[tuple[Optional[bytes], int]]:
        data = self._build_data(traces)
        if not data:
            return []
        return [(b"\r\n".join(self._build_body(data)), len(data))]

    @staticmethod
    def _convert_shared(
        span: _EncodableSpanProtocol, shared: dict[str, Any], new_parent_session_span_id: int = 0
    ) -> list[dict[str, Any]]:
        """One record per part of a process's Shared lines; a Shared record has no span id and no suite id."""
        test_session_id = new_parent_session_span_id or int(span._get_str_attribute(SESSION_ID) or "1")
        return [
            {"test_session_id": test_session_id, "shared": part, "files": files}
            for part, files in shared.items()
            if files
        ]

    def _convert_span(
        self, span: _EncodableSpanProtocol, dd_origin: Optional[str] = None, new_parent_session_span_id: int = 0
    ) -> dict[str, Any]:
        # DEV: new_parent_session_span_id is unused here, but it is used in super class
        files: dict[str, Any] = {}

        files_struct_tag_value = span._get_struct_tag(COVERAGE_TAG_NAME)
        if files_struct_tag_value is not None and "files" in files_struct_tag_value:
            files = files_struct_tag_value["files"]
        elif COVERAGE_TAG_NAME in span._get_str_attributes():
            files = json.loads(str(span._get_str_attribute(COVERAGE_TAG_NAME)))["files"]

        converted_span = {
            "test_session_id": new_parent_session_span_id or int(span._get_str_attribute(SESSION_ID) or "1"),
            "test_suite_id": int(span._get_str_attribute(SUITE_ID) or "1"),
            "files": files,
        }

        if not self.itr_suite_skipping_mode:
            converted_span["span_id"] = span.span_id

        log.debug("Span converted to coverage event: %s", converted_span)

        return converted_span


class CIVisibilityCoverageReportEncoder:
    """Simple encoder specifically for coverage report uploads.

    This encoder handles a single coverage report upload per session,
    creating multipart form data with the compressed report and metadata.

    Note: This encoder is called directly via encode_coverage_report() by the recorder,
    not through the put()/encode() BufferedEncoder pattern. However, it still needs
    to implement the encoder interface methods for compatibility with the writer's
    generic code paths.
    """

    content_type = "multipart/form-data"
    ENDPOINT_TYPE = ENDPOINT.COVERAGE_REPORT

    def __init__(self) -> None:
        self.boundary = uuid4().hex
        self.content_type = f"multipart/form-data; boundary={self.boundary}"

    def __len__(self) -> int:
        """Return 0 as this encoder doesn't use a buffer.

        This encoder handles coverage reports differently from standard encoders:
        - Standard encoders: buffer spans via put(), then encode() on periodic flush
        - Coverage encoder: direct upload via encode_coverage_report() for immediate synchronous delivery

        The no-op implementation satisfies the writer's generic interface (which iterates
        over all clients and checks len(encoder)), while the actual upload happens through
        the custom encode_coverage_report() method called directly by the recorder.
        """
        return 0

    def put(self, item: Any) -> None:
        """No-op: Coverage reports are uploaded directly, not buffered.

        This method exists for interface compatibility but is not used. Coverage reports
        require immediate synchronous upload at session finish (before process exit),
        so they bypass the standard put()/encode() buffering pattern.

        Args:
            item: Unused - coverage reports are uploaded via encode_coverage_report()
        """
        pass

    def encode(self) -> list[tuple[Optional[bytes], int]]:
        """Return empty list as this encoder doesn't buffer items.

        Coverage reports are uploaded immediately via encode_coverage_report() rather than
        being buffered and flushed periodically. This ensures synchronous delivery before
        the test session ends.

        Returns:
            Empty list - no buffered payloads to encode
        """
        return []

    def encode_coverage_report(self, report_bytes: bytes, coverage_format: str, event_data: dict[str, Any]) -> bytes:
        """Encode coverage report as multipart form data.

        Args:
            report_bytes: The raw coverage report content
            coverage_format: The format of the report (e.g., 'lcov')
            event_data: Metadata about the coverage report (git info, service, timestamp, etc.)

        Returns:
            The encoded multipart form data as bytes
        """
        import gzip

        # Compress the report
        compressed_report = gzip.compress(report_bytes)

        # Build multipart form data
        parts = []

        # Coverage file part
        parts.extend(
            [
                f"--{self.boundary}",
                f'Content-Disposition: form-data; name="coverage"; filename="coverage.{coverage_format}.gz"',
                "Content-Type: application/gzip",
                "",
            ]
        )

        # Add binary data (we'll handle this separately)
        parts_text = "\r\n".join(parts) + "\r\n"

        # Event metadata part
        event_parts = [
            f"--{self.boundary}",
            'Content-Disposition: form-data; name="event"; filename="event.json"',
            "Content-Type: application/json",
            "",
            json.dumps(event_data),
            f"--{self.boundary}--",
        ]
        event_text = "\r\n".join(event_parts)

        # Combine all parts
        return parts_text.encode() + compressed_report + b"\r\n" + event_text.encode()
