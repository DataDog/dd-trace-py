from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sized
from http import HTTPStatus
import sys
from typing import TYPE_CHECKING
from typing import Any
from typing import Callable
from typing import Iterable
from typing import Optional
from typing import cast

from ddtrace._trace.events import TracingEvent
from ddtrace._trace.http_tags import set_instrumentation_resource
from ddtrace.contrib._events.web_framework import WebFrameworkResponseStartedEvent
from ddtrace.contrib._events.wsgi import WSGIRequestEvent
from ddtrace.internal.compat import ExcInfoType
from ddtrace.internal.schema.span_attribute_schema import SpanDirection
from ddtrace.internal.span_bus import find_span_on_context
from ddtrace.internal.span_bus import span_from_context


if TYPE_CHECKING:  # pragma: no cover
    from ddtrace.internal.settings.integration import IntegrationConfig
    from ddtrace.trace import Span
    from ddtrace.trace import Tracer

from urllib.parse import quote
from urllib.parse import unquote_to_bytes

from ddtrace import config
from ddtrace.constants import SPAN_KIND
from ddtrace.contrib.internal import trace_utils
from ddtrace.ext import SpanKind
from ddtrace.ext import SpanTypes
from ddtrace.internal import core
from ddtrace.internal.blocking import BlockingSection
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.logger import get_logger
from ddtrace.internal.schema import schematize_url_operation
from ddtrace.internal.utils import Block_config
from ddtrace.internal.utils import get_blocked
from ddtrace.internal.utils.deprecations import DDTraceDeprecationWarning
from ddtrace.internal.utils.deprecations import deprecate
from ddtrace.propagation._utils import from_wsgi_header
from ddtrace.propagation.http import HTTPPropagator


log = get_logger(__name__)

propagator = HTTPPropagator

config._add(
    "wsgi",
    dict(
        _default_service="wsgi",
        distributed_tracing=True,
    ),
)


def get_version() -> str:
    return ""


def _supported_versions() -> dict[str, str]:
    return {"wsgi": "*"}


_RESPONSE_ITERABLE_SLOTS = (
    "__wrapped__",
    "_iterator",
    "_on_complete",
    "_completed",
    "_closed",
    "_iterable",
)


class _WSGIResponseIterable:
    """Report response completion without owning tracing or security resources."""

    __slots__ = _RESPONSE_ITERABLE_SLOTS

    def __init__(
        self,
        wrapped: Iterable[Any],
        on_complete: Callable[[ExcInfoType], None],
        wrapped_is_iterator: bool = False,
    ) -> None:
        # PERF: set slots directly; __setattr__ forwards other names to the wrapped object.
        _set = object.__setattr__
        iterator = iter(wrapped)
        _set(self, "_iterator", iterator)
        _set(self, "__wrapped__", wrapped if wrapped_is_iterator else iterator)
        _set(self, "_on_complete", on_complete)
        _set(self, "_completed", False)
        _set(self, "_closed", False)
        # PEP 3333 requires calling close() on the iterable the application returned,
        # which differs from the iterator when its __iter__ returns a new object.
        _set(self, "_iterable", wrapped)

    def __iter__(self) -> _WSGIResponseIterable:
        return self

    def __next__(self) -> Any:
        # PERF: no completed check per chunk; an exhausted or closed iterator raises
        # StopIteration again, and _complete only reports the first completion.
        try:
            return next(self._iterator)
        except StopIteration:
            self._complete()
            raise
        except Exception:
            self._complete(sys.exc_info())
            raise
        except BaseException:
            # Shutdown signals such as GreenletExit, SystemExit and KeyboardInterrupt
            # end the response without marking it as an error.
            self._complete()
            raise

    def close(self) -> None:
        if self._closed:
            return
        object.__setattr__(self, "_closed", True)
        exc_info: ExcInfoType = (None, None, None)
        try:
            # Look up close() only now: an iterable may add it once streaming starts.
            iterable = self._iterable
            close = getattr(iterable, "close", None)
            # The iterator is closed only when the iterable has no close(). The iterable's
            # close() may already close it, and closing a generator forwards to any source
            # it delegates to, so closing both could reach that source twice.
            if close is None and (iterator := self._iterator) is not iterable:
                close = getattr(iterator, "close", None)
            if close is not None:
                close()
        except Exception:
            # As in __next__, only exceptions mark the response as an error.
            exc_info = sys.exc_info()
            raise
        finally:
            self._complete(exc_info)

    def _complete(self, exc_info: ExcInfoType = (None, None, None)) -> None:
        if not self._completed:
            object.__setattr__(self, "_completed", True)
            # Drop the callback before running it: outer middleware may keep this wrapper alive,
            # and the callback holds the request contexts and WSGI environ.
            on_complete = self._on_complete
            object.__setattr__(self, "_on_complete", None)
            on_complete(exc_info)

    @property  # type: ignore[misc]
    def __class__(self) -> type[Any]:
        return self.__wrapped__.__class__

    def __getattr__(self, name: str) -> Any:
        if name == "__len__":
            # WSGI iterables must not expose the wrapped object's length.
            raise AttributeError("__len__ is not supported")
        return getattr(self.__wrapped__, name)

    def __setattr__(self, name: str, value: Any) -> None:
        # Subclasses declare no slots of their own, so check the base class slots.
        if name in _RESPONSE_ITERABLE_SLOTS:
            object.__setattr__(self, name, value)
        else:
            setattr(self.__wrapped__, name, value)

    def __delattr__(self, name: str) -> None:
        if name in _RESPONSE_ITERABLE_SLOTS:
            object.__delattr__(self, name)
        else:
            delattr(self.__wrapped__, name)


class _WSGISizedResponseIterable(_WSGIResponseIterable):
    """Forward __len__ and __bool__ for sized wsgi.file_wrapper responses; other iterables keep hiding __len__."""

    __slots__ = ()

    def __len__(self) -> int:
        return len(cast(Sized, self.__wrapped__))

    def __bool__(self) -> bool:
        return bool(self.__wrapped__)


def _wrap_response(
    environ: Mapping[str, Any],
    response: Iterable[Any],
    on_complete: Callable[[ExcInfoType], None],
    app_is_iterator: bool,
) -> _WSGIResponseIterable:
    # Servers detect wsgi.file_wrapper responses with isinstance() and then use them directly
    # (Waitress calls len(); Gunicorn uses sendfile and closes the wrapper), so the wrapper
    # itself must stay the wrapped object rather than its iterator.
    file_wrapper = environ.get("wsgi.file_wrapper")
    is_file_wrapper = isinstance(file_wrapper, type) and isinstance(response, file_wrapper)
    if is_file_wrapper and callable(getattr(type(response), "__len__", None)):
        return _WSGISizedResponseIterable(response, on_complete, wrapped_is_iterator=True)
    return _WSGIResponseIterable(response, on_complete, app_is_iterator or is_file_wrapper)


def _format_wsgi_status(status: int) -> str:
    """Return the status line PEP 3333 requires: a bare code is not valid."""
    try:
        return f"{status} {HTTPStatus(status).phrase}"
    except ValueError:
        return f"{status} Blocked"


def _close_response(response: Iterable[Any]) -> None:
    """Close a response that the server never receives. Looking up close() runs application code too."""
    try:
        if (close := getattr(response, "close", None)) is not None:
            close()
    except Exception:
        log.debug("Failed to close a discarded WSGI response", exc_info=True)


class _DDWSGIMiddlewareBase:
    """Base WSGI middleware class.

    :param application: The WSGI application to apply the middleware to.
    :param tracer: [Deprecated] Global tracer will be used instead.
    :param int_config: Integration specific configuration object.
    :param app_is_iterator: Boolean indicating whether the wrapped app is a Python iterator
    """

    def __init__(
        self,
        application: Callable[..., Iterable[Any]],
        tracer: Optional[Tracer],
        int_config: IntegrationConfig,
        app_is_iterator: bool = False,
    ) -> None:
        if tracer is not None:
            deprecate(
                "The tracer parameter is deprecated",
                message="The global tracer will be used instead.",
                category=DDTraceDeprecationWarning,
                removal_version="5.0.0",
            )
        self.app = application
        self._config = int_config
        self.app_is_iterator = app_is_iterator

    def _blocked_response(self, block: Block_config) -> tuple[str, list[tuple[str, str]], bytes]:
        """Return the status line, headers and body served instead of the application's response."""
        result = core.dispatch_with_results(  # ast-grep-ignore: core-dispatch-with-results
            "wsgi.block.started", (block,)
        ).status_headers_content
        status, headers, content = result.value if result else (403, [], b"")
        return _format_wsgi_status(status), headers, content

    def _start_blocked_response(
        self, ctx: core.ExecutionContext[Any], start_response: Callable[..., Any], block: Block_config
    ) -> tuple[Any, list[tuple[str, str]], bytes]:
        """Send the status and headers of a block. Return what start_response returns, the headers and the body."""
        status, headers, content = self._blocked_response(block)
        if ctx.event.response_status_code is None:
            write = start_response(status, headers)
        else:
            # PEP 3333: replacing the headers that the application already set needs exc_info, which the server raises
            # if it already sent them.
            exc = RuntimeError("Request blocked")
            try:
                write = start_response(status, headers, (type(exc), exc, None))
            finally:
                # Once raised, its traceback refers to this frame.
                del exc
        # Only now is it the response that the client gets.
        core.dispatch("wsgi.block.served", (ctx, construct_url, status, headers))
        return write, headers, content

    @property
    def _request_span_name(self) -> str:
        "Returns the name of a request span. Example: `flask.request`"
        raise NotImplementedError

    @property
    def _application_span_name(self) -> str:
        "Returns the name of an application span. Example: `flask.application`"
        raise NotImplementedError

    @property
    def _response_span_name(self) -> str:
        "Returns the name of a response span. Example: `flask.response`"
        raise NotImplementedError

    def _request_event_fields(self, environ: dict[str, Any]) -> dict[str, Any]:
        """Request metadata for WSGIRequestEvent; subclasses that tag the request themselves leave it empty."""
        return {
            "request_method": "",
            "request_url": "",
            "query": None,
            # Middlewares that wrap start_response themselves (Flask) tag the response in that hook.
            "tag_response_on_start": not hasattr(self, "_wrapped_start_response"),
        }

    def __call__(self, environ: dict[str, Any], start_response: Callable[..., Any]) -> _WSGIResponseIterable:
        # Publish before the root span so request-start listeners run ahead of it.
        trace_utils.dispatch_wsgi_web_request_starting(environ)
        headers = get_request_headers(environ)
        event = WSGIRequestEvent(
            component=self._config.integration_name,
            integration_config=self._config,
            http_operation=getattr(self, "_request_call_name", None) or self._request_span_name,
            request_headers=headers,
            distributed_request_headers=environ,
            headers_case_sensitive=True,
            service=trace_utils.int_service(None, self._config),
            activate_distributed_headers=True,
            **self._request_event_fields(environ),
            measured=False,
        )
        ctx = core.context_with_event(event, dispatch_end_event=False)
        # Span processors consume these values synchronously during subscriber span creation.
        ctx.set_items(
            {
                "remote_addr": environ.get("REMOTE_ADDR"),
                "distributed_headers": environ,
                "environ": environ,
                "middleware": self,
                "span_key": "req_span",
            }
        )
        original_start_response = start_response

        def record_response(status: str, response_headers: list[tuple[str, str]]) -> None:
            # Observe the final response after framework/security adaptations.
            try:
                event.response_status_code = int(status.split(" ", 1)[0])
                if event.tag_response_on_start:
                    # Header pairs are tagged as given; converting them here would let malformed headers
                    # skip the status tagging below.
                    event.response_headers = cast(Mapping[str, str], response_headers)
                    core.dispatch_event(WebFrameworkResponseStartedEvent(context=ctx))
            except Exception:
                log.debug("Failed to collect WSGI response metadata", exc_info=True)

        def report_start_response(
            status: str, response_headers: list[tuple[str, str]], *args: Any, **kwargs: Any
        ) -> Any:
            # The server refuses to replace a response that it already sent, which then stays the final one.
            is_replacement = event.response_status_code is not None
            if not is_replacement:
                record_response(status, response_headers)
            try:
                write = original_start_response(status, response_headers, *args, **kwargs)
            finally:
                # The traceback of an exc_info that the server raises refers to this frame.
                del args, kwargs
            if is_replacement:
                record_response(status, response_headers)
            return write

        start_response = report_start_response
        closing_iterable = ()
        application_exc_info: ExcInfoType = (None, None, None)
        response_ctx: Optional[core.ExecutionContext[TracingEvent]] = None

        def complete(exc_info: ExcInfoType) -> None:
            try:
                if response_ctx is not None:
                    response_ctx.dispatch_ended_event(*exc_info)
            finally:
                # Response failures belong to the response span only.
                ctx.dispatch_ended_event()

        with ctx:
            try:
                ctx.set_item("wsgi.construct_url", construct_url)

                stop_iteration_exception = None

                if block := get_blocked():
                    _, _, content = self._start_blocked_response(ctx, start_response, block)
                    closing_iterable = [content]
                else:
                    core.dispatch("wsgi.request.prepare", (ctx, start_response))
                    # The callback closes over this context; keeping it in the context would form a
                    # reference cycle that holds the environ and spans until cyclic garbage collection.
                    intercept_start_response = ctx.find_item("intercept_start_response")
                    ctx.discard_local_item("intercept_start_response")
                    section = BlockingSection(ctx)
                    try:
                        with section:
                            closing_iterable = self.app(environ, intercept_start_response)
                        if block := section.block:
                            _, _, content = self._start_blocked_response(ctx, start_response, block)
                            closing_iterable = [content]
                        elif block := get_blocked():
                            # Blocked by start_response or by a nested middleware, which already sent the status and
                            # headers.
                            _, _, content = self._blocked_response(block)
                            replaced, closing_iterable = closing_iterable, [content]
                            _close_response(replaced)
                    except StopIteration as e:
                        """
                        WSGI frameworks emit `StopIteration` when closing connections
                        with Gunicorn as part of their standard workflow.  We don't want to mark
                        these as errors for the UI since they are standard and expected
                        to be caught later.

                        Here we catch the exception and close out the request/app spans through the non-error
                        handling pathways.
                        """
                        stop_iteration_exception = e
                    except BaseException:
                        core.dispatch("wsgi.app.exception", (ctx,))
                        raise
                    else:
                        core.dispatch("wsgi.app.success", (ctx, closing_iterable))

                modifier = getattr(self, "_response_call_modifier", None) or self._response_span_modifier
                # The response span keeps the request span as its parent, has no type or kind,
                # and is not measured. Passing the request span's service keeps the service and
                # service source the response span would inherit from it. Completion does not
                # resolve it again, so changes made while the response streams survive.
                request_span = find_span_on_context(ctx)
                response_ctx = core.context_with_event(
                    TracingEvent.create(
                        component=self._config.integration_name,
                        integration_config=self._config,
                        operation_name=getattr(self, "_response_call_name", None) or self._response_span_name,
                        span_type="",
                        span_kind="",
                        use_active_context=False,
                        distributed_context=request_span,
                        service=request_span.service if request_span is not None else None,
                        measured=False,
                        resolve_service_on_end=False,
                    ),
                    dispatch_end_event=False,
                )
                with response_ctx:
                    # After a disconnect there is no response to modify; the spans finish below.
                    if stop_iteration_exception is None:
                        modifier(span_from_context(response_ctx), closing_iterable)
                        response = _wrap_response(environ, closing_iterable, complete, self.app_is_iterator)
            except BaseException:
                # Failures before the iterable is returned also belong to the request span.
                application_exc_info = sys.exc_info()
                try:
                    if response_ctx is not None:
                        # A server closing the response early raises GeneratorExit; that is not an error.
                        response_ctx.dispatch_ended_event(
                            *((None, None, None) if application_exc_info[0] is GeneratorExit else application_exc_info)
                        )
                finally:
                    ctx.dispatch_ended_event(*application_exc_info)
                # The server never receives an iterable to close, so close the application's response here.
                # A failure to do so must not hide the original one.
                _close_response(closing_iterable)
                raise
            else:
                if stop_iteration_exception:
                    # Close the request and app spans without treating socket closure as an error.
                    core.dispatch("wsgi.app.success", (ctx, closing_iterable))
                    complete((None, None, None))
                    raise stop_iteration_exception
                return response
            finally:
                # Security analysis ends at application return, before deferred response iteration.
                try:
                    core.dispatch("wsgi.application.returned", (ctx, application_exc_info))
                finally:
                    application_exc_info = (None, None, None)
        # The request context suppresses no exceptions, so every path above returns or raises.
        raise RuntimeError("WSGI request context suppressed an exception")

    def _traced_start_response(
        self,
        start_response: Callable,
        request_span: Span,
        app_span: Span,
        status: str,
        environ: dict,
        exc_info: Any = None,
    ) -> None:
        """sets the status code on a request span when start_response is called"""
        with core.context_with_data(
            "wsgi.response",
            middleware=self,
            request_span=request_span,
            parent_call=app_span,
            status=status,
            environ=environ,
            span_type=SpanTypes.WEB,
            service=trace_utils.int_service(None, self._config),
            start_span=False,
            tags={COMPONENT: self._config.integration_name, SPAN_KIND: SpanKind.SERVER},
        ):
            return start_response(status, environ, exc_info)

    def _request_span_modifier(self, req_span: Span, environ: dict, parsed_headers: Optional[dict] = None) -> None:
        """Implement to modify span attributes on the request_span"""

    def _application_span_modifier(self, app_span: Span, environ: dict, result: Iterable) -> None:
        """Implement to modify span attributes on the application_span"""

    def _response_span_modifier(self, resp_span: Span, response: Iterable[Any]) -> None:
        """Implement to modify span attributes on the request_span"""


def construct_url(environ):
    """
    https://www.python.org/dev/peps/pep-3333/#url-reconstruction
    """
    url = environ["wsgi.url_scheme"] + "://"

    if environ.get("HTTP_HOST"):
        url += environ["HTTP_HOST"]
    else:
        url += environ["SERVER_NAME"]

        if environ["wsgi.url_scheme"] == "https":
            if environ["SERVER_PORT"] != "443":
                url += ":" + environ["SERVER_PORT"]
        else:
            if environ["SERVER_PORT"] != "80":
                url += ":" + environ["SERVER_PORT"]

    # SCRIPT_NAME composition with RAW_URI / REQUEST_URI is subtle. Two distinct
    # WSGI flows put a non-empty SCRIPT_NAME in environ:
    #   1. werkzeug DispatcherMiddleware (and similar in-process mounts) set
    #      SCRIPT_NAME to the mount prefix AND the original (pre-strip) request
    #      line is preserved in RAW_URI / REQUEST_URI. PATH_INFO is the
    #      post-strip remainder, so RAW_URI == SCRIPT_NAME + PATH_INFO.
    #      Prepending SCRIPT_NAME on top would double the mount prefix
    #      (e.g. /admin/admin/...).
    #   2. A reverse proxy (or upstream WSGI server) strips a path prefix before
    #      handing the request off, exposing only the post-strip path in
    #      RAW_URI / REQUEST_URI; PATH_INFO matches RAW_URI. SCRIPT_NAME carries
    #      the prefix that was stripped, so RAW_URI != SCRIPT_NAME + PATH_INFO
    #      (the two differ by exactly the missing prefix). Skipping SCRIPT_NAME
    #      would lose the prefix from the reported URL — including the case
    #      where the post-strip path coincidentally starts with the mount
    #      segment (public URL ``/api/api/users``, RAW_URI ``/api/users``).
    # Disambiguate by computing the canonical PEP-3333 concatenation
    # ``SCRIPT_NAME + PATH_INFO`` and comparing it against the raw URI's path
    # component. Equal → case (1), don't prepend. Different → case (2), prepend.
    # The PATH_INFO fallback path always prepends SCRIPT_NAME because PATH_INFO
    # is the stripped value in both flows.
    script_name = environ.get("SCRIPT_NAME") or ""
    path_info = environ.get("PATH_INFO") or ""
    raw = environ.get("RAW_URI") or environ.get("REQUEST_URI") or ""
    if raw:
        if script_name and not _raw_uri_already_includes_script_name(raw, script_name, path_info):
            url += quote(script_name)
        url += raw
        # on old versions of wsgi, the raw uri does not include the query string
        if environ.get("QUERY_STRING") and "?" not in raw:
            url += "?" + environ["QUERY_STRING"]
    else:
        url += quote(script_name)
        url += quote(path_info)
        if environ.get("QUERY_STRING"):
            url += "?" + environ["QUERY_STRING"]

    return url


def _raw_uri_already_includes_script_name(raw: str, script_name: str, path_info: str) -> bool:
    """Return True iff ``raw`` already includes ``script_name`` (the
    DispatcherMiddleware / in-process-mount case), so the caller should not
    prepend it a second time.

    The canonical PEP-3333 reconstruction of the request path is
    ``SCRIPT_NAME + PATH_INFO``. In an in-process mount, ``RAW_URI`` (the
    pre-strip request line) matches that concatenation. In a reverse-proxy
    strip, ``RAW_URI`` matches ``PATH_INFO`` alone (the prefix was stripped
    upstream and is not in the raw line) — even when ``PATH_INFO`` happens to
    start with the same first segment as ``SCRIPT_NAME``, which a naive
    boundary check on ``RAW_URI`` alone could not distinguish.

    ``SCRIPT_NAME == "/"`` is a degenerate root-mount form: there's no real
    prefix to inject, so we treat it as "already included" to avoid producing
    a leading double slash.

    If ``PATH_INFO`` is empty we fall back to a path-boundary check on the raw
    URI; this preserves DispatcherMiddleware correctness in legacy WSGI
    environs that don't set ``PATH_INFO``, at the cost of regressing the
    reverse-proxy-with-overlap case which is rare in practice and undetectable
    without ``PATH_INFO``.
    """
    sn = script_name.rstrip("/")
    if not sn:
        # script_name was "" (caller already gates on this) or "/" — nothing to prepend
        return True
    raw_path = raw.split("?", 1)[0].split("#", 1)[0]
    if path_info:
        # PATH_INFO and SCRIPT_NAME are WSGI-decoded strings (PEP-3333), but
        # RAW_URI / REQUEST_URI are the original percent-encoded request line.
        # Decode the raw path before comparing so benign encoding differences
        # (e.g. ``%20`` vs literal space) don't flip the decision and cause an
        # accidental double-prefix. Use ``unquote_to_bytes`` + ``latin-1`` —
        # the byte-exact lossless round-trip PEP-3333 prescribes for environ
        # strings — instead of ``unquote``'s default UTF-8/replace, which can
        # turn a stray ``%FF`` into ``�`` and silently mismatch a PATH_INFO
        # that the WSGI server passed through as latin-1.
        try:
            decoded_raw_path = unquote_to_bytes(raw_path).decode("latin-1")
        except Exception:
            decoded_raw_path = raw_path
        return decoded_raw_path == sn + path_info
    # Fallback: PATH_INFO is empty / missing. Use a path-segment-boundary check
    # — DispatcherMiddleware-correct, but the reverse-proxy-with-overlap case
    # is unrecoverable here without PATH_INFO. ``?`` and ``#`` aren't possible
    # in ``raw_path`` since we've split them off above.
    if not raw_path.startswith(sn):
        return False
    rest = raw_path[len(sn) :]
    return rest == "" or rest[0] == "/"


def get_request_headers(environ: Mapping[str, str]) -> dict[str, str]:
    """
    Manually grab the request headers from the environ dictionary.
    """
    request_headers: dict[str, str] = {}
    for key in environ.keys():
        if key.startswith("HTTP_"):
            name = from_wsgi_header(key)
            if name:
                request_headers[name] = environ[key]
    return request_headers


def default_wsgi_span_modifier(span, environ):
    # OTel span names never use the raw path.
    if not config._otel_trace_semantics_enabled:
        set_instrumentation_resource(span, "{} {}".format(environ["REQUEST_METHOD"], environ["PATH_INFO"]))


class DDWSGIMiddleware(_DDWSGIMiddlewareBase):
    """WSGI middleware providing tracing around an application.

    :param application: The WSGI application to apply the middleware to.
    :param tracer: [Deprecated] Global tracer will be used.
    :param span_modifier: "Span" modifier that can add tags to the root span.
                            Defaults to using the request method and url in the resource.
    :param app_is_iterator: Boolean indicating whether the wrapped WSGI app is a Python iterator
    """

    _request_span_name = schematize_url_operation("wsgi.request", protocol="http", direction=SpanDirection.INBOUND)
    _application_span_name = "wsgi.application"
    _response_span_name = "wsgi.response"

    def __init__(
        self,
        application: Callable[..., Iterable[Any]],
        tracer: Optional[Tracer] = None,
        span_modifier: Optional[Callable[[Span, dict[str, str]], None]] = default_wsgi_span_modifier,
        app_is_iterator: bool = False,
    ) -> None:
        super().__init__(application, tracer, config.wsgi, app_is_iterator=app_is_iterator)
        self.span_modifier = span_modifier

    def _traced_start_response(self, start_response, request_span, app_span, status, environ, exc_info=None):
        with (
            core.context_with_data(
                "wsgi.response",
                middleware=self,
                request_span=request_span,
                parent_call=app_span,
                status=status,
                environ=environ,
                span_type=SpanTypes.WEB,
                span_name="wsgi.start_response",
                service=trace_utils.int_service(None, self._config),
                start_span=True,
                tags={COMPONENT: self._config.integration_name, SPAN_KIND: SpanKind.SERVER},
                integration_config=self._config,
            ) as ctx,
            span_from_context(ctx),
        ):
            return start_response(status, environ, exc_info)

    def _request_event_fields(self, environ):
        # WebFrameworkRequestSubscriber tags these when the span starts, before span_modifier
        # runs, and does not tag them again at completion, so the modifier's changes survive.
        return {
            "request_method": environ.get("REQUEST_METHOD") or "",
            "request_url": construct_url(environ),
            "query": environ.get("QUERY_STRING"),
            "tag_request_on_start": True,
            "tag_response_on_start": True,
        }

    def _request_span_modifier(self, req_span, environ, parsed_headers=None):
        if self.span_modifier:
            # A failing user modifier must not stop request preparation (the app span and the
            # traced start_response are set up after this call).
            try:
                self.span_modifier(req_span, environ)
            except Exception:
                if config._raise:
                    raise
                log.debug("Failed to apply WSGI span modifier", exc_info=True)

    def _response_span_modifier(self, resp_span, response):
        core.dispatch("wsgi.response.prepared", (resp_span, response))
