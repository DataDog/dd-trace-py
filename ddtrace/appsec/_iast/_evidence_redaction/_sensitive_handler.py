from bisect import bisect_left
from bisect import bisect_right
from enum import IntEnum
from operator import attrgetter
import re
import string
from typing import Any
from typing import NamedTuple
from typing import Sequence

from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings._config import config
from ddtrace.internal.settings.asm import config as asm_config

from .._taint_tracking import OriginType
from .._utils import _get_source_index
from ..constants import MAX_REDACTION_VALUE_LENGTH
from ..constants import VULN_CMDI
from ..constants import VULN_CODE_INJECTION
from ..constants import VULN_HEADER_INJECTION
from ..constants import VULN_SQL_INJECTION
from ..constants import VULN_SSRF
from ..constants import VULN_UNTRUSTED_SERIALIZATION
from ..constants import VULN_UNVALIDATED_REDIRECT
from ..constants import VULN_XSS
from .command_injection_sensitive_analyzer import command_injection_sensitive_analyzer
from .default_sensitive_analyzer import default_sensitive_analyzer
from .header_injection_sensitive_analyzer import header_injection_sensitive_analyzer
from .sql_sensitive_analyzer import sql_sensitive_analyzer
from .url_sensitive_analyzer import url_sensitive_analyzer


log = get_logger(__name__)

REDACTED_SOURCE_BUFFER = string.ascii_letters + string.digits
LEN_SOURCE_BUFFER = len(REDACTED_SOURCE_BUFFER)
VALUE_MAX_LENGHT = 45


def get_redacted_source(length):
    full_repeats = length // LEN_SOURCE_BUFFER
    remainder = length % LEN_SOURCE_BUFFER
    result = REDACTED_SOURCE_BUFFER * full_repeats + REDACTED_SOURCE_BUFFER[:remainder]
    return result


class _TaintKind(IntEnum):
    """Precedence when tainted spans overlap (lower value wins)."""

    SENSITIVE = 0
    UNRESOLVED = 1
    ORDINARY = 2


class _Span(NamedTuple):
    """Half-open interval [start, end) in evidence coordinates; start == end is a zero-width marker."""

    start: int
    end: int


class _TaintedSpan(NamedTuple):
    start: int
    end: int
    kind: _TaintKind
    order: int
    source_index: int
    source: Any
    protected_value: Any


_SPAN_SORT_KEY = attrgetter("start", "kind", "end", "order")
_SPAN_WINNER_KEY = attrgetter("kind", "start", "order")


class SensitiveHandler:
    """
    Class responsible for handling sensitive information.
    """

    def __init__(self):
        self._name_pattern = re.compile(asm_config._iast_redaction_name_pattern, re.IGNORECASE | re.MULTILINE)
        self._value_pattern = re.compile(asm_config._iast_redaction_value_pattern, re.IGNORECASE | re.MULTILINE)
        # Query string obfuscation pattern for synchronization with span-level redaction
        self._query_string_pattern = config._obfuscation_query_string_pattern

        self._sensitive_analyzers = {
            VULN_CMDI: command_injection_sensitive_analyzer,
            VULN_SQL_INJECTION: sql_sensitive_analyzer,
            VULN_SSRF: url_sensitive_analyzer,
            VULN_UNVALIDATED_REDIRECT: url_sensitive_analyzer,
            VULN_HEADER_INJECTION: header_injection_sensitive_analyzer,
            VULN_XSS: default_sensitive_analyzer,
            VULN_CODE_INJECTION: default_sensitive_analyzer,
            VULN_UNTRUSTED_SERIALIZATION: default_sensitive_analyzer,
        }

    def is_sensible_name(self, name):
        """
        Checks if a name is sensible based on the name pattern.

        Args:
        - name (str): The name to check.

        Returns:
        - bool: True if the name is sensible, False otherwise.
        """
        return bool(self._name_pattern.search(name))

    def is_sensible_value(self, value):
        """
        Checks if a value is sensible based on the value pattern.

        Args:
        - value (str): The value to check.

        Returns:
        - bool: True if the value is sensible, False otherwise.
        """
        if len(value) > MAX_REDACTION_VALUE_LENGTH:
            return True
        if isinstance(value, bytes):
            try:
                value = value.decode("utf-8")
            except UnicodeDecodeError:
                return True
        return bool(self._value_pattern.search(value))

    def is_query_string_source(self, source):
        """
        Checks if a source originates from a query string.

        Args:
        - source: The source to check.

        Returns:
        - bool: True if the source is from a query string, False otherwise.
        """
        try:
            return source is not None and hasattr(source, "origin") and source.origin == OriginType.QUERY
        except Exception:
            return False

    def is_sensible_source(self, source):
        """
        Checks if a source is sensible.

        Args:
        - source (dict): The source to check.

        Returns:
        - bool: True if the source is sensible, False otherwise.
        """
        if source is None:
            return False

        if source.name is not None and self.is_sensible_name(source.name):
            return True

        if source.value is None:
            return False

        # For query string sources, check against the query string obfuscation pattern
        # to maintain synchronization with span-level redaction
        if self.is_query_string_source(source) and self._query_string_pattern is not None:
            try:
                # Convert pattern to string for matching (pattern is in bytes, source value is string)
                value_bytes = source.value if isinstance(source.value, bytes) else source.value.encode("utf-8")
                if self._query_string_pattern.search(value_bytes):
                    return True
            except Exception:
                log.debug("Error checking query string pattern against source", exc_info=True)

        # Standard IAST redaction patterns
        return self.is_sensible_value(source.value)

    def scrub_evidence(self, vulnerability_type, evidence, tainted_ranges, sources):
        """
        Scrubs evidence based on the given vulnerability type.

        Args:
        - vulnerability_type (str): The vulnerability type.
        - evidence (dict): The evidence to scrub.
        - tainted_ranges (list): List of tainted ranges.
        - sources (list): List of sources.

        Returns:
        - dict: The scrubbed evidence.
        """
        if asm_config._iast_redaction_enabled:
            sensitive_analyzer = self._sensitive_analyzers.get(vulnerability_type)
            if sensitive_analyzer:
                if not evidence.value:
                    log.debug("No evidence value found in evidence %s", evidence)
                    return None
                # Pass query string pattern for synchronization with span-level redaction
                sensitive_ranges = sensitive_analyzer(
                    evidence, self._name_pattern, self._value_pattern, self._query_string_pattern
                )
                return self.to_redacted_json(evidence.value, sensitive_ranges, tainted_ranges, sources)
        return None

    @staticmethod
    def _normalize_sensitive_ranges(ranges, max_end: int) -> list[_Span]:
        non_empty: list[_Span] = []
        empty_positions: set[int] = set()
        for raw in ranges or ():
            start, end = raw["start"], raw["end"]
            if start > end or end < 0 or start > max_end:
                continue
            if start == end:
                if 0 <= start < max_end:
                    empty_positions.add(start)
            else:
                clipped_start = max(0, start)
                clipped_end = min(max_end, end)
                if clipped_start < clipped_end:
                    non_empty.append(_Span(clipped_start, clipped_end))

        non_empty.sort()
        merged: list[_Span] = []
        for span in non_empty:
            if merged and span.start <= merged[-1].end:
                if span.end > merged[-1].end:
                    merged[-1] = _Span(merged[-1].start, span.end)
            else:
                merged.append(span)

        if empty_positions:
            merged_ends = [span.end for span in merged]
            surviving = []
            for pos in empty_positions:
                idx = bisect_left(merged_ends, pos)
                if idx == len(merged) or pos < merged[idx].start:
                    surviving.append(_Span(pos, pos))
            if surviving:
                return sorted(merged + surviving)
        return merged

    @staticmethod
    def _has_nonempty_sensitive_overlap(seg_start: int, seg_end: int, marks: list[_Span], mark_ends: list[int]) -> bool:
        idx = bisect_right(mark_ends, seg_start)
        while idx < len(marks) and marks[idx].start < seg_end:
            if marks[idx].start < marks[idx].end:
                return True
            idx += 1
        return False

    @staticmethod
    def _sensitive_slices_in(seg_start: int, seg_end: int, marks: list[_Span], mark_ends: list[int]) -> list[_Span]:
        idx = bisect_left(mark_ends, seg_start)
        slices: list[_Span] = []
        while idx < len(marks) and marks[idx].start < seg_end:
            mark = marks[idx]
            if mark.start == mark.end:
                slices.append(mark)
            elif mark.end > seg_start:
                slices.append(_Span(max(mark.start, seg_start), min(mark.end, seg_end)))
            idx += 1
        return slices

    @staticmethod
    def _redacted_pattern_for_chunk(chunk, source):
        idx = source.value.find(chunk) if isinstance(source.value, str) else -1
        if idx > -1 and source.pattern and idx + len(chunk) <= len(source.pattern):
            return source.pattern[idx : idx + len(chunk)]
        return "*" * len(chunk)

    @staticmethod
    def _source_contains_fragment(source_value, fragment):
        if not fragment or source_value is None:
            return False
        if isinstance(source_value, str):
            if isinstance(fragment, str):
                return fragment in source_value
            if isinstance(fragment, bytes):
                try:
                    return fragment.decode("utf-8") in source_value
                except UnicodeDecodeError:
                    return True
            return True
        if isinstance(source_value, bytes):
            if isinstance(fragment, bytes):
                return fragment in source_value
            if isinstance(fragment, str):
                try:
                    return fragment.encode("utf-8") in source_value
                except UnicodeEncodeError:
                    return True
            return True
        return True

    def _classify_source(
        self,
        tr_source: Any,
        source_index: int,
        sources: Sequence[Any],
        canonical_sensitive: dict[int, bool],
    ) -> tuple[_TaintKind, int, Any, Any]:
        if not (0 <= source_index < len(sources)):
            # Unresolved tainted ranges fail closed and cannot be shadowed by ordinary taints.
            return _TaintKind.UNRESOLVED, -1, None, getattr(tr_source, "value", None)

        source = sources[source_index]
        is_sensitive = canonical_sensitive.get(source_index)
        if is_sensitive is None:
            is_sensitive = self.is_sensible_source(source)
            canonical_sensitive[source_index] = is_sensitive

        if source.value is None:
            range_value = getattr(tr_source, "value", None)
            if is_sensitive or self.is_sensible_source(tr_source):
                return _TaintKind.SENSITIVE, source_index, source, range_value
            if range_value is None:
                # Cleared canonical source without a range value cannot be verified safe; fail closed.
                return _TaintKind.UNRESOLVED, -1, None, None
            return _TaintKind.ORDINARY, source_index, source, None

        if is_sensitive:
            return _TaintKind.SENSITIVE, source_index, source, source.value
        return _TaintKind.ORDINARY, source_index, source, None

    def _classify_tainted_ranges(self, tainted_ranges, sources, length: int) -> list[_TaintedSpan]:
        if not tainted_ranges:
            return []

        spans: list[_TaintedSpan] = []
        # Keep the range source object alive alongside its cached index so its id cannot be reused mid-loop.
        source_index_cache: dict[int, tuple[Any, int]] = {}
        canonical_sensitive: dict[int, bool] = {}

        for order, raw in enumerate(tainted_ranges):
            start, end = raw["start"], raw["end"]
            if start >= end or end <= 0 or start >= length:
                continue

            clipped_start = max(0, start)
            clipped_end = min(length, end)
            tr_source = raw["source"]

            tr_source_id = id(tr_source)
            cached = source_index_cache.get(tr_source_id)
            if cached is not None:
                source_index = cached[1]
            else:
                source_index = _get_source_index(sources, tr_source)
                source_index_cache[tr_source_id] = (tr_source, source_index)

            kind, resolved_index, resolved_source, protected_value = self._classify_source(
                tr_source, source_index, sources, canonical_sensitive
            )
            spans.append(
                _TaintedSpan(clipped_start, clipped_end, kind, order, resolved_index, resolved_source, protected_value)
            )

        spans.sort(key=_SPAN_SORT_KEY)
        return spans

    @staticmethod
    def _group_overlapping_spans(spans: list[_TaintedSpan]) -> list[list[_TaintedSpan]]:
        groups: list[list[_TaintedSpan]] = []
        group_end = -1
        for span in spans:
            if groups and span.start < group_end:
                groups[-1].append(span)
                if span.end > group_end:
                    group_end = span.end
            else:
                groups.append([span])
                group_end = span.end
        return groups

    @classmethod
    def _ordinary_overlaps_protected_content(
        cls,
        evidence_value: str,
        ordinary: _TaintedSpan,
        protected_spans: list[_TaintedSpan],
    ) -> bool:
        for protected in protected_spans:
            if protected.start >= ordinary.end:
                break
            ov_start = max(ordinary.start, protected.start)
            ov_end = min(ordinary.end, protected.end)
            if ov_start < ov_end and (
                cls._source_contains_fragment(ordinary.source.value, evidence_value[ov_start:ov_end])
                or cls._source_contains_fragment(ordinary.source.value, protected.protected_value)
            ):
                return True
        return False

    def _record_redacted_sources(
        self,
        evidence_value: str,
        overlap_groups: list[list[_TaintedSpan]],
        sensitive_marks: list[_Span],
        sensitive_ends: list[int],
    ) -> list[int]:
        redacted_sources: list[int] = []
        redacted_set: set[int] = set()

        def redact(span: _TaintedSpan) -> None:
            redacted_set.add(span.source_index)
            redacted_sources.append(span.source_index)
            if not span.source.redacted:
                span.source.pattern = get_redacted_source(len(span.source.value)) if span.source.value else ""
                span.source.redacted = True

        for group in overlap_groups:
            protected_in_group = (
                [span for span in group if span.kind is not _TaintKind.ORDINARY] if len(group) > 1 else []
            )
            for span in group:
                if span.source_index == -1 or span.source_index in redacted_set:
                    continue
                if (
                    span.kind is _TaintKind.SENSITIVE
                    or self._has_nonempty_sensitive_overlap(span.start, span.end, sensitive_marks, sensitive_ends)
                    or (
                        protected_in_group
                        and self._ordinary_overlaps_protected_content(evidence_value, span, protected_in_group)
                    )
                ):
                    redact(span)

        return redacted_sources

    @staticmethod
    def _resolve_overlap_group(group: list[_TaintedSpan]) -> list[_TaintedSpan]:
        boundaries = sorted({pt for span in group for pt in (span.start, span.end)})
        segments: list[_TaintedSpan] = []
        cur_start = cur_end = 0
        cur_winner: Any = None

        for seg_start, seg_end in zip(boundaries, boundaries[1:]):
            covering = [span for span in group if span.start <= seg_start < span.end]
            if not covering:
                continue
            winner = min(covering, key=_SPAN_WINNER_KEY)
            if (
                cur_winner is not None
                and cur_end == seg_start
                and cur_winner.kind is winner.kind
                and cur_winner.source_index == winner.source_index
            ):
                cur_end = seg_end
            else:
                if cur_winner is not None:
                    segments.append(cur_winner._replace(start=cur_start, end=cur_end))
                cur_start, cur_end, cur_winner = seg_start, seg_end, winner

        if cur_winner is not None:
            segments.append(cur_winner._replace(start=cur_start, end=cur_end))
        return segments

    def _emit_untainted_segment(
        self,
        value_parts: list[dict[str, Any]],
        evidence_value: str,
        seg_start: int,
        seg_end: int,
        slices: list[_Span],
    ) -> None:
        pos = seg_start
        for s_start, s_end in slices:
            if s_start > pos:
                self.write_value_part(value_parts, evidence_value[pos:s_start])
            value_parts.append({"redacted": True})
            pos = s_end
        if pos < seg_end:
            self.write_value_part(value_parts, evidence_value[pos:seg_end])

    def _emit_ordinary_segment(
        self,
        value_parts: list[dict[str, Any]],
        evidence_value: str,
        seg: _TaintedSpan,
        slices: list[_Span],
    ) -> None:
        pos = seg.start
        for s_start, s_end in slices:
            if s_start > pos:
                value_parts.append({"value": evidence_value[pos:s_start], "source": seg.source_index})
            if s_start == s_end:
                value_parts.append({"redacted": True})
            else:
                pattern = self._redacted_pattern_for_chunk(evidence_value[s_start:s_end], seg.source)
                value_parts.append({"redacted": True, "source": seg.source_index, "pattern": pattern})
            pos = s_end
        if pos < seg.end:
            value_parts.append({"value": evidence_value[pos : seg.end], "source": seg.source_index})

    def _render_value_parts(
        self,
        evidence_value: str,
        display_segments: list[_TaintedSpan],
        sensitive_marks: list[_Span],
        sensitive_ends: list[int],
    ) -> list[dict[str, Any]]:
        value_parts: list[dict[str, Any]] = []
        cursor = 0

        for seg in display_segments:
            if seg.start > cursor:
                gap_slices = self._sensitive_slices_in(cursor, seg.start, sensitive_marks, sensitive_ends)
                self._emit_untainted_segment(value_parts, evidence_value, cursor, seg.start, gap_slices)

            if seg.kind is _TaintKind.UNRESOLVED:
                value_parts.append({"redacted": True})
            elif seg.kind is _TaintKind.SENSITIVE:
                pattern = self._redacted_pattern_for_chunk(evidence_value[seg.start : seg.end], seg.source)
                value_parts.append({"redacted": True, "source": seg.source_index, "pattern": pattern})
            else:
                tainted_slices = self._sensitive_slices_in(seg.start, seg.end, sensitive_marks, sensitive_ends)
                self._emit_ordinary_segment(value_parts, evidence_value, seg, tainted_slices)

            cursor = seg.end

        length = len(evidence_value)
        if cursor < length:
            tail_slices = self._sensitive_slices_in(cursor, length, sensitive_marks, sensitive_ends)
            self._emit_untainted_segment(value_parts, evidence_value, cursor, length, tail_slices)

        return value_parts

    def to_redacted_json(self, evidence_value, sensitive, tainted_ranges, sources):
        """
        Converts evidence value to redacted JSON format.

        Args:
        - evidence_value (str): The evidence value.
        - sensitive (list): List of sensitive ranges.
        - tainted_ranges (list): List of tainted ranges.
        - sources (list): List of sources.

        Returns:
        - dict: The redacted JSON.
        """
        length = len(evidence_value)
        sensitive_marks = self._normalize_sensitive_ranges(sensitive, length)
        sensitive_ends = [mark.end for mark in sensitive_marks]

        tainted_spans = self._classify_tainted_ranges(tainted_ranges, sources, length)
        overlap_groups = self._group_overlapping_spans(tainted_spans)

        redacted_sources = self._record_redacted_sources(
            evidence_value, overlap_groups, sensitive_marks, sensitive_ends
        )
        display_segments = []
        for group in overlap_groups:
            if len(group) == 1:
                display_segments.append(group[0])
            else:
                display_segments.extend(self._resolve_overlap_group(group))

        value_parts = self._render_value_parts(evidence_value, display_segments, sensitive_marks, sensitive_ends)
        return {"redacted_value_parts": value_parts, "redacted_sources": redacted_sources}

    def write_value_part(self, value_parts, value):
        if value:
            if len(value) < VALUE_MAX_LENGHT:
                value_parts.append({"value": value})
            else:
                value_parts.append({"redacted": True})

    def set_redaction_patterns(self, redaction_name_pattern=None, redaction_value_pattern=None):
        if redaction_name_pattern:
            try:
                self._name_pattern = re.compile(redaction_name_pattern, re.IGNORECASE | re.MULTILINE)
            except re.error:
                log.warning("Redaction name pattern is not valid")

        if redaction_value_pattern:
            try:
                self._value_pattern = re.compile(redaction_value_pattern, re.IGNORECASE | re.MULTILINE)
            except re.error:
                log.warning("Redaction value pattern is not valid")


sensitive_handler = SensitiveHandler()
