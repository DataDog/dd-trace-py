from __future__ import annotations

from typing import TYPE_CHECKING

from ddtrace.appsec._iast._metrics import _set_iast_error_metric
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings.asm import config as asm_config


if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import TypedDict

    from typing_extensions import Unpack

    from ddtrace.internal.compat import ExcInfoType

    class _DebugLogOptions(TypedDict, total=False):
        exc_info: bool | BaseException | ExcInfoType | None
        extra: Mapping[str, object] | None
        stack_info: bool
        stacklevel: int


log = get_logger(__name__)


def iast_instrumentation_ast_patching_debug_log(msg: str, *args: object, **kwargs: Unpack[_DebugLogOptions]) -> None:
    log.debug("iast::instrumentation::ast_patching::%s", msg, *args, **kwargs)


def iast_ast_debug_log(msg: str, *args: object, **kwargs: Unpack[_DebugLogOptions]) -> None:
    iast_instrumentation_ast_patching_debug_log(f"ast::{msg}", *args, **kwargs)


def iast_compiling_debug_log(msg: str, *args: object, **kwargs: Unpack[_DebugLogOptions]) -> None:
    if asm_config._iast_debug:
        iast_instrumentation_ast_patching_debug_log(f"compiling::{msg}", *args, **kwargs)


def iast_instrumentation_wrapt_debug_log(msg: str, *args: object, **kwargs: Unpack[_DebugLogOptions]) -> None:
    log.debug("iast::instrumentation::wrapt::%s", msg, *args, **kwargs)


def iast_propagation_listener_log_log(msg: str, *args: object, **kwargs: Unpack[_DebugLogOptions]) -> None:
    log.debug("iast::propagation::listener::%s", msg, *args, **kwargs)


def iast_propagation_debug_log(msg: str, *args: object, **kwargs: Unpack[_DebugLogOptions]) -> None:
    log.debug("iast::propagation::error::%s", msg, *args, **kwargs)


def iast_propagation_sink_point_debug_log(msg: str, *args: object, **kwargs: Unpack[_DebugLogOptions]) -> None:
    log.debug("iast::propagation::sink_point::%s", msg, *args, **kwargs)


def iast_propagation_error_log(msg: str, exc: BaseException | ExcInfoType | None = None) -> None:
    iast_error(msg, default_prefix="iast::propagation::error::", exc=exc)


def iast_error(
    msg: str, default_prefix: str | BaseException = "iast::", exc: BaseException | ExcInfoType | None = None
) -> None:
    _set_iast_error_metric(f"{default_prefix}{msg}", exc=exc)
