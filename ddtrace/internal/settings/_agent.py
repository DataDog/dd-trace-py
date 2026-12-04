"""Bridge: this module *is* ``_ddtrace_internal.settings._agent``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.settings._agent import AgentConfig as AgentConfig  # noqa: F401
    from _ddtrace_internal.settings._agent import config as config  # noqa: F401
    from _ddtrace_internal.settings._agent import get_agent_hostname as get_agent_hostname  # noqa: F401
    from _ddtrace_internal.settings._agent import get_agent_port as get_agent_port  # noqa: F401
    from _ddtrace_internal.settings._core import DDConfig as DDConfig  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.settings._agent")
