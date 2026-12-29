from __future__ import annotations

from collections.abc import Awaitable
from collections.abc import Iterable
import inspect
from typing import Any
from typing import Callable
from typing import Optional
from typing import Protocol
from typing import Union
from typing import cast

import grpc
from grpc import aio
from grpc.aio._typing import MetadataType
from grpc.aio._typing import RequestIterableType
from grpc.aio._typing import RequestType
from grpc.aio._typing import ResponseIterableType
from grpc.aio._typing import ResponseType
import wrapt

from ddtrace import config
from ddtrace._trace.grpc_span_events import finish_server_span
from ddtrace._trace.grpc_span_events import publish_server_span
from ddtrace.constants import _SPAN_MEASURED_KEY
from ddtrace.constants import ERROR_MSG
from ddtrace.constants import ERROR_TYPE
from ddtrace.constants import SPAN_KIND
from ddtrace.contrib import trace_utils
from ddtrace.contrib.internal.grpc import constants
from ddtrace.contrib.internal.grpc.utils import set_grpc_method_meta
from ddtrace.contrib.internal.trace_utils import set_service_and_source
from ddtrace.ext import SpanKind
from ddtrace.ext import SpanTypes
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.schema import schematize_url_operation
from ddtrace.internal.schema.span_attribute_schema import SpanDirection
from ddtrace.trace import Span
from ddtrace.trace import tracer


Continuation = Callable[[grpc.HandlerCallDetails], Awaitable[Optional[grpc.RpcMethodHandler]]]


class _MethodHandler(Protocol):
    request_streaming: bool
    response_streaming: bool
    unary_unary: Optional[Callable[..., Any]]
    unary_stream: Optional[Callable[..., Any]]
    stream_unary: Optional[Callable[..., Any]]
    stream_stream: Optional[Callable[..., Any]]


class _HandlerCallDetails(Protocol):
    method: str


# Used to get a status code from integer
# as `grpc._cython.cygrpc._ServicerContext.code()` returns an integer.
_INT2CODE = {s.value[0]: s for s in grpc.StatusCode}


def _is_coroutine_handler(handler: _MethodHandler) -> bool:
    if not handler.request_streaming and not handler.response_streaming:
        return inspect.iscoroutinefunction(handler.unary_unary)
    elif not handler.request_streaming and handler.response_streaming:
        return inspect.iscoroutinefunction(handler.unary_stream)
    elif handler.request_streaming and not handler.response_streaming:
        return inspect.iscoroutinefunction(handler.stream_unary)
    else:
        return inspect.iscoroutinefunction(handler.stream_stream)


def _is_async_gen_handler(handler: _MethodHandler) -> bool:
    if not handler.response_streaming:
        return False
    if handler.request_streaming:
        return inspect.isasyncgenfunction(handler.stream_stream)
    else:
        return inspect.isasyncgenfunction(handler.unary_stream)


def create_aio_server_interceptor() -> _ServerInterceptor:
    async def interceptor_function(
        continuation: Continuation,
        handler_call_details: grpc.HandlerCallDetails,
    ) -> Union[TracedRpcMethodHandlerType, None]:
        rpc_method_handler = await continuation(handler_call_details)

        # continuation returns an RpcMethodHandler instance if the RPC is
        # considered serviced, or None otherwise
        # https://grpc.github.io/grpc/python/grpc.html#grpc.ServerInterceptor.intercept_service

        if rpc_method_handler is None:
            return None

        # grpc documents these attributes in docstrings only; the runtime objects are namedtuples that define them.
        handler = cast(_MethodHandler, rpc_method_handler)
        call_details = cast(_HandlerCallDetails, handler_call_details)

        # Since streaming response RPC can be either a coroutine or an async generator, we're checking either here.
        if _is_coroutine_handler(handler):
            return _TracedCoroRpcMethodHandler(call_details, handler)
        elif _is_async_gen_handler(handler):
            return _TracedAsyncGenRpcMethodHandler(call_details, handler)
        else:
            return _TracedRpcMethodHandler(call_details, handler)

    return _ServerInterceptor(interceptor_function)


def _handle_server_exception(
    servicer_context: Union[None, grpc.ServicerContext, aio.ServicerContext],
    span: Span,
) -> None:
    span.error = 1
    if servicer_context is None:
        return
    if hasattr(servicer_context, "details"):
        details = servicer_context.details()
        if isinstance(details, bytes):
            details = details.decode("utf-8", errors="ignore")
        else:
            details = str(details)
        span._set_attribute(ERROR_MSG, details)
    if hasattr(servicer_context, "code") and servicer_context.code() != 0 and servicer_context.code() in _INT2CODE:
        span._set_attribute(ERROR_TYPE, str(_INT2CODE[servicer_context.code()]))


async def _wrap_aio_stream_response(
    behavior: Callable[[Union[RequestIterableType, RequestType], aio.ServicerContext], ResponseIterableType],
    request_or_iterator: Union[RequestIterableType, RequestType],
    servicer_context: aio.ServicerContext,
    span: Span,
) -> ResponseIterableType:
    try:
        call = behavior(request_or_iterator, servicer_context)
        async for response in call:
            yield response
    except Exception:
        span.set_traceback()
        _handle_server_exception(servicer_context, span)
        raise
    finally:
        finish_server_span(span)


async def _wrap_aio_unary_response(
    behavior: Callable[[Union[RequestIterableType, RequestType], aio.ServicerContext], Awaitable[ResponseType]],
    request_or_iterator: Union[RequestIterableType, RequestType],
    servicer_context: aio.ServicerContext,
    span: Span,
) -> ResponseType:
    try:
        return await behavior(request_or_iterator, servicer_context)
    except Exception:
        span.set_traceback()
        _handle_server_exception(servicer_context, span)
        raise
    finally:
        finish_server_span(span)


def _wrap_stream_response(
    behavior: Callable[[Any, grpc.ServicerContext], Iterable[Any]],
    request_or_iterator: Any,
    servicer_context: grpc.ServicerContext,
    span: Span,
) -> Iterable[Any]:
    try:
        for response in behavior(request_or_iterator, servicer_context):
            yield response
    except Exception:
        span.set_traceback()
        _handle_server_exception(servicer_context, span)
        raise
    finally:
        finish_server_span(span)


def _wrap_unary_response(
    behavior: Callable[[Any, grpc.ServicerContext], Any],
    request_or_iterator: Any,
    servicer_context: grpc.ServicerContext,
    span: Span,
) -> Any:
    try:
        return behavior(request_or_iterator, servicer_context)
    except Exception:
        span.set_traceback()
        _handle_server_exception(servicer_context, span)
        raise
    finally:
        finish_server_span(span)


def _create_span(method: str, invocation_metadata: Optional[MetadataType], method_kind: str) -> Span:
    # Only binary metadata (keys ending in "-bin") has bytes values, and propagation headers are never binary.
    request_headers = {key: value for key, value in invocation_metadata or () if isinstance(value, str)}
    trace_utils.activate_distributed_headers(tracer, int_config=config.grpc_aio_server, request_headers=request_headers)

    span = tracer.trace(
        schematize_url_operation("grpc", protocol="grpc", direction=SpanDirection.INBOUND),
        span_type=SpanTypes.GRPC,
        resource=method,
    )
    set_service_and_source(span, trace_utils.int_service(None, config.grpc_aio_server), config.grpc_aio_server)

    span._set_attribute(COMPONENT, config.grpc_aio_server.integration_name)

    # set span.kind to the type of operation being performed
    span._set_attribute(SPAN_KIND, SpanKind.SERVER)

    span._set_attribute(_SPAN_MEASURED_KEY, 1)

    set_grpc_method_meta(span, method, method_kind)
    span._set_attribute(constants.GRPC_SPAN_KIND_KEY, constants.GRPC_SPAN_KIND_VALUE_SERVER)

    publish_server_span(span, request_headers)

    return span


class _TracedCoroRpcMethodHandler(wrapt.ObjectProxy):  # type: ignore[misc]
    def __init__(self, handler_call_details: _HandlerCallDetails, wrapped: _MethodHandler) -> None:
        super().__init__(wrapped)
        self.method = handler_call_details.method

    async def unary_unary(self, request: RequestType, context: aio.ServicerContext) -> ResponseType:
        span = _create_span(self.method, context.invocation_metadata(), constants.GRPC_METHOD_KIND_UNARY)
        return await _wrap_aio_unary_response(self.__wrapped__.unary_unary, request, context, span)

    async def unary_stream(self, request: RequestType, context: aio.ServicerContext) -> ResponseType:
        span = _create_span(
            self.method,
            context.invocation_metadata(),
            constants.GRPC_METHOD_KIND_SERVER_STREAMING,
        )
        return await _wrap_aio_unary_response(self.__wrapped__.unary_stream, request, context, span)

    async def stream_unary(self, request_iterator: RequestIterableType, context: aio.ServicerContext) -> ResponseType:
        span = _create_span(
            self.method,
            context.invocation_metadata(),
            constants.GRPC_METHOD_KIND_CLIENT_STREAMING,
        )
        return await _wrap_aio_unary_response(self.__wrapped__.stream_unary, request_iterator, context, span)

    async def stream_stream(self, request_iterator: RequestIterableType, context: aio.ServicerContext) -> ResponseType:
        span = _create_span(
            self.method,
            context.invocation_metadata(),
            constants.GRPC_METHOD_KIND_BIDI_STREAMING,
        )
        return await _wrap_aio_unary_response(self.__wrapped__.stream_stream, request_iterator, context, span)


class _TracedAsyncGenRpcMethodHandler(wrapt.ObjectProxy):  # type: ignore[misc]
    def __init__(self, handler_call_details: _HandlerCallDetails, wrapped: _MethodHandler) -> None:
        super().__init__(wrapped)
        self.method = handler_call_details.method

    async def unary_stream(self, request: RequestType, context: aio.ServicerContext) -> ResponseIterableType:
        span = _create_span(
            self.method,
            context.invocation_metadata(),
            constants.GRPC_METHOD_KIND_SERVER_STREAMING,
        )
        async for response in _wrap_aio_stream_response(self.__wrapped__.unary_stream, request, context, span):
            yield response

    async def stream_stream(
        self, request_iterator: RequestIterableType, context: aio.ServicerContext
    ) -> ResponseIterableType:
        span = _create_span(
            self.method,
            context.invocation_metadata(),
            constants.GRPC_METHOD_KIND_BIDI_STREAMING,
        )
        async for response in _wrap_aio_stream_response(
            self.__wrapped__.stream_stream, request_iterator, context, span
        ):
            yield response


class _TracedRpcMethodHandler(wrapt.ObjectProxy):  # type: ignore[misc]
    def __init__(self, handler_call_details: _HandlerCallDetails, wrapped: _MethodHandler) -> None:
        super().__init__(wrapped)
        self.method = handler_call_details.method

    def unary_unary(self, request: Any, context: grpc.ServicerContext) -> Any:
        span = _create_span(self.method, context.invocation_metadata(), constants.GRPC_METHOD_KIND_UNARY)
        return _wrap_unary_response(self.__wrapped__.unary_unary, request, context, span)

    def unary_stream(self, request: Any, context: grpc.ServicerContext) -> Iterable[Any]:
        span = _create_span(
            self.method,
            context.invocation_metadata(),
            constants.GRPC_METHOD_KIND_SERVER_STREAMING,
        )
        for response in _wrap_stream_response(self.__wrapped__.unary_stream, request, context, span):
            yield response

    def stream_unary(self, request_iterator: Iterable[Any], context: grpc.ServicerContext) -> Any:
        span = _create_span(
            self.method,
            context.invocation_metadata(),
            constants.GRPC_METHOD_KIND_CLIENT_STREAMING,
        )
        return _wrap_unary_response(self.__wrapped__.stream_unary, request_iterator, context, span)

    def stream_stream(self, request_iterator: Iterable[Any], context: grpc.ServicerContext) -> Iterable[Any]:
        span = _create_span(
            self.method,
            context.invocation_metadata(),
            constants.GRPC_METHOD_KIND_BIDI_STREAMING,
        )
        for response in _wrap_stream_response(self.__wrapped__.stream_stream, request_iterator, context, span):
            yield response


TracedRpcMethodHandlerType = Union[
    _TracedAsyncGenRpcMethodHandler, _TracedCoroRpcMethodHandler, _TracedRpcMethodHandler
]


class _ServerInterceptor(aio.ServerInterceptor):  # type: ignore[misc]
    def __init__(
        self,
        interceptor_function: Callable[
            [Continuation, grpc.HandlerCallDetails], Awaitable[Union[TracedRpcMethodHandlerType, None]]
        ],
    ) -> None:
        self._fn = interceptor_function

    # grpc documents that this may return None, and it accepts any object with the handler attributes.
    async def intercept_service(  # ty: ignore[incompatible-method-override]
        self,
        continuation: Continuation,
        handler_call_details: grpc.HandlerCallDetails,
    ) -> Union[TracedRpcMethodHandlerType, None]:
        return await self._fn(continuation, handler_call_details)
