import asyncio
from collections.abc import Awaitable
import functools
from typing import Callable
from typing import Optional
from typing import TypeVar
from typing import Union

import grpc
from grpc import aio
from grpc.aio._typing import RequestIterableType
from grpc.aio._typing import RequestType
from grpc.aio._typing import ResponseIterableType
from grpc.aio._typing import ResponseType

from ddtrace import config
from ddtrace._trace.grpc_span_events import publish_client_span
from ddtrace.constants import _SPAN_MEASURED_KEY
from ddtrace.constants import ERROR_MSG
from ddtrace.constants import ERROR_TYPE
from ddtrace.constants import SPAN_KIND
from ddtrace.contrib import trace_utils
from ddtrace.contrib.internal.grpc import constants
from ddtrace.contrib.internal.grpc import utils
from ddtrace.contrib.internal.trace_utils import set_service_and_source
from ddtrace.ext import SpanKind
from ddtrace.ext import SpanTypes
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.logger import get_logger
from ddtrace.internal.schema import schematize_url_operation
from ddtrace.internal.schema.span_attribute_schema import SpanDirection
from ddtrace.propagation.http import HTTPPropagator
from ddtrace.trace import Span
from ddtrace.trace import tracer


log = get_logger(__name__)

_UnaryResponseCallT = TypeVar("_UnaryResponseCallT", aio.StreamUnaryCall, aio.UnaryUnaryCall)


def create_aio_client_interceptors(host: str, port: int) -> tuple[aio.ClientInterceptor, ...]:
    return (
        _UnaryUnaryClientInterceptor(host, port),
        _UnaryStreamClientInterceptor(host, port),
        _StreamUnaryClientInterceptor(host, port),
        _StreamStreamClientInterceptor(host, port),
    )


def _handle_add_callback(call: aio.Call, callback: Callable[[aio.Call], None]) -> None:
    try:
        call.add_done_callback(callback)
    except NotImplementedError:
        # add_done_callback is not implemented in UnaryUnaryCallResponse
        # https://github.com/grpc/grpc/blob/c54c69dcdd483eba78ed8dbc98c60a8c2d069758/src/python/grpcio/grpc/aio/_interceptor.py#L1058
        # If callback is not called, we need to finish the span here
        callback(call)


def _done_callback_unary(span: Span, code: grpc.StatusCode, details: str) -> Callable[[aio.Call], None]:
    def func(call: aio.Call) -> None:
        try:
            span._set_attribute(constants.GRPC_STATUS_CODE_KEY, str(code))

            # Handle server-side error in unary response RPCs
            if code != grpc.StatusCode.OK:
                _handle_error(span, code, details)
        finally:
            span.finish()

    return func


_GRPC_AIO_ERROR_HANDLED = "_dd.grpc_aio.error_handled"
_GRPC_AIO_STREAM_ACTIVE = "_dd.grpc_aio.stream_active"
_GRPC_AIO_TERMINAL_PENDING = "_dd.grpc_aio.terminal_pending"


def _claim_stream_error(span: Span) -> bool:
    if span._get_ctx_item(_GRPC_AIO_ERROR_HANDLED):
        return False
    span._set_ctx_item(_GRPC_AIO_ERROR_HANDLED, True)
    return True


async def _finish_stream_terminal_state(
    call: aio.Call,
    span: Span,
    fallback_code: Union[grpc.StatusCode, None],
    fallback_details: Union[str, None],
) -> None:
    if span._get_ctx_item(_GRPC_AIO_STREAM_ACTIVE):
        span._set_ctx_item(_GRPC_AIO_TERMINAL_PENDING, True)
        return
    if not _claim_stream_error(span):
        return
    try:
        try:
            code = await call.code()
            details = await call.details()
            if isinstance(details, bytes):
                details = details.decode("utf-8", errors="ignore")
            else:
                details = str(details)
        except Exception:
            if fallback_code is None:
                log.warning("Unable to get async grpc terminal state.")
                return
            code = fallback_code
            details = fallback_details or ""

        if code == grpc.StatusCode.OK:
            span._set_attribute(constants.GRPC_STATUS_CODE_KEY, str(code))
        else:
            _set_error_attrs(span, str(code), details)
    finally:
        span.finish()


def _done_callback_stream(span: Span) -> Callable[[aio.Call], None]:
    def func(call: aio.Call) -> None:
        # gRPC can mark the call done and invoke this callback while
        # the stream iterator's `_raise_for_status()` is still building the
        # `AioRpcError` — i.e. before control reaches our `except aio.AioRpcError`
        # handler and `_handle_stream_rpc_error` has had a chance to set the ctx
        # flag. So the flag check alone is not sufficient: on any non-OK terminal
        # state we must also defer to the awaited handler, because parsing
        # `call.__repr__()` here returns the transport-level placeholder
        # ("Internal error from Core") and finishing flushes the span before the
        # handler can apply the authoritative `await call.code()` / `details()`.
        if span._get_ctx_item(_GRPC_AIO_ERROR_HANDLED):
            return
        if not call.done():
            log.warning("Grpc call has not completed, unable to set status code and details on span.")
            span.finish()
            return
        try:
            # we need to call __repr__ as we cannot call code() or details() since they are both async
            code, _details = utils._parse_rpc_repr_string(call.__repr__(), grpc)
        except ValueError:
            code, _details = None, None
        if code != grpc.StatusCode.OK:
            if span._get_ctx_item(_GRPC_AIO_STREAM_ACTIVE):
                # The iterator owns finalization while it is consuming the stream.
                # gRPC can invoke this callback before that iterator receives its
                # final AioRpcError, so remember the terminal state instead of
                # flushing a transient transport error from this callback.
                span._set_ctx_item(_GRPC_AIO_TERMINAL_PENDING, True)
                return
            # A stream may never be consumed, so no iterator-side handler may run.
            # Use async accessors for authoritative terminal details and let the
            # ctx flag prevent a race with iterator-side error handling.
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                log.warning("Unable to schedule async grpc terminal-state handling.")
                span.finish()
                return
            loop.create_task(_finish_stream_terminal_state(call, span, code, _details))
            return
        span._set_attribute(constants.GRPC_STATUS_CODE_KEY, str(code))
        span.finish()

    return func


def _handle_error(span: Span, code: grpc.StatusCode, details: str) -> None:
    span.error = 1
    span._set_attribute(ERROR_MSG, details)
    span._set_attribute(ERROR_TYPE, str(code))


def _set_error_attrs(span: Span, code_str: str, details: str) -> None:
    span.error = 1
    span._set_attribute(constants.GRPC_STATUS_CODE_KEY, code_str)
    span._set_attribute(ERROR_MSG, details)
    span._set_attribute(ERROR_TYPE, code_str)


def _handle_rpc_error(span: Span, rpc_error: aio.AioRpcError) -> None:
    code = str(rpc_error.code())
    span.error = 1
    span._set_attribute(constants.GRPC_STATUS_CODE_KEY, code)
    details = rpc_error.details()
    if isinstance(details, bytes):
        details = details.decode("utf-8", errors="ignore")
    else:
        details = str(details)
    span._set_attribute(ERROR_MSG, details)
    span._set_attribute(ERROR_TYPE, code)
    span.finish()


async def _handle_cancelled_error(call: aio.Call, span: Span) -> None:
    # Mark synchronously before awaiting so `_done_callback_stream` bails out if it
    # fires while we're suspended on `await call.code()` / `await call.details()`.
    # The done callback also defers on any non-OK terminal state, so this handler
    # is the sole owner of `span.finish()` for the cancelled path — wrap the body
    # in try/finally so the span is still finished if an await raises.
    if not _claim_stream_error(span):
        return
    try:
        code = await call.code()
        if code == grpc.StatusCode.OK:
            span._set_attribute(constants.GRPC_STATUS_CODE_KEY, str(code))
        else:
            _set_error_attrs(span, str(code), await call.details())
    finally:
        span.finish()


async def _handle_stream_rpc_error(span: Span, call: aio.Call, rpc_error: aio.AioRpcError) -> None:
    # rpc_error.details() can return the transport placeholder
    # "Internal error from Core" if trailers haven't been processed yet; awaiting
    # call.code()/details() blocks until the call is fully terminated and returns
    # the authoritative final state. Set the ctx flag synchronously before
    # awaiting so `_done_callback_stream` bails out if it fires while we're
    # suspended, instead of flushing the span with repr-derived tags.
    if not _claim_stream_error(span):
        return
    try:
        try:
            code = await call.code()
            details = await call.details()
        except Exception:
            code = rpc_error.code()
            details = rpc_error.details()
        if isinstance(details, bytes):
            details = details.decode("utf-8", errors="ignore")
        else:
            details = str(details)
        _set_error_attrs(span, str(code), details)
    finally:
        span.finish()


class _ClientInterceptor:
    def __init__(self, host: str, port: int) -> None:
        self._host = host
        self._port = port

    def _intercept_client_call(
        self, method_kind: str, client_call_details: aio.ClientCallDetails
    ) -> tuple[Span, aio.ClientCallDetails]:
        method_as_str = client_call_details.method.decode()
        span = tracer.trace(
            schematize_url_operation("grpc", protocol="grpc", direction=SpanDirection.OUTBOUND),
            span_type=SpanTypes.GRPC,
            resource=method_as_str,
        )
        set_service_and_source(span, trace_utils.ext_service(None, config.grpc_aio_client), config.grpc_aio_client)

        span._set_attribute(COMPONENT, config.grpc_aio_client.integration_name)

        # set span.kind to the type of operation being performed
        span._set_attribute(SPAN_KIND, SpanKind.CLIENT)

        span._set_attribute(_SPAN_MEASURED_KEY, 1)

        utils.set_grpc_method_meta(span, method_as_str, method_kind)
        utils.set_grpc_client_meta(span, self._host, self._port)
        span._set_attribute(constants.GRPC_SPAN_KIND_KEY, constants.GRPC_SPAN_KIND_VALUE_CLIENT)

        # propagate distributed tracing headers if available
        headers: dict[str, str] = {}
        if config.grpc_aio_client.distributed_tracing_enabled:
            HTTPPropagator.inject(span.context, headers)

        metadata = []
        if client_call_details.metadata is not None:
            metadata = list(client_call_details.metadata)
        metadata.extend(headers.items())
        if config.grpc_aio_client.distributed_tracing_enabled and config._propagation_style_inject:
            publish_client_span(span, method_as_str, metadata)

        client_call_details = aio.ClientCallDetails(
            client_call_details.method,
            client_call_details.timeout,
            metadata,
            client_call_details.credentials,
            client_call_details.wait_for_ready,
        )

        return span, client_call_details

    # NOTE: Since this function is executed as an async generator when the RPC is called,
    # `continuation` must be called before the RPC.
    async def _wrap_stream_response(
        self,
        call: Union[aio.StreamStreamCall, aio.UnaryStreamCall],
        span: Span,
    ) -> ResponseIterableType:
        span._set_ctx_item(_GRPC_AIO_STREAM_ACTIVE, True)
        try:
            async for response in call:
                # Consumers may stop iterating without closing the generator, so the
                # done callback must be able to finish the span while it is suspended.
                span._set_ctx_item(_GRPC_AIO_STREAM_ACTIVE, False)
                if span._get_ctx_item(_GRPC_AIO_TERMINAL_PENDING) and not span._get_ctx_item(_GRPC_AIO_ERROR_HANDLED):
                    await _finish_stream_terminal_state(call, span, None, None)
                yield response
                span._set_ctx_item(_GRPC_AIO_STREAM_ACTIVE, True)
        except StopAsyncIteration:
            # Callback will handle span finishing
            raise
        except aio.AioRpcError as rpc_error:
            # NOTE: We can also handle the error in done callbacks, but capturing
            # error tags here means we hold onto the call object and can read its
            # authoritative final state instead of rpc_error's racy snapshot.
            await _handle_stream_rpc_error(span, call, rpc_error)
            raise
        except asyncio.CancelledError:
            # NOTE: We can't handle the cancelled error in done callbacks
            # because they cannot handle awaitable functions.
            await _handle_cancelled_error(call, span)
            raise
        finally:
            span._set_ctx_item(_GRPC_AIO_STREAM_ACTIVE, False)
            if span._get_ctx_item(_GRPC_AIO_TERMINAL_PENDING) and not span._get_ctx_item(_GRPC_AIO_ERROR_HANDLED):
                await _finish_stream_terminal_state(call, span, None, None)

    # NOTE: `continuation` must be called inside of this function to catch exceptions.
    async def _wrap_unary_response(
        self,
        continuation: Callable[[], Awaitable[_UnaryResponseCallT]],
        span: Span,
    ) -> _UnaryResponseCallT:
        call: Optional[_UnaryResponseCallT] = None
        try:
            call = await continuation()
            code = await call.code()
            details = await call.details()
            # NOTE: As both `code` and `details` are available after the RPC is done (= we get `call` object),
            # and we can't call awaitable functions inside the non-async callback,
            # there is no other way but to register the callback here.
            _handle_add_callback(call, _done_callback_unary(span, code, details))
            return call
        except aio.AioRpcError as rpc_error:
            # NOTE: `AioRpcError` is raised in `await continuation(...)`
            # and `call` object is not assigned yet in that case.
            # So we can't handle the error in done callbacks.
            _handle_rpc_error(span, rpc_error)
            raise
        except asyncio.CancelledError:
            if call is None:
                _set_error_attrs(span, str(grpc.StatusCode.CANCELLED), "Locally cancelled by application!")
                span.finish()
            else:
                call.cancel()
                await _handle_cancelled_error(call, span)
            raise


class _UnaryUnaryClientInterceptor(aio.UnaryUnaryClientInterceptor, _ClientInterceptor):  # type: ignore[misc]
    async def intercept_unary_unary(
        self,
        continuation: Callable[[aio.ClientCallDetails, RequestType], Awaitable[aio.UnaryUnaryCall]],
        client_call_details: aio.ClientCallDetails,
        request: RequestType,
    ) -> Union[aio.UnaryUnaryCall, ResponseType]:
        if utils.is_otlp_export(client_call_details.method):
            return await continuation(client_call_details, request)

        span, client_call_details = self._intercept_client_call(
            constants.GRPC_METHOD_KIND_UNARY,
            client_call_details,
        )
        continuation_with_args = functools.partial(continuation, client_call_details, request)
        return await self._wrap_unary_response(continuation_with_args, span)


class _UnaryStreamClientInterceptor(aio.UnaryStreamClientInterceptor, _ClientInterceptor):  # type: ignore[misc]
    # grpc annotates `continuation` as returning the call, but it returns an awaitable of the call.
    async def intercept_unary_stream(  # ty: ignore[incompatible-method-override]
        self,
        continuation: Callable[[aio.ClientCallDetails, RequestType], Awaitable[aio.UnaryStreamCall]],
        client_call_details: aio.ClientCallDetails,
        request: RequestType,
    ) -> Union[aio.UnaryStreamCall, ResponseIterableType]:
        span, client_call_details = self._intercept_client_call(
            constants.GRPC_METHOD_KIND_SERVER_STREAMING,
            client_call_details,
        )
        call = await continuation(client_call_details, request)
        _handle_add_callback(call, _done_callback_stream(span))
        return self._wrap_stream_response(call, span)


class _StreamUnaryClientInterceptor(aio.StreamUnaryClientInterceptor, _ClientInterceptor):  # type: ignore[misc]
    # grpc annotates `continuation` as returning the call, but it returns an awaitable of the call.
    async def intercept_stream_unary(  # ty: ignore[incompatible-method-override]
        self,
        continuation: Callable[[aio.ClientCallDetails, RequestIterableType], Awaitable[aio.StreamUnaryCall]],
        client_call_details: aio.ClientCallDetails,
        request_iterator: RequestIterableType,
    ) -> aio.StreamUnaryCall:
        span, client_call_details = self._intercept_client_call(
            constants.GRPC_METHOD_KIND_CLIENT_STREAMING,
            client_call_details,
        )
        continuation_with_args = functools.partial(continuation, client_call_details, request_iterator)
        return await self._wrap_unary_response(continuation_with_args, span)


class _StreamStreamClientInterceptor(aio.StreamStreamClientInterceptor, _ClientInterceptor):  # type: ignore[misc]
    # grpc annotates `continuation` as returning the call, but it returns an awaitable of the call.
    async def intercept_stream_stream(  # ty: ignore[incompatible-method-override]
        self,
        continuation: Callable[[aio.ClientCallDetails, RequestIterableType], Awaitable[aio.StreamStreamCall]],
        client_call_details: aio.ClientCallDetails,
        request_iterator: RequestIterableType,
    ) -> Union[aio.StreamStreamCall, ResponseIterableType]:
        span, client_call_details = self._intercept_client_call(
            constants.GRPC_METHOD_KIND_BIDI_STREAMING,
            client_call_details,
        )
        call = await continuation(client_call_details, request_iterator)
        _handle_add_callback(call, _done_callback_stream(span))
        return self._wrap_stream_response(call, span)
