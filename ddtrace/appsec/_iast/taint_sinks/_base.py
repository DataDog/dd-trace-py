from typing import Optional
from typing import Union

from ddtrace.appsec._iast._taint_tracking import OriginType
from ddtrace.appsec._iast._taint_tracking import VulnerabilityType
from ddtrace.appsec._iast._taint_tracking import get_ranges
from ddtrace.appsec._iast.sampling.vulnerability_detection import rollback_quota
from ddtrace.appsec._iast.sampling.vulnerability_detection import should_process_vulnerability
from ddtrace.internal import span_bus
from ddtrace.internal.logger import get_logger
from ddtrace.internal.security._deduplications import deduplication
from ddtrace.internal.security._patch_utils import get_caller_frame_info
from ddtrace.internal.security._trace_utils import _asm_manual_keep
from ddtrace.internal.settings.asm import config as asm_config

from .._constants import IAST
from .._constants import IAST_SPAN_TAGS
from .._iast_env import _get_iast_env
from .._iast_request_context import get_iast_reporter
from .._iast_request_context import set_iast_reporter
from .._report_types import Evidence
from .._span_metrics import increment_iast_span_metric
from ..reporter import IastSpanReporter
from ..reporter import Location
from ..reporter import Vulnerability


log = get_logger(__name__)

TEXT_TYPES = Union[str, bytes, bytearray]


class taint_sink_deduplication(deduplication[bool]):
    def _check_deduplication(self) -> bool:
        return bool(asm_config._iast_deduplication_enabled)

    def _extract(self, args: tuple[object, ...]) -> tuple[object, ...]:
        # Skip the class and vulnerability type to preserve the existing deduplication key.
        return args[2:]


class VulnerabilityBase:
    vulnerability_type = ""
    secure_mark: Optional[VulnerabilityType] = None

    @staticmethod
    def has_quota() -> bool:
        if context := _get_iast_env():
            max_vulnerabilities: int = asm_config._iast_max_vulnerabilities_per_requests
            return context.vulnerability_budget < max_vulnerabilities
        return False

    @classmethod
    @taint_sink_deduplication
    def _prepare_report(
        cls,
        vulnerability_type: str,
        evidence: Evidence,
        file_name: Optional[str],
        line_number: Optional[int],
        function_name: Optional[str] = None,
        class_name: Optional[str] = None,
        *args: object,
        **kwargs: object,
    ) -> bool:
        if line_number is not None and (line_number == 0 or line_number < -1):
            line_number = -1

        report = get_iast_reporter()
        span_id = 0
        environment = _get_iast_env()
        span = environment.span if environment is not None else span_bus.get_root_span()
        if span:
            span_id = span.span_id
            # Mark the span as kept to avoid being dropped by the agent.
            #
            # It is important to do it as soon as the vulnerability is reported
            # to ensure that any downstream propagation performed has the new priority.
            _asm_manual_keep(span)

        vulnerability = Vulnerability(
            type=vulnerability_type,
            evidence=evidence,
            location=Location(
                path=file_name, line=line_number, spanId=span_id, method=function_name, class_name=class_name
            ),
        )
        if report:
            report._append_vulnerability(vulnerability)
        else:
            report = IastSpanReporter(
                vulnerabilities={vulnerability},
                report_span=span,
                stacks=environment.stacks if environment is not None else None,
            )
        report.add_ranges_to_evidence_and_extract_sources(vulnerability)

        set_iast_reporter(report)

        return True

    @classmethod
    def _create_evidence_and_report(
        cls,
        vulnerability_type: str,
        evidence_value: object = None,
        dialect: Optional[str] = None,
        file_name: Optional[str] = None,
        line_number: Optional[int] = None,
        function_name: Optional[str] = None,
        class_name: Optional[str] = None,
        *args: object,
        **kwargs: object,
    ) -> bool:
        # Some instrumented callers can still provide unexpected runtime values.
        if isinstance(evidence_value, IAST.TEXT_TYPES):
            if isinstance(evidence_value, (bytes, bytearray)):
                evidence_value = evidence_value.decode("utf-8", "ignore")
            evidence = Evidence(value=evidence_value, dialect=dialect)
        else:
            if evidence_value is not None:
                log.debug("Unexpected evidence_value type: %s", type(evidence_value))
            evidence = Evidence(value="", dialect=dialect)
        return cls._prepare_report(
            vulnerability_type, evidence, file_name, line_number, function_name, class_name, *args, **kwargs
        )

    @classmethod
    def report(cls, evidence_value: Optional[TEXT_TYPES] = None, dialect: Optional[str] = None) -> bool:
        """Build a IastSpanReporter instance to report it in the `AppSecIastSpanProcessor` as a string JSON"""
        result = False
        if should_process_vulnerability(cls.vulnerability_type):
            file_name = line_number = function_name = class_name = None

            if not getattr(cls, "skip_location", False):
                file_name, line_number, function_name, class_name = get_caller_frame_info()
                if file_name is None:
                    rollback_quota(cls.vulnerability_type)
                    return result
            # Evidence is a string in weak cipher, weak hash and weak randomness
            result = cls._create_evidence_and_report(
                cls.vulnerability_type, evidence_value, dialect, file_name, line_number, function_name, class_name
            )
            # Restore the quota when deduplication prevents reporting a vulnerability.
            if not result:
                rollback_quota(cls.vulnerability_type)
        return result

    @classmethod
    def is_tainted_pyobject(cls, string_to_check: TEXT_TYPES, origins_to_exclude: set[OriginType] = set()) -> bool:
        """Check if a string contains tainted ranges that are not marked as secure and don't come exclusively
        from excluded origins.

        A string is considered tainted when:
        1. It has one or more taint ranges (indicating user-controlled data)
        2. At least one of these ranges is NOT marked as secure with the current vulnerability type's secure mark
           (cls.secure_mark)
        3. If origins_to_exclude is provided, at least one of the unsecured ranges must have an origin NOT in the
           excluded list. If origins_to_exclude is empty, only conditions 1 and 2 are checked.

        Example:
        - origins_to_exclude=[COOKIE]
        - String has ranges from: [COOKIE, PARAMETER]
        - Result: Tainted (because PARAMETER origin is not excluded)

        - origins_to_exclude=[COOKIE]
        - String has ranges from: [COOKIE, COOKIE]
        - Result: Not tainted (because all ranges are from excluded origins)

        Args:
            string_to_check (Text): The string to check for taint ranges and secure marks
            origins_to_exclude (list): List of origins to exclude from taint consideration

        Returns:
            bool: True if any range lacks the secure mark AND has a non-excluded origin, False otherwise
        """
        if len(ranges := get_ranges(string_to_check)) == 0:
            return False
        secure_mark = cls.secure_mark
        has_unsecured_range = False
        for taint_range in ranges:
            if secure_mark is not None and taint_range.has_secure_mark(secure_mark):
                continue
            if not origins_to_exclude or taint_range.source.origin not in origins_to_exclude:
                return True
            has_unsecured_range = True

        # Origin filtering alone should not count as suppression by secure marks.
        if not has_unsecured_range:
            increment_iast_span_metric(IAST_SPAN_TAGS.TELEMETRY_SUPPRESSED_VULNERABILITY, cls.vulnerability_type)
        return False
