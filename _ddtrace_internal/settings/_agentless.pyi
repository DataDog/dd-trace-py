"""Extracted from dd-trace-py (``ddtrace/internal/settings/_agentless.pyi`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

from typing import Any
from typing import Optional

from _ddtrace_internal.settings._core import DDConfig

class AgentlessConfig(DDConfig):
    api_key: Optional[str]
    site: str
    enabled: bool
    _apm_tracing: Optional[bool]
    _ci_visibility: Optional[bool]
    _llmobs: Optional[bool]
    apm_tracing: bool
    ci_visibility: bool
    llmobs: Optional[bool]
    any_enabled: bool
    def reported_configuration(self) -> list[tuple[str, Any, str]]: ...

config: AgentlessConfig
