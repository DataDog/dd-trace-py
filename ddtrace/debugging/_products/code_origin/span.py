from enum import Enum
from functools import partial
from types import FunctionType
from types import MethodType
import typing as t

import ddtrace.internal.core as core
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native import RemoteConfigCapabilities
from ddtrace.internal.products import manager as product_manager
from ddtrace.internal.settings._core import ValueSource
from ddtrace.internal.settings.code_origin import config


log = get_logger(__name__)

CO_ENABLED = "DD_CODE_ORIGIN_FOR_SPANS_ENABLED"
DI_PRODUCT_KEY = "dynamic-instrumentation"

# TODO[gab]: Uncomment this when the feature is ready
# requires = ["tracer"]


# We need to instrument the entrypoints on boot because this is the only
# time the tracer will notify us of entrypoints being registered.
for core_event in ("service_entrypoint.patch", "tracer.wrap"):

    @partial(core.on, core_event)
    def _(f: t.Union[FunctionType, MethodType]) -> None:
        from ddtrace.debugging._origin.span import SpanCodeOriginProcessorEntry

        SpanCodeOriginProcessorEntry.instrument_view(f)


def post_preload() -> None:
    pass


class ProductState(Enum):
    STOPPED = "stopped"
    STARTED = "started"


# Code origin is only started and stopped through this module, so its state is
# known here without importing the processor.
state = ProductState.STOPPED


def start() -> None:
    global state

    from ddtrace.debugging._origin.span import SpanCodeOriginProcessorEntry

    SpanCodeOriginProcessorEntry.enable()
    state = ProductState.STARTED


def enabled() -> bool:
    # If dynamic instrumentation is enabled, and code origin for spans is not explicitly disabled,
    # we'll enable code origin for spans.
    di_enabled = product_manager.is_enabled(DI_PRODUCT_KEY) and config.value_source(CO_ENABLED) == ValueSource.DEFAULT
    return config.span.enabled or di_enabled


def restart(join: bool = False) -> None:
    pass


def stop(join: bool = False) -> None:
    global state

    if state is ProductState.STOPPED:
        return

    from ddtrace.debugging._origin.span import SpanCodeOriginProcessorEntry

    SpanCodeOriginProcessorEntry.disable()
    state = ProductState.STOPPED


APMCapabilities = (RemoteConfigCapabilities.ApmTracingEnableCodeOrigin,)


def apm_tracing_rc(lib_config: t.Any, _config: t.Any) -> None:
    if (rc_enabled := lib_config.get("code_origin_enabled")) is None:
        # Without a remote value, the local configuration governs. Starting and
        # stopping are idempotent, so no remote state needs to be tracked.
        should_start = enabled()
    else:
        should_start = (config.span.spec.enabled.full_name not in config.source or config.span.enabled) and rc_enabled
    start() if should_start else stop()
