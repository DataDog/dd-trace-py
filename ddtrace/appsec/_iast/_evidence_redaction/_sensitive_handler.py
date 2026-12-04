from bisect import bisect_left
from bisect import bisect_right
import re
import string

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
    def _normalize_sensitive_ranges(ranges, max_end):
        non_empty = []
        empty_positions = set()
        for r in ranges or ():
            start, end = r["start"], r["end"]
            if start > end or end < 0 or start > max_end:
                continue
            if start == end:
                if 0 <= start < max_end:
                    empty_positions.add(start)
            else:
                clipped_start = max(0, start)
                clipped_end = min(max_end, end)
                if clipped_start < clipped_end:
                    non_empty.append((clipped_start, clipped_end))
        non_empty.sort()
        merged = []
        for start, end in non_empty:
            if merged and start <= merged[-1][1]:
                if end > merged[-1][1]:
                    merged[-1] = (merged[-1][0], end)
            else:
                merged.append((start, end))
        empty_markers = []
        m_idx = 0
        for pos in sorted(empty_positions):
            while m_idx < len(merged) and merged[m_idx][1] < pos:
                m_idx += 1
            if m_idx < len(merged) and merged[m_idx][0] <= pos <= merged[m_idx][1]:
                continue
            empty_markers.append(pos)
        return merged, empty_markers

    @staticmethod
    def _has_nonempty_sensitive_overlap(seg_start, seg_end, sensitive, sensitive_ends):
        idx = bisect_right(sensitive_ends, seg_start)
        return idx < len(sensitive) and sensitive[idx][0] < seg_end

    @staticmethod
    def _sensitive_slices(seg_start, seg_end, sensitive, sensitive_ends, empty_markers):
        slices = []
        idx = bisect_right(sensitive_ends, seg_start)
        while idx < len(sensitive) and sensitive[idx][0] < seg_end:
            s, e = sensitive[idx]
            slices.append((max(s, seg_start), min(e, seg_end)))
            idx += 1
        e_idx = bisect_left(empty_markers, seg_start)
        while e_idx < len(empty_markers) and empty_markers[e_idx] < seg_end:
            pos = empty_markers[e_idx]
            slices.append((pos, pos))
            e_idx += 1
        if len(slices) > 1:
            slices.sort()
        return slices

    @staticmethod
    def _mark_source_redacted(source_index, source, redacted_sources):
        if source_index not in redacted_sources:
            redacted_sources.append(source_index)
        if not source.redacted:
            source.pattern = get_redacted_source(len(source.value)) if source.value else ""
            source.redacted = True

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

    def _emit_untainted_segment(self, value_parts, evidence_value, seg_start, seg_end, slices):
        pos = seg_start
        for s_start, s_end in slices:
            if s_start > pos:
                self.write_value_part(value_parts, evidence_value[pos:s_start])
            value_parts.append({"redacted": True})
            pos = s_end
        if pos < seg_end:
            self.write_value_part(value_parts, evidence_value[pos:seg_end])

    def _resolve_tainted_ranges(self, tainted_ranges, sources, length):
        resolved = []
        for order, tr in enumerate(tainted_ranges or ()):
            start, end = tr["start"], tr["end"]
            if start >= end or end <= 0 or start >= length:
                continue
            clipped_start = max(0, start)
            clipped_end = min(length, end)
            tr_source = tr["source"]
            source_index = _get_source_index(sources, tr_source)
            if not (0 <= source_index < len(sources)):
                # Priority 1: unresolved tainted ranges fail closed and cannot be shadowed by ordinary taints.
                resolved.append((clipped_start, clipped_end, 1, order, -1, None, getattr(tr_source, "value", None)))
            else:
                source = sources[source_index]
                # Priority 0: sensitive sources take precedence; priority 2: ordinary tainted sources.
                if source.value is None:
                    if self.is_sensible_source(source) or self.is_sensible_source(tr_source):
                        priority = 0
                        protected_value = getattr(tr_source, "value", None)
                    elif getattr(tr_source, "value", None) is None:
                        # Cleared canonical source without a range value cannot be verified safe; fail closed.
                        resolved.append((clipped_start, clipped_end, 1, order, -1, None, None))
                        continue
                    else:
                        priority = 2
                        protected_value = None
                else:
                    priority = 0 if self.is_sensible_source(source) else 2
                    protected_value = source.value if priority == 0 else None
                resolved.append((clipped_start, clipped_end, priority, order, source_index, source, protected_value))

        resolved.sort(key=lambda item: (item[0], item[2], item[1], item[3]))
        if len(resolved) <= 1 or all(resolved[i - 1][1] <= resolved[i][0] for i in range(1, len(resolved))):
            return [(s, e, p, idx, src) for s, e, p, _, idx, src, _ in resolved], ()

        # Overlapping tainted ranges can occur (for example, decoded byte strings); partition by
        # elementary intervals so sensitive or unresolved ranges are never shadowed by ordinary ones.
        coords = sorted({pt for s, e, *_ in resolved for pt in (s, e)})
        segments = []
        for k in range(len(coords) - 1):
            c_start, c_end = coords[k], coords[k + 1]
            best = None
            for s, e, priority, order, source_index, source, _ in resolved:
                if s <= c_start and c_end <= e:
                    key = (priority, s, order)
                    if best is None or key < best[0]:
                        best = (key, priority, source_index, source)
            if best is None:
                continue
            _, priority, source_index, source = best
            if (
                segments
                and segments[-1][1] == c_start
                and segments[-1][2] == priority
                and segments[-1][3] == source_index
            ):
                prev_s, _, prev_p, prev_idx, prev_src = segments[-1]
                segments[-1] = (prev_s, c_end, prev_p, prev_idx, prev_src)
            else:
                segments.append((c_start, c_end, priority, source_index, source))

        return segments, [(s, e, p, idx, src, pv) for s, e, p, _, idx, src, pv in resolved]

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
        value_parts = []
        redacted_sources = []
        length = len(evidence_value)
        merged_sensitive, empty_markers = self._normalize_sensitive_ranges(sensitive, length)
        sensitive_ends = [e for _, e in merged_sensitive]
        tainted_segments, ranges_to_recheck_for_source_redaction = self._resolve_tainted_ranges(
            tainted_ranges, sources, length
        )

        cursor = 0
        for t_start, t_end, priority, source_index, source in tainted_segments:
            if t_start > cursor:
                gap_slices = self._sensitive_slices(cursor, t_start, merged_sensitive, sensitive_ends, empty_markers)
                self._emit_untainted_segment(value_parts, evidence_value, cursor, t_start, gap_slices)

            if priority == 1:
                value_parts.append({"redacted": True})
            elif priority == 0:
                self._mark_source_redacted(source_index, source, redacted_sources)
                pattern = self._redacted_pattern_for_chunk(evidence_value[t_start:t_end], source)
                value_parts.append({"redacted": True, "source": source_index, "pattern": pattern})
            else:
                tainted_slices = self._sensitive_slices(t_start, t_end, merged_sensitive, sensitive_ends, empty_markers)
                if any(s_start < s_end for s_start, s_end in tainted_slices):
                    self._mark_source_redacted(source_index, source, redacted_sources)
                pos = t_start
                for s_start, s_end in tainted_slices:
                    if s_start > pos:
                        value_parts.append({"value": evidence_value[pos:s_start], "source": source_index})
                    if s_start == s_end:
                        value_parts.append({"redacted": True})
                    else:
                        pattern = self._redacted_pattern_for_chunk(evidence_value[s_start:s_end], source)
                        value_parts.append({"redacted": True, "source": source_index, "pattern": pattern})
                    pos = s_end
                if pos < t_end:
                    value_parts.append({"value": evidence_value[pos:t_end], "source": source_index})

            cursor = t_end

        if ranges_to_recheck_for_source_redaction:
            protected_ranges = [
                (p_start, p_end, p_value)
                for p_start, p_end, p_priority, _, _, p_value in ranges_to_recheck_for_source_redaction
                if p_priority in (0, 1)
            ]
            for s_start, s_end, priority, source_index, source, _ in ranges_to_recheck_for_source_redaction:
                if source_index == -1 or source_index in redacted_sources:
                    continue
                if priority == 0 or self._has_nonempty_sensitive_overlap(
                    s_start, s_end, merged_sensitive, sensitive_ends
                ):
                    self._mark_source_redacted(source_index, source, redacted_sources)
                elif protected_ranges:
                    for p_start, p_end, p_value in protected_ranges:
                        ov_start = max(s_start, p_start)
                        ov_end = min(s_end, p_end)
                        if ov_start < ov_end and (
                            self._source_contains_fragment(source.value, evidence_value[ov_start:ov_end])
                            or self._source_contains_fragment(source.value, p_value)
                        ):
                            self._mark_source_redacted(source_index, source, redacted_sources)
                            break

        tail_slices = self._sensitive_slices(cursor, length, merged_sensitive, sensitive_ends, empty_markers)
        self._emit_untainted_segment(value_parts, evidence_value, cursor, length, tail_slices)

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
