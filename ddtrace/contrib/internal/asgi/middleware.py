from collections.abc import Mapping
from collections.abc import MutableMapping
from functools import wraps
from typing import Any
from typing import Callable
from typing import Optional
from urllib import parse

from ddtrace import config
from ddtrace._trace.events import ServiceMode
from ddtrace._trace.http_tags import set_status_code_tag
from ddtrace.contrib._events.web_framework import WebFrameworkRequestEvent
from ddtrace.contrib._events.web_framework import blocked_response
from ddtrace.contrib._events.websocket import WebSocketMessageEvent
from ddtrace.contrib.internal import trace_utils
from ddtrace.contrib.internal.asgi.utils import bytes_to_str
from ddtrace.contrib.internal.asgi.utils import extract_headers
from ddtrace.contrib.internal.asgi.utils import guarantee_single_callable
from ddtrace.ext import SpanTypes
from ddtrace.ext import http
from ddtrace.internal import core
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal._exceptions import find_exception
from ddtrace.internal.compat import is_valid_ip
from ddtrace.internal.constants import HTTP_REQUEST_UPGRADED
from ddtrace.internal.core.events.exception import ContextExceptionEvent
from ddtrace.internal.core.events.web import WebRequestBodyEvent
from ddtrace.internal.core.events.web import WebRequestInspectEvent
from ddtrace.internal.core.events.web import WebRequestUpdateEvent
from ddtrace.internal.core.events.web import WebResponseBodyEvent
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings import env
from ddtrace.internal.settings._config import _get_config
from ddtrace.internal.span_bus import span_from_context
from ddtrace.internal.utils.deprecations import DDTraceDeprecationWarning
from ddtrace.internal.utils.deprecations import deprecate
from ddtrace.internal.utils.formats import asbool
from ddtrace.internal.utils.time import Time
from ddtrace.trace import Span


log = get_logger(__name__)

if env.get("DD_ASGI_TRACE_WEBSOCKET") is not None:
    log.warning(
        "DD_ASGI_TRACE_WEBSOCKET is deprecated and will be removed in a future version. "
        "Use DD_TRACE_WEBSOCKET_MESSAGES_ENABLED instead."
    )

config._add(
    "asgi",
    dict(
        service_name=config._get_service(default="asgi"),
        request_span_name="asgi.request",
        distributed_tracing=True,
        trace_asgi_websocket_messages=_get_config(
            "DD_TRACE_WEBSOCKET_MESSAGES_ENABLED",
            default=_get_config("DD_ASGI_TRACE_WEBSOCKET", default=True, modifier=asbool),
            modifier=asbool,
        ),
        asgi_websocket_messages_inherit_sampling=asbool(
            _get_config("DD_TRACE_WEBSOCKET_MESSAGES_INHERIT_SAMPLING", default=True)
        )
        and asbool(_get_config("DD_TRACE_WEBSOCKET_MESSAGES_SEPARATE_TRACES", default=True)),
        websocket_messages_separate_traces=asbool(
            _get_config("DD_TRACE_WEBSOCKET_MESSAGES_SEPARATE_TRACES", default=True)
        ),
        obfuscate_404_resource=asbool(_get_config("DD_ASGI_OBFUSCATE_404_RESOURCE", default=False)),
    ),
)

ASGI_VERSION = "asgi.version"
ASGI_SPEC_VERSION = "asgi.spec_version"
_DD_ROUTE_RESOURCE_RESOLVER = "route_resource_resolver"


def get_version() -> str:
    return ""


def _extract_versions_from_scope(scope: Mapping[str, Any], integration_config: Mapping[str, Any]) -> Mapping[str, str]:
    """
    Extract HTTP and ASGI version information from scope.
    """
    tags = {}

    http_version = scope.get("http_version")
    if http_version:
        tags[http.VERSION] = http_version

    scope_asgi = scope.get("asgi")

    if scope_asgi and "version" in scope_asgi:
        tags[ASGI_VERSION] = scope_asgi["version"]

    if scope_asgi and "spec_version" in scope_asgi:
        tags[ASGI_SPEC_VERSION] = scope_asgi["spec_version"]

    return tags


def _default_handle_exception_span(exc, span):
    """Default handler for exception for span"""
    set_status_code_tag(span, 500)


def span_from_scope(scope: Mapping[str, Any]) -> Optional[Span]:
    return scope.get("datadog", {}).get("request_spans", [None])[0]


def context_from_scope(scope: Mapping[str, Any]) -> Optional[core.ExecutionContext[WebFrameworkRequestEvent]]:
    """Return the request context of the span that span_from_scope returns, or None once that request ended."""
    contexts = scope.get("datadog", {}).get("request_contexts")
    if not contexts or contexts[0].ended:
        return None
    return contexts[0]


def _is_block_of_another_request(exc: BlockingException, scope: Mapping[str, Any]) -> bool:
    """Tell if the application was interrupted by the block of another request, whose body it was reading.

    A mounted application shares the "datadog" item of the scope of its parent, because it handles the same request.
    """
    if exc.request_context is None:
        return False
    return exc.request_context.get_item("scope").get("datadog") is not scope.get("datadog")


def _parse_response_cookies(response_headers: Mapping[str, str]) -> dict[str, str]:
    cookies = {}
    try:
        result = response_headers.get("set-cookie", "").split("=", maxsplit=1)
        if len(result) == 2:
            cookie_key, cookie_value = result
            cookies[cookie_key] = cookie_value
    except Exception:
        log.debug("failed to extract response cookies", exc_info=True)
    return cookies


def _call_route_resource_resolver(
    scope: Mapping[str, Any], ctx: core.ExecutionContext[WebFrameworkRequestEvent]
) -> None:
    route_resource_resolver = scope.get("datadog", {}).get(_DD_ROUTE_RESOURCE_RESOLVER)
    if route_resource_resolver is None:
        return
    try:
        route_resource_resolver(scope, ctx)
    except Exception:
        log.debug("failed to resolve route pattern for span resource", exc_info=True)


def _end_request(scope: Mapping[str, Any], ctx: core.ExecutionContext[WebFrameworkRequestEvent]) -> None:
    if ctx.ended:
        return
    contexts = scope.get("datadog", {}).get("request_contexts")
    if not contexts or len(contexts) == 1:
        ctx.dispatch_ended_event()
        return

    # Outer send wrappers return first. Preserve their response completion time
    # while waiting to end them after the inner wrapper.
    # If a child waits for scope exit, its queued parents wait there too.
    if ctx.event.finish_time is None:
        ctx.event.finish_time = Time.time()
    for request_ctx in reversed(contexts):
        if request_ctx.ended:
            continue
        if request_ctx.event.finish_time is None:
            break
        request_ctx.dispatch_ended_event()


class TraceMiddleware:
    """
    ASGI application middleware that traces HTTP and websocket requests.

    Provides distributed tracing for ASGI applications, including
    support for websocket connections with configurable message-level tracing.

    When websocket instrumentation is enabled, the middleware creates spans for:
    - websocket handshake (HTTP upgrade)
    - Individual message receive/send operations
    - Connection close events
    """

    default_ports = {"http": 80, "https": 443, "ws": 80, "wss": 443}

    def __init__(
        self,
        app,
        tracer=None,
        integration_config=config.asgi,
        handle_exception_span=_default_handle_exception_span,
        span_modifier=None,
    ):
        self.app = guarantee_single_callable(app)
        if tracer is not None:
            deprecate(
                "The tracer parameter is deprecated",
                message="The global tracer will be used instead.",
                category=DDTraceDeprecationWarning,
                removal_version="5.0.0",
            )
        self.integration_config = integration_config
        self.handle_exception_span = handle_exception_span
        self.span_modifier = span_modifier

    async def __call__(self, scope: MutableMapping[str, Any], receive: Callable, send: Callable):
        """
        Handle ASGI application calls with tracing.

        Processes ASGI requests and responses, creating spans for:
        - HTTP requests and responses
        - websocket handshakes and message exchanges
        - Error handling and exception tracking

        Raises:
            BlockingException: When request is blocked
            Exception: Re-raises any exceptions from the wrapped application

        Span Types Created:
            - HTTP: asgi.request spans with HTTP metadata
            - websocket: websocket.receive, websocket.send, websocket.close spans
        """
        # Track whether this is a sub-app middleware (parent already set up tracing).
        # Sub-app middlewares still create spans for visibility, but skip body parsing,
        # distributed tracing activation, HTTP meta, and WAF dispatch to avoid duplicates.
        is_subapp = "datadog" in scope

        # On the first request to the root app, walk the route tree to register all
        # endpoints (including those in mounted sub-apps) for API endpoint discovery.
        # Only do this for the root app's middleware, not sub-app middlewares.
        # scope["app"] is set by Starlette before its middleware stack runs.
        if not is_subapp:
            root_app = scope.get("app")
            if root_app is not None and not getattr(root_app, "_datadog_endpoints_collected", False):
                # Set the flag before attempting collection to avoid retrying on every request
                # if the walk fails (e.g., starlette not patched, pure ASGI app).
                # Framework integrations (e.g. starlette) register a listener for this event
                # to walk their route tree; asgi itself has no notion of routes.
                root_app._datadog_endpoints_collected = True
                core.dispatch("asgi.collect_routes", (root_app,))

        if scope["type"] == "http":
            method = scope["method"]
        elif scope["type"] == "websocket" and self.integration_config.trace_asgi_websocket_messages:
            method = "websocket"
        else:
            return await self.app(scope, receive, send)
        # Before activating distributed headers, as WSGI does: a MicroVM /run refresh detaches
        # the active context, which would otherwise be the one just extracted from this request.
        if scope["type"] == "http" and not is_subapp:
            trace_utils.dispatch_asgi_web_request_starting(scope)
        try:
            headers = extract_headers(scope)
        except Exception:
            log.warning("failed to decode headers for distributed tracing", exc_info=True)
            headers = {}
        is_http = scope["type"] == "http"
        operation_name = self.integration_config.get("request_span_name", "asgi.request")
        event = WebFrameworkRequestEvent(
            component=self.integration_config.integration_name,
            integration_config=self.integration_config,
            http_operation=operation_name,
            resource=" ".join([method, scope["path"]]),
            service=trace_utils.int_service(None, self.integration_config),
            request_method=method if is_http else "",
            request_url="",
            request_headers=headers,
            headers_case_sensitive=True,
            activate_distributed_headers=True,
            measured=False,
            tagged_by_updates=True,
            # Span modifiers and applications may replace the service.
            service_mode=ServiceMode.RESOLVE_ONCE,
        )
        if not is_http:
            # in the case of websockets we don't currently schematize the operation names
            event.operation_name = operation_name
            event.tags[HTTP_REQUEST_UPGRADED] = SpanTypes.WEBSOCKET
        ctx = core.context_with_event(event)
        # Span processors consume these values synchronously during span creation.
        ctx.set_items(
            {
                "remote_addr": scope.get("REMOTE_ADDR"),
                "headers": headers,
                "headers_case_sensitive": True,
                "environ": scope,
                "scope": scope,
                "is_subapp": is_subapp,
            }
        )
        with ctx:
            span = span_from_context(ctx)
            # Nested layers and frameworks find the span and context of every layer here.
            layers = scope.setdefault("datadog", {})
            layers.setdefault("request_spans", []).append(span)
            layers.setdefault("request_contexts", []).append(ctx)
            if self.span_modifier:
                self.span_modifier(span, scope)

            host_header = headers.get("host")
            method = scope.get("method")
            server = scope.get("server")
            scheme = scope.get("scheme", "http")

            parsed_query = parse.parse_qs(bytes_to_str(scope.get("query_string", b"")))
            full_path = scope.get("path", "")
            # Use raw_path for WAF evaluation — scope["path"] may have path
            # traversal sequences resolved (e.g. /waf/../ becomes /) which
            # prevents LFI detection. raw_path preserves the original URI.
            raw_path = scope.get("raw_path")
            raw_path_str = bytes_to_str(raw_path) if raw_path else full_path
            if host_header:
                url = f"{scheme}://{host_header}{full_path}"
                raw_url = f"{scheme}://{host_header}{raw_path_str}"
            elif server and len(server) == 2:
                port = server[1]
                default_port = self.default_ports.get(scheme, None)
                server_host = server[0] + (":" + str(port) if port is not None and port != default_port else "")
                url = f"{scheme}://{server_host}{full_path}"
                raw_url = f"{scheme}://{server_host}{raw_path_str}"
            else:
                url = None
                raw_url = None
            query_string = scope.get("query_string")
            if query_string:
                query_string = bytes_to_str(query_string)
                if url:
                    url = f"{url}?{query_string}"
                if raw_url:
                    raw_url = f"{raw_url}?{query_string}"
            # The OTel writer decides whether to tag url.query from http_tag_query_string.
            if not config._otel_trace_semantics_enabled and not self.integration_config.trace_query_string:
                query_string = None
            peer_ip = None
            if not is_subapp:
                client = scope.get("client")
                # Both list and tuple must be supported for scope["client"].
                # In Startlette's ASGI implementation, it is a 2-item tuple (host, port). Other implementations
                # may use a list, and Starlette's own testing code often uses a 2-item list here.
                if isinstance(client, (list, tuple)) and len(client) and is_valid_ip(client[0]):
                    peer_ip = client[0]

            core.dispatch_event(
                WebRequestUpdateEvent(
                    context=ctx,
                    method=method,
                    url=url,
                    query=query_string,
                    request_headers=headers,
                    raw_uri=raw_url if not is_subapp else None,
                    parsed_query=parsed_query if not is_subapp else None,
                    peer_ip=peer_ip,
                    headers_case_sensitive=True,
                    tags=dict(_extract_versions_from_scope(scope, self.integration_config)),
                )
            )
            # Body parsing is HTTP-only: sub-apps skip it (parent already handled it),
            # and websocket scopes must not have their receive() consumed here.
            if not is_subapp and is_http and core.has_listeners(WebRequestBodyEvent.event_name):
                body_event = WebRequestBodyEvent(context=ctx, request=scope, receive=receive)
                core.dispatch_event(body_event)
                if body_event.pending is not None:
                    await body_event.pending
                receive = body_event.receive or receive

            async def wrapped_receive():
                """
                Wrapped receive function that instruments websocket message reception.

                Intercepts websocket receive operations to create ExecutionContexts for:
                - Message receive timing and metadata
                - Message type (text/binary)
                - Message length measurement
                - Connection close events

                When websocket instrumentation is enabled, creates ExecutionContexts for:
                - websocket.receive: For incoming messages
                - websocket.close: For peer disconnect events

                Note:
                    - Spans are linked to the handshake span
                """

                if not self.integration_config.trace_asgi_websocket_messages:
                    return await receive()

                separate_traces = self.integration_config.websocket_messages_separate_traces
                # Messages sent from now on do not answer the previously received one.
                scope.get("datadog", {}).pop("current_receive_context", None)
                receive_event = WebSocketMessageEvent(
                    integration_config=self.integration_config,
                    scope=scope,
                    request_context=ctx,
                    parent=None if separate_traces else ctx,
                    is_incoming=True,
                )
                with core.context_with_event(receive_event) as receive_ctx:
                    message = await receive()

                    if message["type"] == "websocket.receive":
                        receive_event.message = message
                        scope.get("datadog", {})["current_receive_context"] = receive_ctx

                    elif message["type"] == "websocket.disconnect":
                        close_event = WebSocketMessageEvent(
                            integration_config=self.integration_config,
                            scope=scope,
                            request_context=ctx,
                            parent=None if separate_traces else ctx,
                            message=message,
                            is_incoming=True,
                            is_close=True,
                        )
                        with core.context_with_event(close_event):
                            pass

                    return message

            blocked_by_parent = False

            @wraps(send)
            async def wrapped_send(message: Mapping[str, Any]):
                """
                Wrapped ASGI send function that traces websocket message transmission.

                Intercepts websocket send operations to create spans for:
                - Message transmission timing and metadata
                - Message type (text/binary)
                - Message length measurement
                - Connection close operations

                When websocket instrumentation is enabled, creates ExecutionContexts for:
                - websocket.send: For outgoing messages
                - websocket.close: For application-initiated close events

                Note:
                    - Spans are linked to the handshake span
                    - Context (baggage, sampling) is propagated from handshake span
                    - Each sent message is attached to the current context
                    - Close spans include additional metadata like close codes and reasons
                """
                nonlocal blocked_by_parent
                send_directly = False
                try:
                    if (
                        scope["type"] == "websocket"
                        and self.integration_config.trace_asgi_websocket_messages
                        and message.get("type") == "websocket.accept"
                    ):
                        # Close handshake span once connection is upgraded
                        if span.error == 0:
                            ctx.dispatch_ended_event()
                        send_directly = True

                    elif (
                        scope["type"] == "websocket"
                        and self.integration_config.trace_asgi_websocket_messages
                        and message.get("type") == "websocket.send"
                    ):
                        self._report_sent_message(scope, message, ctx, is_close=False)

                    elif (
                        scope["type"] == "websocket"
                        and self.integration_config.trace_asgi_websocket_messages
                        and message.get("type") == "websocket.close"
                    ):
                        self._report_sent_message(scope, message, ctx, is_close=True)
                        scope.get("datadog", {}).pop("current_receive_context", None)
                        send_directly = True

                    if not send_directly:
                        response_headers = extract_headers(message)
                except Exception:
                    log.warning("failed to extract response headers", exc_info=True)
                    response_headers = None
                if send_directly:
                    return await send(message)
                if message.get("type") == "http.response.start":
                    ctx.set_item("response_started", True)
                self._handle_http_response(message, ctx, method, response_headers)
                if core.has_listeners(WebResponseBodyEvent.event_name):
                    response_event = WebResponseBodyEvent(
                        context=ctx,
                        integration_config=self.integration_config,
                        body=message.get("body"),
                        headers=response_headers,
                        is_chunk=True,
                        is_subapp=is_subapp,
                    )
                    core.dispatch_event(response_event)
                    if response_event.blocking_exception is not None:
                        raise response_event.blocking_exception
                try:
                    return await send(message)
                except BaseException as exception:
                    if find_exception(exception, BlockingException):
                        blocked_by_parent = True
                    raise
                finally:
                    # Per asgi spec, "more_body" is used if there is still data to send
                    # Close the span if "http.response.body" has no more data left to send in the
                    # response.
                    if (
                        message.get("type") == "http.response.body"
                        and not message.get("more_body", False)
                        and span.error == 0
                    ):
                        # Resolve fallback route resource before finishing so span processors
                        # see the correct value (e.g. CORSMiddleware short-circuits before
                        # traced_handler populates resource_paths).
                        if not scope.get("datadog", {}).get("resource_paths"):
                            _call_route_resource_resolver(scope, ctx)
                        # If the span has an error status code delay finishing the span until the
                        # traceback and exception message is available
                        _end_request(scope, ctx)

            async def send_blocked_response(status: int, headers: Mapping[str, str], body: bytes) -> None:
                ctx.set_item("response_started", True)
                core.dispatch_event(
                    WebRequestUpdateEvent(
                        context=ctx,
                        integration_config=self.integration_config,
                        status_code=status,
                    )
                )
                # Not part of the update: DD_TRACE_HEADER_TAGS describes the response of the application only.
                core.dispatch_event(
                    WebResponseBodyEvent(
                        context=ctx,
                        integration_config=self.integration_config,
                        body=None,
                        headers=headers,
                        status_code=status,
                        is_blocked=True,
                    )
                )
                await send(
                    {
                        "type": "http.response.start",
                        "status": status,
                        "headers": [(name.encode(), value.encode()) for name, value in headers.items()],
                    }
                )
                core.dispatch_event(
                    WebResponseBodyEvent(
                        context=ctx,
                        integration_config=self.integration_config,
                        body=body,
                        headers=None,
                        is_chunk=True,
                        is_subapp=is_subapp,
                    )
                )
                try:
                    await send({"type": "http.response.body", "body": body, "more_body": False})
                finally:
                    if span.error == 0:
                        _end_request(scope, ctx)

            wrapped_recv = wraps(receive)(wrapped_receive) if scope["type"] == "websocket" else receive
            try:
                if not is_subapp and core.has_listeners(WebRequestInspectEvent.event_name):
                    # Do not block right here. Wait for route to be resolved in starlette/patch.py
                    core.dispatch_event(WebRequestInspectEvent(context=ctx))
                return await self.app(scope, wrapped_recv, wrapped_send)
            except BaseException as exc:
                blocked = None
                blocking = find_exception(exc, BlockingException)
                # An outer layer that blocked the response of this one also replaces it.
                if blocking is not None and not blocked_by_parent and not _is_block_of_another_request(blocking, scope):
                    blocked = blocked_response(
                        ctx,
                        blocking,
                        method=None,
                        get_url=lambda: url,
                        query=None,
                        # Request-start tagging keeps escaped characters in url.path; a sub-app span never had the
                        # raw path.
                        raw_uri=bytes_to_str(raw_path) if raw_path and not is_subapp else None,
                        integration_config=self.integration_config,
                    )
                if blocked is None:
                    core.dispatch_event(
                        ContextExceptionEvent(context=ctx, exc_info=(type(exc), exc, exc.__traceback__))
                    )
                    if isinstance(exc, Exception):
                        self.handle_exception_span(exc, span)
                    raise
                try:
                    await send_blocked_response(*blocked)
                except BaseException as send_exc:
                    # The context can have ended, for example if an outer layer replaces the response and cancels this
                    # one.
                    core.dispatch_event(
                        ContextExceptionEvent(context=ctx, exc_info=(type(send_exc), send_exc, send_exc.__traceback__))
                    )
                    raise
            finally:
                # If resource_paths was never populated (e.g. CORSMiddleware short-circuited
                # before traced_handler ran), let framework integrations resolve a route
                # template so the span does not keep a raw path resource.
                if not scope.get("datadog", {}).get("resource_paths") and scope["type"] == "http":
                    _call_route_resource_resolver(scope, ctx)
                # missing datadog scope should not crash request teardown.
                layers = scope.get("datadog", {})
                for layer, value in (("request_spans", span), ("request_contexts", ctx)):
                    if value in layers.get(layer, ()):
                        layers[layer].remove(value)
                if not ctx.ended and event.finish_time is not None:
                    try:
                        ctx.dispatch_ended_event()
                    except Exception:
                        log.exception("error closing ASGI request span")
                layers.pop("current_receive_context", None)

    def _report_sent_message(
        self,
        scope: Mapping[str, Any],
        message: Mapping[str, Any],
        ctx: core.ExecutionContext[WebFrameworkRequestEvent],
        is_close: bool,
    ) -> None:
        # Use the last received message as parent if it exists, otherwise use the handshake
        parent_context = None
        if self.integration_config.websocket_messages_separate_traces:
            parent_context = scope.get("datadog", {}).get("current_receive_context")
        event = WebSocketMessageEvent(
            integration_config=self.integration_config,
            scope=scope,
            request_context=ctx,
            parent=parent_context or ctx,
            message=message,
            is_incoming=False,
            is_close=is_close,
        )
        with core.context_with_event(event):
            pass

    def _handle_http_response(
        self,
        message: Mapping[str, Any],
        ctx: core.ExecutionContext[WebFrameworkRequestEvent],
        method: Optional[str],
        response_headers: Optional[Mapping[str, str]],
    ) -> None:
        if message.get("type") != "http.response.start" or "status" not in message:
            return
        status_code = message["status"]
        resource = None
        if (
            self.integration_config.obfuscate_404_resource
            and status_code == 404
            and method
            and not config._otel_trace_semantics_enabled
        ):
            resource = f"{method} 404"
        core.dispatch_event(
            WebRequestUpdateEvent(
                context=ctx,
                integration_config=self.integration_config,
                resource=resource,
                status_code=status_code,
                response_headers=response_headers,
                response_cookies=_parse_response_cookies(response_headers or {}),
            )
        )
        if core.has_listeners(WebRequestInspectEvent.event_name):
            # The block is raised when the message itself is inspected.
            core.dispatch_event(WebRequestInspectEvent(context=ctx, integration_config=self.integration_config))
