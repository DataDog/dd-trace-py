"""Bindings for AppSec's security library: libddwaf.

Importing this package does not load libddwaf or mutate tracer configuration. Call load()
explicitly (for example with a custom library path or subprocess unpatching context), or allow
first use of DDWaf / version() to load the library on demand.
"""

from ddtrace.appsec._ddwaf._backend import EvalResult
from ddtrace.appsec._ddwaf._backend import encode_object
from ddtrace.appsec._ddwaf._ctypes_backend import Builder
from ddtrace.appsec._ddwaf._ctypes_backend import Context
from ddtrace.appsec._ddwaf._ctypes_backend import Handle
from ddtrace.appsec._ddwaf._ctypes_backend import WafObject
from ddtrace.appsec._ddwaf._ctypes_backend import load
from ddtrace.appsec._ddwaf._ctypes_backend import version
from ddtrace.appsec._ddwaf._types import DDWAF_DEPTH_NO_LIMIT
from ddtrace.appsec._ddwaf._types import DDWAF_MAX_CONTAINER_DEPTH
from ddtrace.appsec._ddwaf._types import DDWAF_MAX_CONTAINER_SIZE
from ddtrace.appsec._ddwaf._types import DDWAF_MAX_STRING_LENGTH
from ddtrace.appsec._ddwaf._types import DDWAF_NO_LIMIT
from ddtrace.appsec._ddwaf._types import DDWAF_OBJ_MAX_CAPACITY
from ddtrace.appsec._ddwaf._types import DEFAULT_WAF_TIMEOUT
from ddtrace.appsec._ddwaf._types import Binding_error
from ddtrace.appsec._ddwaf._types import DDWaf_info
from ddtrace.appsec._ddwaf._types import DDWaf_result
from ddtrace.appsec._ddwaf._types import DDWafInputType
from ddtrace.appsec._ddwaf._types import DDWafOutputType
from ddtrace.appsec._ddwaf._types import DDWafPayloadType
from ddtrace.appsec._ddwaf._types import DDWafSqlTokenizer
from ddtrace.appsec._ddwaf._types import ErrorCallback
from ddtrace.appsec._ddwaf._types import WafEvent
from ddtrace.appsec._ddwaf._types import _observator
from ddtrace.appsec._ddwaf.waf import DDWaf
from ddtrace.appsec._ddwaf.waf import DDWafContext
from ddtrace.appsec._ddwaf.waf import DDWafSubContext


__all__ = [
    "Binding_error",
    "Builder",
    "Context",
    "DDWAF_DEPTH_NO_LIMIT",
    "DDWAF_MAX_CONTAINER_DEPTH",
    "DDWAF_MAX_CONTAINER_SIZE",
    "DDWAF_MAX_STRING_LENGTH",
    "DDWAF_NO_LIMIT",
    "DDWAF_OBJ_MAX_CAPACITY",
    "DEFAULT_WAF_TIMEOUT",
    "DDWaf",
    "DDWafContext",
    "DDWafInputType",
    "DDWafOutputType",
    "DDWafPayloadType",
    "DDWafSqlTokenizer",
    "DDWafSubContext",
    "DDWaf_info",
    "DDWaf_result",
    "ErrorCallback",
    "EvalResult",
    "Handle",
    "WafEvent",
    "WafObject",
    "_observator",
    "encode_object",
    "load",
    "version",
]
