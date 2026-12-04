"""Extracted from dd-trace-py (``ddtrace/internal/settings/_agent.pyi`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

from typing import Optional

from _ddtrace_internal.settings._core import DDConfig

class AgentConfig(DDConfig):
    trace_agent_url: str
    dogstatsd_url: str
    trace_agent_timeout_seconds: float
    trace_otlp_export_enabled: bool
    trace_native_span_events: bool
    _trace_agent_hostname: Optional[str]
    _trace_agent_port: Optional[int]
    _trace_agent_url: Optional[str]
    _dogstatsd_host: Optional[str]
    _dogstatsd_port: Optional[int]
    _dogstatsd_url: Optional[str]
    _agent_host: Optional[str]
    _agent_port: Optional[int]
    _trace_agent_protocol_version: Optional[str]
    _trace_api_version: Optional[str]
    _trace_otel_semantics_enabled: bool
    _trace_native_span_events: bool

config: AgentConfig

def get_agent_hostname() -> str: ...
def get_agent_port() -> int: ...
