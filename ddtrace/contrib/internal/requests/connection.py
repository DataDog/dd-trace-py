from typing import Any
from typing import Callable
from typing import Optional
from urllib import parse

import requests

from ddtrace import config
from ddtrace import tracer
from ddtrace._trace.subscribers.http_client import _http_propagation_suppressed
from ddtrace.contrib._events.http_client import HttpClientRequestEvent
from ddtrace.contrib.internal.trace_utils import _sanitized_url
from ddtrace.contrib.internal.trace_utils import ext_service
from ddtrace.contrib.internal.trace_utils import host_from_authority
from ddtrace.internal import core
from ddtrace.internal.constants import OTLP_HTTP_EXPORT_HEADER
from ddtrace.internal.constants import OTLP_HTTP_EXPORT_HEADER_VALUE
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings.standalone import standalone_config
from ddtrace.internal.utils import get_argument_value


log = get_logger(__name__)


def is_otlp_export(request: requests.PreparedRequest) -> bool:
    """Determine if a request is submitting data to the OpenTelemetry OTLP exporter."""
    return request.headers.get(OTLP_HTTP_EXPORT_HEADER, "").lower() == OTLP_HTTP_EXPORT_HEADER_VALUE


def _extract_hostname_and_path(uri: str) -> tuple[Optional[str], str]:
    parsed_uri = parse.urlparse(uri)
    hostname = parsed_uri.hostname
    if hostname and ":" in hostname:
        hostname = f"[{hostname}]"  # urlparse drops the brackets of an IPv6 address
    try:
        if parsed_uri.port is not None:
            hostname = "%s:%s" % (hostname, str(parsed_uri.port))
    except ValueError:
        # ValueError is raised in PY>3.5 when parsed_uri.port < 0 or parsed_uri.port > 65535
        hostname = "%s:?" % (hostname,)
    return hostname, parsed_uri.path


def _extract_query_string(uri: str) -> Optional[str]:
    start = uri.find("?") + 1
    if start == 0:
        return None

    end = len(uri)
    j = uri.rfind("#", 0, end)
    if j != -1:
        end = j

    if end <= start:
        return None

    return uri[start:end]


def _get_service_name(request: requests.PreparedRequest, hostname: Optional[str]) -> Optional[str]:
    if config.requests["split_by_domain"] and hostname:
        return hostname

    return ext_service(None, config.requests)


def _wrap_send(
    func: Callable[..., requests.Response],
    instance: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Optional[requests.Response]:
    """Trace the `Session.send` instance method"""
    # skip if tracing is not enabled
    if not tracer.enabled and not standalone_config.apm_opt_out:
        return func(*args, **kwargs)

    request = get_argument_value(args, kwargs, 0, "request")
    if not request or is_otlp_export(request):
        return func(*args, **kwargs)

    url = _sanitized_url(request.url)
    method = ""
    if request.method is not None:
        method = request.method.upper()
    hostname, path = _extract_hostname_and_path(url)
    host_without_port = host_from_authority(hostname) if hostname is not None else None

    with core.context_with_event(
        HttpClientRequestEvent(
            http_operation="requests.request",
            service=_get_service_name(request, hostname),
            component=config.requests.integration_name,
            resource=f"{method} {path}",
            integration_config=config.requests,
            request_method=request.method,
            request_headers=request.headers,
            request_url=request.url,
            query=_extract_query_string(url) or "",
            target_host=host_without_port,
        ),
    ) as ctx:
        response = None
        try:
            response = func(*args, **kwargs)
            return response
        finally:
            if response is not None:
                ctx.event.set_response(response)

    return None


def _wrap_adapter_send(
    func: Callable[..., requests.Response],
    instance: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> requests.Response:
    # Scoped to the per-hop HTTPAdapter.send (not Session.send, which recurses on
    # redirects) so redirected requests.request spans aren't also suppressed.
    token = _http_propagation_suppressed.set(True)
    try:
        return func(*args, **kwargs)
    finally:
        _http_propagation_suppressed.reset(token)
