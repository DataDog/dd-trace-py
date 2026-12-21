from ddtrace._trace.context import Context
from ddtrace._trace.filters import TraceFilter
from ddtrace._trace.provider import BaseContextProvider
from ddtrace._trace.span import Span
from ddtrace._trace.tracer import Tracer
from ddtrace.internal import core
from ddtrace.internal._runtime_id import maybe_refresh_identity
from ddtrace.internal._runtime_id import on_runtime_identity_refresh
from ddtrace.internal._runtime_id import register_snapstart_restore_hook
from ddtrace.internal.constants import WEB_REQUEST_STARTING_EVENT
from ddtrace.internal.serverless import in_aws_lambda_microvm
from ddtrace.internal.serverless import in_aws_lambda_snapstart
from ddtrace.internal.serverless import supports_runtime_identity_refresh


# a global tracer instance with integration settings
tracer = Tracer()
core.root.set_item("tracer", tracer)
# The single owner of the identity refresh wiring: a MicroVM refreshes on its /run request, and a
# SnapStart function after each restore. This module runs once per process, so each hook is
# registered once.
if supports_runtime_identity_refresh():
    on_runtime_identity_refresh(tracer._refresh_runtime_identity)
if in_aws_lambda_microvm():
    core.on(WEB_REQUEST_STARTING_EVENT, maybe_refresh_identity)
if in_aws_lambda_snapstart():
    register_snapstart_restore_hook()


def _on_asm_tracer_reconfigure(appsec_enabled: bool, origin: str) -> None:
    tracer.configure(appsec_enabled=appsec_enabled, appsec_enabled_origin=origin)


core.on("asm.tracer.reconfigure", _on_asm_tracer_reconfigure)


__all__ = [
    "BaseContextProvider",
    "Context",
    "TraceFilter",
    "Tracer",
    "Span",
    "tracer",
]
