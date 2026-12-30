import http.client as httplib
import sys
from typing import Any
from typing import Callable
from urllib import parse

import wrapt

from ddtrace import config
from ddtrace._trace.events import ServiceMode
from ddtrace._trace.otel.http.tags import otel_client_url
from ddtrace.contrib._events.http_client import HttpClientRequestEvent
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.contrib.internal.trace_utils import unwrap as _u
from ddtrace.internal import core
from ddtrace.internal import integration_hooks
from ddtrace.internal.constants import _HTTPLIB_NO_TRACE_REQUEST
from ddtrace.internal.core.events.web import WebRequestUpdateEvent
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings import env
from ddtrace.internal.utils import ArgumentError
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils.formats import asbool
from ddtrace.trace import tracer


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
        ctx = instance.__dict__.get("_datadog_ctx")
        if ctx is not None:
            try:
                if resp:
                    ctx.event.response_status_code = resp.status
                    ctx.event.response_headers = dict(resp.getheaders())
            except Exception:
                log.debug("error reading response data", exc_info=True)
            _end_request(instance)


def _end_request(instance, exc_info=(None, None, None)):
    """End the request context and detach it: a finished one left on the connection would be adopted."""
    instance.__dict__.pop("_datadog_ctx").dispatch_ended_event(*exc_info)


def _argument(args, kwargs, position, name):
    try:
        return get_argument_value(args, kwargs, position, name)
    except ArgumentError:
        return None


def _request_event(instance, method, headers=None):
    return HttpClientRequestEvent(
        http_operation="http.client.request",
        measured=False,
        service_mode=ServiceMode.KEEP,
        component=config.httplib.integration_name,
        integration_config=config.httplib,
        request_method=method,
        request_headers=headers if hasattr(headers, "__setitem__") else None,
        request_url=None,
        tagged_by_updates=True,
        # The library above has its own span. The parent of the server span is this one, which sends the request.
        inject_if_suppressed=True,
    )


def _request_url(instance, path):
    """The URL without the query, and the query. None if they cannot be read, as http.client rejects such calls."""
    if path is None:
        return None, None
    try:
        scheme = "https" if isinstance(instance, httplib.HTTPSConnection) else "http"
        port = f":{instance.port}"
        if (scheme == "http" and instance.port == 80) or (scheme == "https" and instance.port == 443):
            port = ""
        url = otel_client_url(f"{scheme}://{instance.host}{port}{path}", scheme, instance.host, instance.port, path)
        parsed = parse.urlparse(url)
        # The query is tagged separately, according to the settings.
        return parse.urlunparse((*parsed[:4], None, parsed.fragment)), parsed.query
    except Exception:
        log.debug("error reading request data", exc_info=True)
        return None, None


def _start_request(call, instance, event):
    """Call under the request context, which stays open until the response is read."""
    with core.context_with_event(event) as ctx:
        instance._datadog_ctx = ctx
        try:
            result = call()
        except BaseException:
            # AppSec RASP blocks an outgoing request by raising BlockingException, which
            # derives from BaseException, so this guard must not be narrowed to Exception. The context
            # ends with the exception on leaving the block.
            instance.__dict__.pop("_datadog_ctx", None)
            raise
        ctx.keep_open()
        return result


def _wrap_request(func, instance, args, kwargs):
    if should_skip_request(instance):
        return func(*args, **kwargs)

    try:
        headers = get_argument_value(args, kwargs, 3, "headers")
    except ArgumentError:
        headers = kwargs.setdefault("headers", {})
    event = _request_event(instance, _argument(args, kwargs, 0, "method"), headers)
    return _start_request(lambda: func(*args, **kwargs), instance, event)


def _wrap_putrequest(func, instance, args, kwargs):
    if should_skip_request(instance):
        return func(*args, **kwargs)

    method = _argument(args, kwargs, 0, "method")

    def call():
        url, query = _request_url(instance, _argument(args, kwargs, 1, "url"))
        core.dispatch_event(
            WebRequestUpdateEvent(
                context=instance._datadog_ctx, method=method, url=url, query=query, target_host=instance.host
            )
        )
        return func(*args, **kwargs)

    ctx = getattr(instance, "_datadog_ctx", None)
    if ctx is None:
        return _start_request(call, instance, _request_event(instance, method))

    # The request() that started the context, or a connection reused without reading the response.
    try:
        return call()
    except BaseException:
        # Outside request(), nothing else ends the context.
        if instance.__dict__.get("_datadog_ctx") is ctx:
            _end_request(instance, sys.exc_info())
        raise


def _wrap_putheader(func, instance, args, kwargs):
    ctx = getattr(instance, "_datadog_ctx", None)
    if ctx is not None:
        core.dispatch_event(WebRequestUpdateEvent(context=ctx, request_headers={args[0]: args[1]}))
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
