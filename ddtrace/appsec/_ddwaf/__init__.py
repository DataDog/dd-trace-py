"""ctypes bindings for AppSec's security library: libddwaf

Importing this module loads libddwaf as a side-effect, from the package or from the system,
and exposes the loaded library path and version as ``LIBDDWAF_PATH`` and ``DDWAF_VERSION``.
"""

from ddtrace.appsec._ddwaf.ddwaf_types import DDWAF_VERSION
from ddtrace.appsec._ddwaf.ddwaf_types import LIBDDWAF_PATH
from ddtrace.appsec._ddwaf.ddwaf_types import DDWafInputType
from ddtrace.appsec._ddwaf.ddwaf_types import DDWafOutputType
from ddtrace.appsec._ddwaf.ddwaf_types import DDWafSqlTokenizer
from ddtrace.appsec._ddwaf.waf import DDWaf
from ddtrace.appsec._ddwaf.waf import DDWafContext


__all__ = [
    "DDWAF_VERSION",
    "LIBDDWAF_PATH",
    "DDWaf",
    "DDWafInputType",
    "DDWafOutputType",
    "DDWafSqlTokenizer",
    "DDWafContext",
]
