from typing import Any

from ddtrace.appsec._iast._constants import IAST
from ddtrace.appsec._iast._constants import IAST_SPAN_TAGS
from ddtrace.appsec._iast._iast_request_context_base import is_iast_request_enabled
from ddtrace.appsec._iast._logs import iast_error
from ddtrace.appsec._iast._metrics import _set_metric_iast_executed_sink
from ddtrace.appsec._iast._metrics import _set_metric_iast_instrumented_sink
from ddtrace.appsec._iast._span_metrics import increment_iast_span_metric
from ddtrace.appsec._iast._taint_tracking import VulnerabilityType
from ddtrace.appsec._iast.constants import VULN_PATH_TRAVERSAL
from ddtrace.appsec._iast.taint_sinks._base import VulnerabilityBase
from ddtrace.internal.logger import get_logger


log = get_logger(__name__)


class PathTraversal(VulnerabilityBase):
    vulnerability_type = VULN_PATH_TRAVERSAL
    secure_mark = VulnerabilityType.PATH_TRAVERSAL


IS_REPORTED_INTRUMENTED_SINK_METRIC = False

# Keyword names of the primary path parameter in DEFAULT_PATH_TRAVERSAL_FUNCTIONS: "file" for open and
# zipfile.ZipFile, "path" for most os functions and shutil.rmtree, "src" for os.rename and shutil.copy/copytree/move,
# "pathname" for glob.glob and "name" for tarfile.open.
_PATH_KEYWORD_ARGUMENTS = ("file", "path", "src", "pathname", "name")


def check_and_report_path_traversal(*args: Any, **kwargs: Any) -> None:
    global IS_REPORTED_INTRUMENTED_SINK_METRIC
    if not IS_REPORTED_INTRUMENTED_SINK_METRIC:
        _set_metric_iast_instrumented_sink(VULN_PATH_TRAVERSAL)
        IS_REPORTED_INTRUMENTED_SINK_METRIC = True

    try:
        if is_iast_request_enabled():
            filename_arg = (
                args[0]
                if len(args) > 0
                else next((kwargs[name] for name in _PATH_KEYWORD_ARGUMENTS if name in kwargs), None)
            )
            if (
                isinstance(filename_arg, IAST.TEXT_TYPES)
                and PathTraversal.has_quota()
                and PathTraversal.is_tainted_pyobject(filename_arg)
            ):
                PathTraversal.report(evidence_value=filename_arg)

            # Reports Span Metrics
            increment_iast_span_metric(IAST_SPAN_TAGS.TELEMETRY_EXECUTED_SINK, PathTraversal.vulnerability_type)
            # Report Telemetry Metrics
            _set_metric_iast_executed_sink(PathTraversal.vulnerability_type)
    except Exception as e:
        iast_error("propagation::sink_point::Error in check_and_report_path_traversal", exc=e)
