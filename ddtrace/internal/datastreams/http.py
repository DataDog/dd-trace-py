import base64
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Mapping
from contextvars import ContextVar
import struct
import time
from types import TracebackType
from typing import Any
from typing import NamedTuple
from typing import Optional

from ddtrace.internal import core
from ddtrace.internal import forksafe
from ddtrace.internal import process_tags
from ddtrace.internal.core.events.grpc import GrpcClientSpanStarted
from ddtrace.internal.core.events.grpc import GrpcServerSpanEnded
from ddtrace.internal.core.events.grpc import GrpcServerSpanStarted
from ddtrace.internal.core.events.http import HttpClientSpanStarted
from ddtrace.internal.core.events.http import HttpServerSpanStarted
from ddtrace.internal.settings.data_streams import config as data_streams_config

from .encoding import decode_var_int_64
from .processor import PROPAGATION_KEY_BASE_64
from .processor import DataStreamsCtx
from .processor import DataStreamsProcessor
from .processor import PathwayScope


_TAGS_IN = ["direction:in", "type:http"]
_TAGS_OUT = ["direction:out", "type:http"]
_GRPC_TAGS_IN = ["direction:in", "type:grpc"]
_GRPC_TAGS_OUT = ["direction:out", "type:grpc"]
_MEMOIZED_TYPES = ("type:http", "type:grpc")

_MAX_HEADER_LENGTH = 64
_MIN_HEADER_BYTES = 10
_MAX_HASHES = 1024

_AWS_SDK_HEADER = "amz-sdk-invocation-id"

_PUBSUB_METHODS = frozenset(
    (
        "/google.pubsub.v1.Publisher/Publish",
        "/google.pubsub.v1.Subscriber/Acknowledge",
        "/google.pubsub.v1.Subscriber/ModifyAckDeadline",
        "/google.pubsub.v1.Subscriber/Pull",
        "/google.pubsub.v1.Subscriber/StreamingPull",
    )
)

_REQUEST_KEY = "datastreams.http.request"

_SERVER_CONTEXTS = (
    "asgi.request",
    "azure.functions.patched_route_request",
    "django.traced_get_response",
    "tornado.request",
    "web.request",
    "web.request.wsgi",
)


class _Request(PathwayScope):
    __slots__ = ("processor", "outer_request")

    def __init__(
        self,
        processor: DataStreamsProcessor,
        outer: Optional[DataStreamsCtx],
        outer_request: Optional["_Request"],
    ) -> None:
        super().__init__(outer)
        self.processor = processor
        self.outer_request = outer_request


def _no_processor() -> Optional[DataStreamsProcessor]:
    return None


_get_processor: Callable[[], Optional[DataStreamsProcessor]] = _no_processor
_current_request: ContextVar[Optional[_Request]] = ContextVar("datastreams_http_request", default=None)


class _HttpPathway(DataStreamsCtx):
    _hashes: dict[tuple[str, str, bytes, str, str, int], int] = {}

    @classmethod
    def continue_from(cls, pathway: DataStreamsCtx) -> "_HttpPathway":
        copy = cls.__new__(cls)
        copy.__dict__.update(pathway.__dict__)
        return copy

    def _compute_hash(self, tags: list[str], parent_hash: int) -> int:
        if len(tags) != 2 or tags[1] not in _MEMOIZED_TYPES:
            return super()._compute_hash(tags, parent_hash)
        key = (self.service, self.env, process_tags.base_hash_bytes, tags[0], tags[1], parent_hash)
        hash_value = self._hashes.get(key)
        if hash_value is None:
            hash_value = super()._compute_hash(tags, parent_hash)
            if len(self._hashes) >= _MAX_HASHES:
                self._hashes.clear()
            self._hashes[key] = hash_value
        return hash_value


class _Headers(NamedTuple):
    pathway_names: list[str]
    is_websocket: bool
    is_aws_sdk: bool


def _inspect(headers: Mapping[str, str]) -> _Headers:
    pathway_names = []
    is_websocket = is_aws_sdk = False
    for name in headers:
        length = len(name)
        if length == 21:
            lowered = name.lower()
            if lowered == PROPAGATION_KEY_BASE_64:
                pathway_names.append(name)
            elif lowered == _AWS_SDK_HEADER:
                is_aws_sdk = True
        elif length == 7 and name.lower() == "upgrade":
            is_websocket = "websocket" in str(headers[name]).lower()
    return _Headers(pathway_names, is_websocket, is_aws_sdk)


def _remove(headers: Any, names: Iterable[str]) -> None:
    for name in names:
        headers.pop(name, None)


def _decode(value: Optional[str]) -> Optional[tuple[int, float, float]]:
    if not value or len(value) > _MAX_HEADER_LENGTH:
        return None
    try:
        data = base64.b64decode(value + "=" * (-len(value) % 4), validate=True)
        if len(data) < _MIN_HEADER_BYTES:
            return None
        pathway_start_ms, rest = decode_var_int_64(data[8:])
        edge_start_ms, _ = decode_var_int_64(rest)
    except (ValueError, EOFError):
        return None
    return struct.unpack("<Q", data[:8])[0], pathway_start_ms / 1e3, edge_start_ms / 1e3


def _start_request(
    processor: DataStreamsProcessor, header: Optional[str], tags: list[str], span: Optional[Any]
) -> _Request:
    now = time.time()
    pathway = _HttpPathway(processor, *(_decode(header) or (0, now, now)))
    request = _Request(processor, processor.active_pathway(), _current_request.get())
    pathway.scope = request
    pathway.set_checkpoint(tags, now_sec=now, span=span)
    _current_request.set(request)
    processor._current_context.set(pathway)
    return request


def _end_request(request: Optional[_Request]) -> None:
    if request is None:
        return
    request.ended = True
    if _current_request.get() is request:
        request.processor._current_context.set(request.outer)
        _current_request.set(request.outer_request)
    request.outer_request = None


def _start_call(processor: DataStreamsProcessor, tags: list[str], span: Optional[Any]) -> str:
    now = time.time()
    active = processor.active_pathway()
    pathway = _HttpPathway(processor, 0, now, now) if active is None else _HttpPathway.continue_from(active)
    pathway.set_checkpoint(tags, now_sec=now, span=span)
    return pathway.encode_b64()


def _on_server_span_started(event: HttpServerSpanStarted) -> None:
    processor = _get_processor()
    if processor is None:
        return
    headers = event.headers or {}
    found = _inspect(headers)
    if event.is_websocket or found.is_websocket:
        return

    header = headers[found.pathway_names[0]] if found.pathway_names else None
    event.context.set_item(_REQUEST_KEY, _start_request(processor, header, _TAGS_IN, event.span))


def _on_server_context_ended(
    ctx: core.ExecutionContext[Any],
    exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
) -> None:
    _end_request(ctx.get_item(_REQUEST_KEY))


def _end_inherited_requests() -> None:
    request = _current_request.get()
    while request is not None:
        request.ended = True
        request.processor._current_context.set(request.outer)
        request = request.outer_request
    _current_request.set(None)


forksafe.register(_end_inherited_requests)


def _on_client_span_started(event: HttpClientSpanStarted) -> None:
    processor = _get_processor()
    if processor is None:
        return
    headers = event.headers
    found = _inspect(headers)
    if found.is_aws_sdk:
        return
    _remove(headers, found.pathway_names)
    if found.is_websocket:
        return
    headers[PROPAGATION_KEY_BASE_64] = _start_call(processor, _TAGS_OUT, event.span)


def _on_grpc_server_span_started(event: GrpcServerSpanStarted) -> None:
    processor = _get_processor()
    if processor is None:
        return
    header = event.metadata.get(PROPAGATION_KEY_BASE_64)
    event.span._set_ctx_item(_REQUEST_KEY, _start_request(processor, header, _GRPC_TAGS_IN, event.span))


def _on_grpc_server_span_ended(event: GrpcServerSpanEnded) -> None:
    _end_request(event.span._get_ctx_item(_REQUEST_KEY))


def _on_grpc_client_span_started(event: GrpcClientSpanStarted) -> None:
    processor = _get_processor()
    if processor is None or event.method in _PUBSUB_METHODS:
        return
    event.metadata[:] = [item for item in event.metadata if item[0] != PROPAGATION_KEY_BASE_64]
    event.metadata.append((PROPAGATION_KEY_BASE_64, _start_call(processor, _GRPC_TAGS_OUT, event.span)))


def register(get_processor: Callable[[], Optional[DataStreamsProcessor]]) -> None:
    global _get_processor
    if not data_streams_config.http_enabled:
        return
    _get_processor = get_processor
    for identifier in _SERVER_CONTEXTS:
        core.on(f"context.ended.{identifier}", _on_server_context_ended, name="datastreams.http.ended")
    core.on(HttpServerSpanStarted.event_name, _on_server_span_started, name="datastreams.http.server")
    core.on(HttpClientSpanStarted.event_name, _on_client_span_started, name="datastreams.http.client")
    core.on(GrpcServerSpanStarted.event_name, _on_grpc_server_span_started, name="datastreams.grpc.server")
    core.on(GrpcServerSpanEnded.event_name, _on_grpc_server_span_ended, name="datastreams.grpc.ended")
    core.on(GrpcClientSpanStarted.event_name, _on_grpc_client_span_started, name="datastreams.grpc.client")


def unregister() -> None:
    core.reset_listeners(HttpServerSpanStarted.event_name, _on_server_span_started)
    core.reset_listeners(HttpClientSpanStarted.event_name, _on_client_span_started)
    core.reset_listeners(GrpcServerSpanStarted.event_name, _on_grpc_server_span_started)
    core.reset_listeners(GrpcClientSpanStarted.event_name, _on_grpc_client_span_started)
