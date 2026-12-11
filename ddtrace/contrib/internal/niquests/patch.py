from typing import Any
from typing import Awaitable
from typing import Callable
from typing import Optional
from urllib.parse import SplitResult
from urllib.parse import urlsplit

import niquests
from wrapt import wrap_function_wrapper as _w

from ddtrace import config
from ddtrace._trace.subscribers.http_client import _http_propagation_suppressed
from ddtrace.contrib._events.http_client import HttpClientRequestEvent
from ddtrace.contrib.internal.trace_utils import ext_service
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.internal import core
from ddtrace.internal.settings import env
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils.formats import asbool
from ddtrace.internal.utils.wrappers import unwrap as _u


# config._add is not annotated yet.
config._add(  # type: ignore[no-untyped-call]
    "niquests",
    {
        "distributed_tracing": asbool(env.get("DD_NIQUESTS_DISTRIBUTED_TRACING", default=True)),
        "split_by_domain": asbool(env.get("DD_NIQUESTS_SPLIT_BY_DOMAIN", default=False)),
        "default_http_tag_query_string": config._http_client_tag_query_string,
    },
)


def get_version() -> str:
    return getattr(niquests, "__version__", "")


def _supported_versions() -> dict[str, str]:
    return {"niquests": ">=3.5.0"}


def _host_with_port(parts: SplitResult) -> Optional[str]:
    hostname = parts.hostname
    if hostname is None:
        return None
    try:
        port = parts.port
    except ValueError:
        # Out-of-range or non-numeric port.
        return f"{hostname}:?"
    return f"{hostname}:{port}" if port is not None else hostname


def _request_event(request: Any) -> Optional[HttpClientRequestEvent]:
    # Leave requests niquests itself rejects (no URL, unparsable URL) untraced, so that the
    # application sees the library's own error.
    url = getattr(request, "url", None)
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    method: str = request.method or ""

    if config.niquests.split_by_domain:
        service = _host_with_port(parts)
    else:
        service = ext_service(None, config.niquests)

    return HttpClientRequestEvent(
        http_operation="niquests.request",
        service=service,
        component=config.niquests.integration_name,
        resource=f"{method.upper()} {parts.path}",
        integration_config=config.niquests,
        request_method=method,
        request_headers=request.headers,
        request_url=url,
        query=parts.query,
        target_host=parts.hostname,
    )


def _set_response(event: HttpClientRequestEvent, response: Any) -> None:
    # A multiplexed (lazy) response is a placeholder until it is gathered: reading its status
    # or headers blocks on a sync session and raises MultiplexingError on an async session.
    if response is not None and not getattr(response, "lazy", False):
        event.set_response(response)


def _wrap_send(
    wrapped: Callable[..., Any],
    instance: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    if not is_tracing_enabled():
        return wrapped(*args, **kwargs)

    event = _request_event(get_argument_value(args, kwargs, 0, "request"))
    if event is None:
        return wrapped(*args, **kwargs)

    with core.context_with_event(event) as ctx:
        response = None
        try:
            response = wrapped(*args, **kwargs)
            return response
        finally:
            _set_response(ctx.event, response)


async def _wrap_async_send(
    wrapped: Callable[..., Awaitable[Any]],
    instance: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    if not is_tracing_enabled():
        return await wrapped(*args, **kwargs)

    event = _request_event(get_argument_value(args, kwargs, 0, "request"))
    if event is None:
        return await wrapped(*args, **kwargs)

    with core.context_with_event(event) as ctx:
        response = None
        try:
            response = await wrapped(*args, **kwargs)
            return response
        finally:
            _set_response(ctx.event, response)


def _wrap_adapter_send(
    wrapped: Callable[..., Any],
    instance: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    # The sync adapter sends through urllib3(-future). Suppress injection by a nested urllib3
    # span so the propagated parent stays the niquests span. Scoped to one hop: redirects are
    # sent by Session.send outside this call and inject their own headers.
    token = _http_propagation_suppressed.set(True)
    try:
        return wrapped(*args, **kwargs)
    finally:
        _http_propagation_suppressed.reset(token)


def patch() -> None:
    if getattr(niquests, "_datadog_patch", False):
        return
    niquests._datadog_patch = True

    _w(niquests.Session, "send", _wrap_send)
    _w(niquests.AsyncSession, "send", _wrap_async_send)
    _w(niquests.adapters.HTTPAdapter, "send", _wrap_adapter_send)


def unpatch() -> None:
    if not getattr(niquests, "_datadog_patch", False):
        return
    niquests._datadog_patch = False

    _u(niquests.Session, "send")
    _u(niquests.AsyncSession, "send")
    _u(niquests.adapters.HTTPAdapter, "send")
