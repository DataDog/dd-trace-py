import re
import string
from typing import Callable
from typing import NamedTuple
from typing import Optional
from typing import Sequence
from typing import TypedDict
from typing import Union

from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings._config import config
from ddtrace.internal.settings.asm import config as asm_config

from .._report_types import Evidence
from .._report_types import EvidenceRange
from .._report_types import EvidenceValuePart
from .._report_types import Source
from .._taint_tracking import OriginType
from .._taint_tracking import Source as NativeSource
from .._utils import _SourceIndex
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
VALUE_MAX_LENGTH = 45

# Priority order for overlapping tainted ranges (lower wins).
_PRIO_SENSITIVE = 0
_PRIO_UNRESOLVED = 1
_PRIO_ORDINARY = 2

# Run kinds produced by the coordinate sweep.
_KIND_MARKER = "marker"
_KIND_UNTAINTED_REDACTED = "untainted_redacted"
_KIND_UNTAINTED_PLAIN = "untainted_plain"
_KIND_UNRESOLVED = "unresolved"
_KIND_TAINTED_REDACTED = "tainted_redacted"
_KIND_TAINTED_PLAIN = "tainted_plain"


class _ScrubbedEvidence(TypedDict):
    redacted_value_parts: list[EvidenceValuePart]
    redacted_sources: list[int]


_SensitiveAnalyzer = Callable[
    [Evidence, re.Pattern[str], re.Pattern[str], Optional[re.Pattern[bytes]]], list[dict[str, int]]
]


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


def get_redacted_source(length: int) -> str:
    full_repeats = length // LEN_SOURCE_BUFFER
    remainder = length % LEN_SOURCE_BUFFER
    result = REDACTED_SOURCE_BUFFER * full_repeats + REDACTED_SOURCE_BUFFER[:remainder]
    return result


def _normalize_sensitive(
    ranges: Optional[Sequence[dict[str, int]]], max_end: int
) -> tuple[list[tuple[int, int]], set[int]]:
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
    merged: list[tuple[int, int]] = []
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

    def __init__(self) -> None:
        self._name_pattern = re.compile(asm_config._iast_redaction_name_pattern, re.IGNORECASE | re.MULTILINE)
        self._value_pattern = re.compile(asm_config._iast_redaction_value_pattern, re.IGNORECASE | re.MULTILINE)
        # Query string obfuscation pattern for synchronization with span-level redaction
        self._query_string_pattern = config._obfuscation_query_string_pattern

        self._sensitive_analyzers: dict[str, _SensitiveAnalyzer] = {
            VULN_CMDI: command_injection_sensitive_analyzer,
            VULN_SQL_INJECTION: sql_sensitive_analyzer,
            VULN_SSRF: url_sensitive_analyzer,
            VULN_UNVALIDATED_REDIRECT: url_sensitive_analyzer,
            VULN_HEADER_INJECTION: header_injection_sensitive_analyzer,
            VULN_XSS: default_sensitive_analyzer,
            VULN_CODE_INJECTION: default_sensitive_analyzer,
            VULN_UNTRUSTED_SERIALIZATION: default_sensitive_analyzer,
        }

    def is_sensible_name(self, name: str) -> bool:
        """
        Checks if a name is sensible based on the name pattern.

        Args:
        - name (str): The name to check.

        Returns:
        - bool: True if the name is sensible, False otherwise.
        """
        return bool(self._name_pattern.search(name))

    def is_sensible_value(self, value: str) -> bool:
        """
        Checks if a value is sensible based on the value pattern.

        Args:
        - value (str): The value to check.

        Returns:
        - bool: True if the value is sensible, False otherwise.
        """
        return len(value) > MAX_REDACTION_VALUE_LENGTH or bool(self._value_pattern.search(value))

    def is_query_string_source(self, source: Optional[Union[Source, NativeSource]]) -> bool:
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

    def is_sensible_source(self, source: Optional[Union[Source, NativeSource]]) -> bool:
        """
        Checks if a source is sensible.

        Args:
        - source: The source to check.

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
                # Both source types expose text, while the span-level pattern matches bytes.
                value_bytes = source.value.encode("utf-8")
                if self._query_string_pattern.search(value_bytes):
                    return True
            except Exception:
                log.debug("Error checking query string pattern against source", exc_info=True)

        # Standard IAST redaction patterns
        return self.is_sensible_value(source.value)

    def scrub_evidence(
        self,
        vulnerability_type: str,
        evidence: Evidence,
        tainted_ranges: Sequence[EvidenceRange],
        sources: Sequence[Source],
    ) -> Optional[_ScrubbedEvidence]:
        """Scrub evidence using the analyzer for the given vulnerability type."""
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
    def _redact_source(source: Source, source_index: int, redacted: set[int]) -> None:
        redacted.add(source_index)
        if not source.redacted:
            if source.value is not None:
                source.pattern = get_redacted_source(len(source.value))
            source.redacted = True

    @staticmethod
    def _pattern_for(chunk: str, source: Source) -> str:
        if isinstance(source.value, str) and source.pattern:
            idx = source.value.find(chunk)
            if idx > -1 and idx + len(chunk) <= len(source.pattern):
                return source.pattern[idx : idx + len(chunk)]
        return "*" * len(chunk)

    def to_redacted_json(
        self,
        evidence_value: str,
        sensitive: Optional[Sequence[dict[str, int]]],
        tainted_ranges: Optional[Sequence[EvidenceRange]],
        sources: Sequence[Source],
    ) -> _ScrubbedEvidence:
        """Convert evidence_value into redacted valueParts and redacted source indices."""
        n = len(evidence_value)
        sens, empty_at = _normalize_sensitive(sensitive, n)

        source_index_lookup = _SourceIndex(sources)

        # Resolve and classify every tainted range's source (including zero-length/clipped ranges),
        # caching is_sensible_source per canonical index.
        sensible_by_idx: dict[int, bool] = {}
        redacted: set[int] = set()
        tainted = []
        for order, r in enumerate(tainted_ranges or ()):
            src = r["source"]
            source_index = source_index_lookup.find(src)

            if 0 <= source_index < len(sources):
                is_sens = sensible_by_idx.get(source_index)
                if is_sens is None:
                    is_sens = self.is_sensible_source(sources[source_index])
                    sensible_by_idx[source_index] = is_sens
                if sources[source_index].value is None and not is_sens and self.is_sensible_source(src):
                    is_sens = True
                if is_sens:
                    self._redact_source(sources[source_index], source_index, redacted)
                prio = _PRIO_SENSITIVE if is_sens else _PRIO_ORDINARY
            else:
                source_index, prio = -1, _PRIO_UNRESOLVED

            a, b = max(0, r["start"]), min(n, r["end"])
            if a < b:
                tainted.append(_TaintedSpan(a, b, prio, order, source_index))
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
                runs.append(_SweepRun(a, a, _KIND_MARKER, None, None))

            src_idx: Optional[int]
            owner: Optional[int]
            if winner is None:
                kind = _KIND_UNTAINTED_REDACTED if in_sens else _KIND_UNTAINTED_PLAIN
                src_idx, owner = None, None
            else:
                # Mark every covering source whenever the slice is masked (analyzer hit or sensitive/unresolved winner).
                if in_sens or winner.priority != _PRIO_ORDINARY:
                    for span in active:
                        if span.source_index != -1:
                            self._redact_source(sources[span.source_index], span.source_index, redacted)
                src_idx, owner = winner.source_index, winner.order
                if src_idx == -1:
                    kind, owner = _KIND_UNRESOLVED, None
                elif in_sens or winner.priority == _PRIO_SENSITIVE:
                    kind = _KIND_TAINTED_REDACTED
                else:
                    kind = _KIND_TAINTED_PLAIN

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

        value_parts: list[EvidenceValuePart] = []
        for run in runs:
            if run.kind in (_KIND_MARKER, _KIND_UNTAINTED_REDACTED, _KIND_UNRESOLVED):
                value_parts.append({"redacted": True})
            elif run.kind == _KIND_UNTAINTED_PLAIN:
                self.write_value_part(value_parts, evidence_value[run.start : run.end])
            elif run.kind == _KIND_TAINTED_REDACTED and run.source_index is not None:
                chunk = evidence_value[run.start : run.end]
                value_parts.append(
                    {
                        "redacted": True,
                        "source": run.source_index,
                        "pattern": self._pattern_for(chunk, sources[run.source_index]),
                    }
                )
            elif run.kind == _KIND_TAINTED_PLAIN:
                self.write_value_part(value_parts, evidence_value[run.start : run.end], run.source_index)
            else:
                value_parts.append({"redacted": True})

        return {"redacted_value_parts": value_parts, "redacted_sources": sorted(redacted)}

    def write_value_part(
        self, value_parts: list[EvidenceValuePart], value: str, source_index: Optional[int] = None
    ) -> None:
        if value:
            if source_index is not None:
                value_parts.append({"value": value, "source": source_index})
            elif len(value) < VALUE_MAX_LENGTH:
                value_parts.append({"value": value})
            else:
                value_parts.append({"redacted": True})

    def set_redaction_patterns(
        self, redaction_name_pattern: Optional[str] = None, redaction_value_pattern: Optional[str] = None
    ) -> None:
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
