"""Keep the legacy import path for :mod:`_ddtrace_internal.settings._agent`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from _ddtrace_internal.settings._agent import AgentConfig as AgentConfig
    from _ddtrace_internal.settings._agent import config as config
    from _ddtrace_internal.settings._agent import get_agent_hostname as get_agent_hostname
    from _ddtrace_internal.settings._agent import get_agent_port as get_agent_port
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.settings._agent")
