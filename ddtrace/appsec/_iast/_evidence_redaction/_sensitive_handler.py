import re
import string
from typing import NamedTuple
from typing import Optional

from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings._config import config
from ddtrace.internal.settings.asm import config as asm_config

from .._taint_tracking import OriginType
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

# Priority order for overlapping tainted ranges (lower wins).
_PRIO_SENSITIVE = 0
_PRIO_UNRESOLVED = 1
_PRIO_ORDINARY = 2


class _TaintedSpan(NamedTuple):
    start: int
    end: int
    priority: int
    order: int
    source_index: int


class _SweepRun(NamedTuple):
    start: int
    end: int
    kind: str
    source_index: Optional[int]
    owner_order: Optional[int]


def get_redacted_source(length):
    full_repeats = length // LEN_SOURCE_BUFFER
    remainder = length % LEN_SOURCE_BUFFER
    result = REDACTED_SOURCE_BUFFER * full_repeats + REDACTED_SOURCE_BUFFER[:remainder]
    return result


def _normalize_sensitive(ranges, max_end):
    """Clip and merge analyzer-sensitive intervals, and collect standalone empty markers."""
    non_empty = []
    empty_at = set()
    for r in ranges or ():
        start, end = r["start"], r["end"]
        if start > end or end < 0 or start > max_end:
            continue
        if start == end:
            if 0 <= start < max_end:
                empty_at.add(start)
        else:
            a, b = max(0, start), min(max_end, end)
            if a < b:
                non_empty.append((a, b))

    non_empty.sort()
    merged = []
    for a, b in non_empty:
        if merged and a <= merged[-1][1]:
            if b > merged[-1][1]:
                merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))

    if empty_at and merged:
        filtered = set()
        mi = 0
        for p in sorted(empty_at):
            while mi < len(merged) and merged[mi][1] <= p:
                mi += 1
            if mi >= len(merged) or p < merged[mi][0]:
                filtered.add(p)
        empty_at = filtered
    return merged, empty_at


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
        return len(value) > MAX_REDACTION_VALUE_LENGTH or bool(self._value_pattern.search(value))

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
    def _redact_source(source, source_index, redacted):
        redacted.add(source_index)
        if not source.redacted:
            if source.value is not None:
                source.pattern = get_redacted_source(len(source.value))
            source.redacted = True

    @staticmethod
    def _pattern_for(chunk, source):
        if isinstance(source.value, str) and source.pattern:
            idx = source.value.find(chunk)
            if idx > -1 and idx + len(chunk) <= len(source.pattern):
                return source.pattern[idx : idx + len(chunk)]
        return "*" * len(chunk)

    def to_redacted_json(self, evidence_value, sensitive, tainted_ranges, sources):
        """Convert evidence_value into redacted valueParts and redacted source indices."""
        n = len(evidence_value)
        sens, empty_at = _normalize_sensitive(sensitive, n)

        # Index canonical sources once (O(1) lookup, preferring exact (origin, name, value) match).
        by_exact = {}
        by_origin_name = {}
        for idx, src in enumerate(sources):
            by_exact.setdefault((src.origin, src.name, src.value), idx)
            by_origin_name.setdefault((src.origin, src.name), idx)

        # Resolve and classify every tainted range's source (including zero-length/clipped ranges),
        # caching is_sensible_source per canonical index.
        sensible_by_idx = {}
        redacted = set()
        tainted = []
        for order, r in enumerate(tainted_ranges or ()):
            src = r["source"]
            src_idx = by_exact.get((src.origin, src.name, src.value), -1)
            if src_idx == -1:
                candidate = by_origin_name.get((src.origin, src.name), -1)
                if candidate != -1 and (src.value is None or sources[candidate].value is None):
                    src_idx = candidate

            if 0 <= src_idx < len(sources):
                is_sens = sensible_by_idx.get(src_idx)
                if is_sens is None:
                    is_sens = self.is_sensible_source(sources[src_idx])
                    sensible_by_idx[src_idx] = is_sens
                if sources[src_idx].value is None and not is_sens and self.is_sensible_source(src):
                    is_sens = True
                if is_sens:
                    self._redact_source(sources[src_idx], src_idx, redacted)
                prio = _PRIO_SENSITIVE if is_sens else _PRIO_ORDINARY
            else:
                src_idx, prio = -1, _PRIO_UNRESOLVED

            a, b = max(0, r["start"]), min(n, r["end"])
            if a < b:
                tainted.append(_TaintedSpan(a, b, prio, order, src_idx))
        tainted.sort()

        # Collect every boundary where a range starts or ends; between consecutive cuts the active set is fixed.
        cuts = sorted(
            {0, n}
            | empty_at
            | {p for a, b in sens for p in (a, b)}
            | {p for span in tainted for p in (span.start, span.end)}
        )

        # One left-to-right pass producing coalesced runs.
        runs = []
        active = []
        ti = si = 0
        for a, b in zip(cuts, cuts[1:]):
            while si < len(sens) and sens[si][1] <= a:
                si += 1
            while ti < len(tainted) and tainted[ti].start == a:
                active.append(tainted[ti])
                ti += 1
            active = [span for span in active if span.end > a]

            in_sens = si < len(sens) and sens[si][0] <= a
            winner = min(active, key=lambda span: (span.priority, span.start, span.order)) if active else None

            if a in empty_at and (winner is None or winner.priority == _PRIO_ORDINARY):
                runs.append(_SweepRun(a, a, "marker", None, None))

            if winner is None:
                kind = "untainted_redacted" if in_sens else "untainted_plain"
                src_idx, owner = None, None
            else:
                # Mark every covering source whenever the slice is masked (analyzer hit or sensitive/unresolved winner).
                if in_sens or winner.priority != _PRIO_ORDINARY:
                    for span in active:
                        if span.source_index != -1:
                            self._redact_source(sources[span.source_index], span.source_index, redacted)
                src_idx, owner = winner.source_index, winner.order
                if src_idx == -1:
                    kind, owner = "unresolved", None
                elif in_sens or winner.priority == _PRIO_SENSITIVE:
                    kind = "tainted_redacted"
                else:
                    kind = "tainted_plain"

            last = runs[-1] if runs else None
            if (
                last is not None
                and last.end == a
                and last.kind == kind
                and last.source_index == src_idx
                and last.owner_order == owner
            ):
                runs[-1] = _SweepRun(last.start, b, kind, src_idx, owner)
            else:
                runs.append(_SweepRun(a, b, kind, src_idx, owner))

        value_parts = []
        for run in runs:
            if run.kind in ("marker", "untainted_redacted", "unresolved"):
                value_parts.append({"redacted": True})
            elif run.kind == "untainted_plain":
                self.write_value_part(value_parts, evidence_value[run.start : run.end])
            elif run.kind == "tainted_redacted":
                chunk = evidence_value[run.start : run.end]
                value_parts.append(
                    {
                        "redacted": True,
                        "source": run.source_index,
                        "pattern": self._pattern_for(chunk, sources[run.source_index]),
                    }
                )
            else:
                self.write_value_part(value_parts, evidence_value[run.start : run.end], run.source_index)

        return {"redacted_value_parts": value_parts, "redacted_sources": sorted(redacted)}

    def write_value_part(self, value_parts, value, source_index=None):
        if value:
            if source_index is not None:
                value_parts.append({"value": value, "source": source_index})
            elif len(value) < VALUE_MAX_LENGHT:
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
