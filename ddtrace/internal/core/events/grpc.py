from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ddtrace.internal.core.events import Event


@dataclass
class GrpcServerSpanStarted(Event):
    event_name = "grpc.server.span.started"

    span: Any
    metadata: Mapping[str, Any]


@dataclass
class GrpcServerSpanEnded(Event):
    event_name = "grpc.server.span.ended"

    span: Any


@dataclass
class GrpcClientSpanStarted(Event):
    event_name = "grpc.client.span.started"

    span: Any
    method: str
    metadata: list[tuple[str, Any]]
