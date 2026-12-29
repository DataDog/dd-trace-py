from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ddtrace.internal.core import ExecutionContext
from ddtrace.internal.core.events import Event


@dataclass
class GrpcServerSpanStarted(Event):
    event_name = "grpc.server.span.started"

    context: ExecutionContext[Any]
    span: Any
    metadata: Mapping[str, Any]


@dataclass
class GrpcServerSpanEnded(Event):
    event_name = "grpc.server.span.ended"

    context: ExecutionContext[Any]


@dataclass
class GrpcClientSpanStarted(Event):
    event_name = "grpc.client.span.started"

    span: Any
    method: str
    metadata: list[tuple[str, Any]]
