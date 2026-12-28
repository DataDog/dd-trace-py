"""Keep the legacy import path and constructors of :mod:`_datadog_profiling.scheduler`."""

from typing import Any
from typing import Callable
from typing import Optional

from _datadog_profiling import scheduler as _shared

import ddtrace
from ddtrace.internal.profiling.legacy_api import LegacyClassMeta
from ddtrace.internal.profiling.legacy_api import module_getattr
from ddtrace.internal.profiling.tracer_hooks import profiler_hooks


def _upload_hooks(tracer: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    # Without a tracer, uploads use the global tracer's agent URL and endpoint counts, as they did before.
    hooks = profiler_hooks(tracer)
    for name in ("agent_url", "drain_endpoint_counts"):
        if kwargs.get(name) is None:
            kwargs[name] = hooks[name]
    return kwargs


class Scheduler(_shared.Scheduler, metaclass=LegacyClassMeta):
    """Schedule export of recorded data."""

    _legacy_base = _shared.Scheduler

    def __init__(
        self,
        before_flush: Optional[Callable[[], None]] = None,
        tracer: Any = ddtrace.tracer,
        interval: Optional[float] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(before_flush=before_flush, interval=interval, **_upload_hooks(tracer, kwargs))


class ServerlessScheduler(_shared.ServerlessScheduler, metaclass=LegacyClassMeta):
    """Serverless scheduler that works on, e.g., AWS Lambda.

    The idea with this scheduler is to not sleep 60s, but to sleep 1s and flush out profiles after 60 sleeping period.
    As the service can be frozen a few seconds after flushing out a profile, we want to make sure the next flush is not
    > 60s later, but after at least 60 periods of 1s.

    """

    _legacy_base = _shared.ServerlessScheduler

    def __init__(
        self,
        before_flush: Optional[Callable[[], None]] = None,
        tracer: Any = ddtrace.tracer,
        interval: Optional[float] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(before_flush=before_flush, interval=interval, **_upload_hooks(tracer, kwargs))


__getattr__ = module_getattr(__name__, _shared)
