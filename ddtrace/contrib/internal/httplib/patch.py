import http.client as httplib
import sys
from typing import Any
from typing import Callable
from urllib import parse

import wrapt

from ddtrace import config
from ddtrace._trace.http_client_resource import client_resource_name
from ddtrace._trace.otel.http.tags import otel_client_url
from ddtrace._trace.otel.http.tags import set_method_tag
from ddtrace._trace.otel.http.tags import set_otel_resource_for_method
from ddtrace.constants import SPAN_KIND
from ddtrace.contrib import trace_utils
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.contrib.internal.trace_utils import unwrap as _u
from ddtrace.ext import SpanKind
from ddtrace.ext import SpanTypes
from ddtrace.internal import integration_hooks
from ddtrace.internal.constants import _HTTPLIB_NO_TRACE_REQUEST
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.logger import get_logger
from ddtrace.internal.schema import schematize_url_operation
from ddtrace.internal.schema.span_attribute_schema import SpanDirection
from ddtrace.internal.settings import env
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils.formats import asbool
from ddtrace.propagation.http import HTTPPropagator
from ddtrace.trace import Span
from ddtrace.trace import tracer


span_name = "http.client.request"
span_name = schematize_url_operation(span_name, protocol="http", direction=SpanDirection.OUTBOUND)

log = get_logger(__name__)

config._add(
    "httplib",
    {
        "distributed_tracing": asbool(env.get("DD_HTTPLIB_DISTRIBUTED_TRACING", default=True)),
        "default_http_tag_query_string": config._http_client_tag_query_string,
    },
)


def get_version() -> str:
    return ""


def _supported_versions() -> dict[str, str]:
    return {"http.client": "*"}


def _wrap_init(
    func: Callable[..., Any], instance: httplib.HTTPConnection, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    config.httplib["service_name"] = None
    try:
        setattr(instance, "_datadog_trace_eligible", True)
    except AttributeError:
        log.debug("can't mark connection for tracing. skipping", exc_info=True)
    return func(*args, **kwargs)


def _wrap_getresponse(func, instance, args, kwargs):
    if not getattr(instance, "_datadog_trace_eligible", False) or not is_tracing_enabled():
        return func(*args, **kwargs)

    resp = None
    try:
        resp = func(*args, **kwargs)
        return resp
    finally:
        try:
            # Get the span attached to this instance, if available
            span = getattr(instance, "_datadog_span", None)
            if span:
                if resp:
                    trace_utils.set_http_meta(
                        span, config.httplib, status_code=resp.status, response_headers=resp.getheaders()
                    )

                span.finish()
                delattr(instance, "_datadog_span")
        except Exception:
            log.debug("error applying request tags", exc_info=True)


def _finish_span(instance, exc_info=None):
    """Finish the connection's span and detach it: _wrap_putrequest adopts any span still
    attached, so a finished one left behind silences the next request on that connection.
    """
    span = getattr(instance, "_datadog_span", None)
    if span is None:
        return
    if exc_info is not None:
        span.set_exc_info(*exc_info)
    span.finish()
    delattr(instance, "_datadog_span")


def _set_quantized_resource(span: Span, method: Any, target: Any) -> None:
    # Keep a resource that a span-start callback already replaced.
    if span.resource != span.name:
        return
    resource = client_resource_name(method, target)
    if resource:
        span.resource = resource


def _wrap_request(func, instance, args, kwargs):
    if should_skip_request(instance):
        return func(*args, **kwargs)

    cfg = config.httplib

    try:
        # Create a new span and attach to this instance (so we can retrieve/update/close later on the response)
        span = tracer.trace(span_name, span_type=SpanTypes.HTTP)

        span._set_attribute(COMPONENT, config.httplib.integration_name)

        # set span.kind to the type of operation being performed
        span._set_attribute(SPAN_KIND, SpanKind.CLIENT)

        instance._datadog_span = span

        if config._otel_trace_semantics_enabled:
            # Name the span before injection: the sampling decision made there must see the
            # OTel resource.
            method = get_argument_value(args, kwargs, 0, "method")
            if isinstance(method, str):
                set_method_tag(span, method)
                set_otel_resource_for_method(span, method)
        elif config._http_client_resource_name_quantize:
            # Name the span before injection, as above.
            method = get_argument_value(args, kwargs, 0, "method")
            _set_quantized_resource(span, method, get_argument_value(args, kwargs, 1, "url"))

        # propagate distributed tracing headers
        if cfg.get("distributed_tracing"):
            if len(args) > 3:
                headers = args[3]
            else:
                headers = kwargs.setdefault("headers", {})
            HTTPPropagator.inject(span.context, headers)
    except Exception:
        log.debug("error configuring request", exc_info=True)
        _finish_span(instance)

    try:
        return func(*args, **kwargs)
    except BaseException:
        # AIDEV-NOTE: AppSec RASP blocks an outgoing request by raising BlockingException, which
        # derives from BaseException, so this guard must not be narrowed to Exception.
        _finish_span(instance, sys.exc_info())
        raise


def _wrap_putrequest(func, instance, args, kwargs):
    if should_skip_request(instance):
        return func(*args, **kwargs)

    try:
        if hasattr(instance, "_datadog_span"):
            # Reuse an existing span set in _wrap_request
            span = instance._datadog_span
        else:
            # Create a new span and attach to this instance (so we can retrieve/update/close later on the response)
            span = tracer.trace(span_name, span_type=SpanTypes.HTTP)

            span._set_attribute(COMPONENT, config.httplib.integration_name)

            # set span.kind to the type of operation being performed
            span._set_attribute(SPAN_KIND, SpanKind.CLIENT)

            instance._datadog_span = span

            # A span reused from _wrap_request was already named there.
            if config._http_client_resource_name_quantize and not config._otel_trace_semantics_enabled:
                _set_quantized_resource(span, args[0], args[1])

        method, path = args[:2]
        scheme = "https" if isinstance(instance, httplib.HTTPSConnection) else "http"
        port = f":{instance.port}"

        if (scheme == "http" and instance.port == 80) or (scheme == "https" and instance.port == 443):
            port = ""
        url = otel_client_url(f"{scheme}://{instance.host}{port}{path}", scheme, instance.host, instance.port, path)

        # sanitize url
        parsed = parse.urlparse(url)
        sanitized_url = parse.urlunparse(
            (parsed.scheme, parsed.netloc, parsed.path, parsed.params, None, parsed.fragment)  # drop query
        )
        trace_utils.set_http_meta(
            span, config.httplib, method=method, url=sanitized_url, target_host=instance.host, query=parsed.query
        )

    except Exception:
        log.debug("error applying request tags", exc_info=True)

        # Close the span to prevent memory leaks.
        _finish_span(instance)

    try:
        return func(*args, **kwargs)
    except BaseException:
        # AIDEV-NOTE: see the anchor in _wrap_request; a RASP block raises BaseException.
        _finish_span(instance, sys.exc_info())
        raise


def _wrap_putheader(func, instance, args, kwargs):
    span = getattr(instance, "_datadog_span", None)
    if span:
        request_headers = {args[0]: args[1]}
        trace_utils.set_http_meta(span, config.httplib, request_headers=request_headers)

    return func(*args, **kwargs)


def should_skip_request(request):
    """Helper to determine if the provided request should be traced"""
    if getattr(request, _HTTPLIB_NO_TRACE_REQUEST, False):
        return True

    if not getattr(request, "_datadog_trace_eligible", False) or not is_tracing_enabled():
        return True

    # httplib is used to send apm events (profiling,di, tracing, etc.) to the datadog agent
    # Tracing these requests introduces a significant noise and instability in ddtrace tests.
    # TO DO: Avoid tracing requests to APM internal services (ie: extend this functionality to agentless products).
    agent_url = tracer.agent_trace_url
    if agent_url:
        parsed = parse.urlparse(agent_url)
        return request.host == parsed.hostname and request.port == parsed.port
    return False


def patch():
    """patch the built-in urllib/httplib/httplib.client methods for tracing"""
    if getattr(httplib, "__datadog_patch", False):
        return
    httplib.__datadog_patch = True

    # Patch the desired methods
    httplib.HTTPConnection.__init__ = wrapt.FunctionWrapper(httplib.HTTPConnection.__init__, _wrap_init)
    httplib.HTTPConnection.getresponse = wrapt.FunctionWrapper(httplib.HTTPConnection.getresponse, _wrap_getresponse)
    httplib.HTTPConnection.request = wrapt.FunctionWrapper(httplib.HTTPConnection.request, _wrap_request)
    httplib.HTTPConnection.putrequest = wrapt.FunctionWrapper(httplib.HTTPConnection.putrequest, _wrap_putrequest)
    httplib.HTTPConnection.putheader = wrapt.FunctionWrapper(httplib.HTTPConnection.putheader, _wrap_putheader)
    integration_hooks.on_patch("httplib")


def unpatch():
    """unpatch any previously patched modules"""
    if not getattr(httplib, "__datadog_patch", False):
        return
    httplib.__datadog_patch = False

    # Products wrap on top of the integration, so they unwrap first.
    integration_hooks.on_unpatch("httplib")
    _u(httplib.HTTPConnection, "__init__")
    _u(httplib.HTTPConnection, "getresponse")
    _u(httplib.HTTPConnection, "request")
    _u(httplib.HTTPConnection, "putrequest")
    _u(httplib.HTTPConnection, "putheader")
