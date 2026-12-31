from typing import Callable
from typing import Optional
from typing import Protocol
from typing import TypeVar
from typing import Union

from ddtrace.appsec._iast._constants import IAST
from ddtrace.appsec._iast._constants import TELEMETRY_INFORMATION_VERBOSITY
from ddtrace.appsec._iast._constants import TELEMETRY_MANDATORY_VERBOSITY
from ddtrace.appsec._iast._taint_tracking import OriginType
from ddtrace.appsec._iast._taint_tracking import origin_to_str
from ddtrace.appsec._iast._taint_tracking._context import _num_objects_tainted_in_request
from ddtrace.appsec._iast._utils import _is_iast_debug_enabled
from ddtrace.internal import telemetry
from ddtrace.internal.compat import ExcInfoType
from ddtrace.internal.logger import get_logger
from ddtrace.internal.security._deduplications import deduplication
from ddtrace.internal.settings.asm import config as asm_config
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE
from ddtrace.internal.telemetry.metrics import MetricRecorder
from ddtrace.internal.telemetry.metrics import get_metric_recorder


_F = TypeVar("_F", bound=Callable[..., object])


class _DisabledMetric(Protocol):
    def __call__(self, *args: object, **kwargs: object) -> None: ...


class _MetricVerbosityDecorator(Protocol):
    def __call__(self, f: _F) -> Union[_F, _DisabledMetric]: ...


log = get_logger(__name__)

_IAST_SPAN_METRICS: dict[str, int] = {}


def get_iast_metrics_report_lvl(*args: object, **kwargs: object) -> int:
    report_lvl_name = asm_config._iast_telemetry_report_lvl.upper()
    for lvl, lvl_name in IAST.METRICS_REPORT_LVLS:
        if report_lvl_name == lvl_name:
            return lvl
    # An unrecognized value falls back to the INFORMATION default of DD_IAST_TELEMETRY_VERBOSITY.
    return TELEMETRY_INFORMATION_VERBOSITY


def metric_verbosity(lvl: int) -> _MetricVerbosityDecorator:
    def wrapper(f: _F) -> Union[_F, _DisabledMetric]:
        if lvl >= get_iast_metrics_report_lvl():
            try:
                return f
            except Exception:
                log.warning("iast::metrics::error::metric_verbosity", exc_info=True)

        def disabled(*args: object, **kwargs: object) -> None:
            return None

        return disabled

    return wrapper


@metric_verbosity(TELEMETRY_MANDATORY_VERBOSITY)
@deduplication
def _set_iast_error_metric(msg: str, exc: Optional[Union[BaseException, ExcInfoType]] = None) -> None:
    """This was originally implemented to analyze which services were triggering this issue, and we used that insight
    to refactor how IAST creates and destroys context. However, after that refactor, this information no longer
    provides value and only adds noise. So now, those telemetry metrics are only emitted if IAST is in debug mode
    """
    if _is_iast_debug_enabled():
        telemetry.telemetry_writer.add_error_log(msg, exc=exc)


@metric_verbosity(TELEMETRY_MANDATORY_VERBOSITY)
def _set_metric_iast_instrumented_source(source_type: OriginType) -> None:
    from ._taint_tracking import origin_to_str

    telemetry.telemetry_writer.add_count_metric(
        TELEMETRY_NAMESPACE.IAST, "instrumented.source", 1, (("source_type", origin_to_str(source_type)),)
    )


@metric_verbosity(TELEMETRY_MANDATORY_VERBOSITY)
def _set_metric_iast_instrumented_propagation() -> None:
    telemetry.telemetry_writer.add_count_metric(TELEMETRY_NAMESPACE.IAST, "instrumented.propagation", 1)


@metric_verbosity(TELEMETRY_MANDATORY_VERBOSITY)
def _set_metric_iast_instrumented_sink(vulnerability_type: str, counter: int = 1) -> None:
    telemetry.telemetry_writer.add_count_metric(
        TELEMETRY_NAMESPACE.IAST, "instrumented.sink", counter, (("vulnerability_type", vulnerability_type),)
    )


# Recorded on every aspect execution, use MetricRecorder for extra-fast dispatch.
_EXECUTED_SINK_RECORDERS: dict[str, MetricRecorder] = {}
_EXECUTED_SOURCE_RECORDERS: dict[str, MetricRecorder] = {}


@metric_verbosity(TELEMETRY_INFORMATION_VERBOSITY)
def _set_metric_iast_executed_source(source_type: OriginType) -> None:
    from ._taint_tracking import origin_to_str

    source_name = origin_to_str(source_type)
    recorder = _EXECUTED_SOURCE_RECORDERS.get(source_name)
    if recorder is None:
        recorder = _EXECUTED_SOURCE_RECORDERS[source_name] = get_metric_recorder(
            TELEMETRY_NAMESPACE.IAST, "executed.source", tags=(("source_type", source_name),)
        )
    recorder.add()


@metric_verbosity(TELEMETRY_INFORMATION_VERBOSITY)
def _set_metric_iast_executed_sink(vulnerability_type: str) -> None:
    recorder = _EXECUTED_SINK_RECORDERS.get(vulnerability_type)
    if recorder is None:
        recorder = _EXECUTED_SINK_RECORDERS[vulnerability_type] = get_metric_recorder(
            TELEMETRY_NAMESPACE.IAST, "executed.sink", tags=(("vulnerability_type", vulnerability_type),)
        )
    recorder.add()


@metric_verbosity(TELEMETRY_INFORMATION_VERBOSITY)
def _set_metric_iast_request_tainted() -> None:
    total_objects_tainted = _num_objects_tainted_in_request()
    if total_objects_tainted > 0:
        telemetry.telemetry_writer.add_count_metric(TELEMETRY_NAMESPACE.IAST, "request.tainted", total_objects_tainted)


def _metric_key_as_snake_case(key: Union[str, OriginType]) -> str:
    if isinstance(key, OriginType):
        key = origin_to_str(key)
    key = key.replace(".", "_")
    return key.lower()
