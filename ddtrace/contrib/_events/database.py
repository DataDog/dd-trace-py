"""Database spans that the SQL integrations open the same way."""

from contextlib import nullcontext
from typing import Any
from typing import Optional

from ddtrace._trace.events import DatabaseOperationEvent
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.ext import db
from ddtrace.internal import core
from ddtrace.internal.utils.service import ext_service


def database_operation_event(
    int_config: Any,
    operation_name: str,
    tags: Optional[dict[str, Any]] = None,
    *,
    resource: Any = None,
    measured: bool = True,
    service: Optional[str] = None,
) -> DatabaseOperationEvent:
    """Build the event of a database span with the service every integration resolves the same way."""
    return DatabaseOperationEvent(
        component=int_config.integration_name,
        integration_config=int_config,
        operation_name=operation_name,
        service=service or ext_service(None, int_config),
        resource=resource,
        measured=measured,
        tags=tags if tags is not None else {},
    )


def set_service_after_start(ctx: core.ExecutionContext[DatabaseOperationEvent]) -> None:
    """Set the service once, after the span starts, so that the span keeps the version of its trace.

    Call it before the context starts.
    """
    event = ctx.event
    ctx.set_item("service", event.service)
    event.service = None
    event.resolve_service_on_end = False


def trace_connect(
    int_config: Any,
    operation_name: str,
    db_system: Optional[str] = None,
    measured: bool = True,
    service_after_start: bool = False,
) -> Any:
    """Return the context of a connect span, or a no-op context when tracing or ``trace_connect`` is off."""
    if not is_tracing_enabled() or not int_config.get("trace_connect", True):
        return nullcontext()
    event = database_operation_event(
        int_config, operation_name, {db.SYSTEM: db_system} if db_system else None, measured=measured
    )
    ctx = core.context_with_event(event)
    if service_after_start:
        set_service_after_start(ctx)
    return ctx
