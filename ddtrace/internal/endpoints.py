"""Keep the legacy import path for :mod:`_ddtrace_internal.endpoints`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Sequence as Sequence
    import dataclasses as dataclasses
    from time import monotonic as monotonic
    from typing import Any as Any
    from typing import Callable as Callable
    from typing import Optional as Optional

    from _ddtrace_internal.endpoints import HttpEndPoint as HttpEndPoint
    from _ddtrace_internal.endpoints import HttpEndPointsCollection as HttpEndPointsCollection
    from _ddtrace_internal.endpoints import Singleton as Singleton
    from _ddtrace_internal.endpoints import endpoint_collection as endpoint_collection
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.endpoints")
