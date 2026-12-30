"""
Trace queries to botocore api done via a pynamodb client
"""

from typing import Any
from typing import Callable
from typing import Optional

import pynamodb.connection.base
import wrapt

from ddtrace import config
from ddtrace._trace.events import DatastoreOperationEvent
from ddtrace._trace.events import ServiceMode
from ddtrace.contrib.internal.trace_utils import ext_service
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.contrib.internal.trace_utils import unwrap
from ddtrace.ext import SpanTypes
from ddtrace.ext import db
from ddtrace.internal import core
from ddtrace.internal.core.events.update import ContextUpdateEvent
from ddtrace.internal.schema import schematize_cloud_api_operation
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils.formats import deep_getattr


# Pynamodb connection class
_PynamoDB_client = pynamodb.connection.base.Connection

config._add(
    "pynamodb",
    {
        "_default_service": schematize_service_name("pynamodb"),
    },
)


def get_version() -> str:
    return getattr(pynamodb, "__version__", "")


def _supported_versions() -> dict[str, str]:
    return {"pynamodb": ">=5.5.1"}


def patch():
    if getattr(pynamodb.connection.base, "_datadog_patch", False):
        return
    pynamodb.connection.base._datadog_patch = True

    wrapt.wrap_function_wrapper("pynamodb.connection.base", "Connection._make_api_call", patched_api_call)


def unpatch():
    if getattr(pynamodb.connection.base, "_datadog_patch", False):
        pynamodb.connection.base._datadog_patch = False
        unwrap(pynamodb.connection.base.Connection, "_make_api_call")


def patched_api_call(
    original_func: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    if not is_tracing_enabled():
        return original_func(*args, **kwargs)

    operation: Optional[str] = get_argument_value(args, kwargs, 0, "operation_name", optional=True)
    operation_kwargs: Any = get_argument_value(args, kwargs, 1, "operation_kwargs", optional=True)

    resource = operation if isinstance(operation, str) else "Unknown"
    tags: dict[str, Any] = {db.SYSTEM: "dynamodb"}
    table_name = operation_kwargs.get("TableName") if isinstance(operation_kwargs, dict) else None
    if isinstance(table_name, str):
        tags["table_name"] = tags["tablename"] = table_name
        resource = f"{resource} {table_name}"

    with core.context_with_event(
        DatastoreOperationEvent(
            component=config.pynamodb.integration_name,
            integration_config=config.pynamodb,
            operation_name=schematize_cloud_api_operation(
                "pynamodb.command", cloud_provider="aws", cloud_service="dynamodb"
            ),
            span_type=SpanTypes.HTTP,
            service=ext_service(None, config.pynamodb, "pynamodb"),
            service_mode=ServiceMode.RESOLVE_AFTER_START,
            resource=resource,
            tags=tags,
        )
    ) as ctx:
        # The first access to the client creates it, which is part of the operation: it takes time and can fail.
        region_name = deep_getattr(instance, "client.meta.region_name")
        request_tags: dict[str, Any] = {
            "aws.agent": "pynamodb",
            "aws.operation": operation,
            "aws.region": region_name,
            "region": region_name,
        }
        core.dispatch_event(ContextUpdateEvent(context=ctx, tags=request_tags))
        return original_func(*args, **kwargs)
