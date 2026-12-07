from importlib.metadata import version
from typing import Any
from typing import Optional
from weakref import WeakSet

import flask
from opentelemetry.instrumentation.flask import FlaskInstrumentor
from opentelemetry.trace import TracerProvider
from wrapt import wrap_function_wrapper

from ddtrace import config
from ddtrace.contrib.internal.trace_utils import set_http_meta
from ddtrace.contrib.internal.v2._utils import check_patch
from ddtrace.contrib.internal.v2._utils import native_span
from ddtrace.internal import core
from ddtrace.internal.utils import get_blocked
from ddtrace.internal.utils.http import _get_blocked_template
from ddtrace.internal.utils.wrappers import unwrap


_patched = False
_provider: Optional[TracerProvider] = None
_apps: WeakSet[Any] = WeakSet()
_CONTEXT = "ddtrace.v2.request"
# Native integration configuration uses the existing untyped registration API.
config._add("flask", {})  # type: ignore[no-untyped-call]


def get_version() -> str:
    return version("flask")


def _supported_versions() -> dict[str, str]:
    return {"flask": ">=2.0"}


def _finish(span: Any) -> None:
    ctx = span._get_ctx_item(_CONTEXT)
    if ctx is not None:
        span._set_ctx_item(_CONTEXT, None)
        ctx.__exit__(None, None, None)


def _request(span: Any, environ: dict[str, Any]) -> None:
    native = native_span(span, "flask", "web")
    ctx = core.context_with_data("v2.flask.request", span=native)
    ctx.__enter__()
    native._set_ctx_item(_CONTEXT, ctx)
    native._on_finish_callbacks.append(_finish)
    try:
        # The unchanged API bridge starts native processors before applying OTel attributes.
        core.dispatch("v2.web.request.start", (native,), allow_raise=True)
        request = flask.request
        route = request.url_rule.rule if request.url_rule else None
        core.dispatch("flask.set_request_tags", (request, native, config.flask))
        set_http_meta(
            native,
            config.flask,
            set_tracing_tags=False,
            method=request.method,
            raw_uri=request.url,
            parsed_query=request.args.to_dict(flat=False),
            request_headers=dict(request.headers),
            request_cookies=request.cookies,
            request_path_params=request.view_args,
            peer_ip=request.remote_addr,
            route=route,
        )
        core.dispatch("v2.web.request.waf", (), allow_raise=True)
    except BaseException:
        span.end()
        raise


def _response(span: Any, status: str, headers: Any) -> None:
    if getattr(span, "_ddspan", None) is not None:
        set_http_meta(
            span._ddspan,
            config.flask,
            status_code=status.split()[0],
            response_headers=dict(headers),
            set_tracing_tags=False,
        )


def _block() -> Any:
    blocked = get_blocked()
    if not blocked:
        return None
    body = "" if blocked.type == "none" else _get_blocked_template(flask.request.headers.get("Accept", ""), "")
    return flask.Response(body, status=int(blocked.status_code), content_type=blocked.content_type)


def _created(wrapped: Any, instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    result = wrapped(*args, **kwargs)
    FlaskInstrumentor().instrument_app(
        instance, tracer_provider=_provider, request_hook=_request, response_hook=_response
    )
    instance.before_request(_block)
    _apps.add(instance)
    return result


def patch(provider: TracerProvider) -> None:
    global _patched, _provider
    if _patched:
        return
    instrumentor = FlaskInstrumentor()
    check_patch(flask, instrumentor)
    _provider = provider
    wrap_function_wrapper(flask.Flask, "__init__", _created)
    core.dispatch("flask.patch", (tuple(int(part) for part in get_version().split(".")[:3]),))
    _patched = True


def unpatch() -> None:
    global _patched, _provider
    if _patched:
        unwrap(flask.Flask, "__init__")
        for app in list(_apps):
            FlaskInstrumentor().uninstrument_app(app)
            callbacks = app.before_request_funcs.get(None, [])
            if _block in callbacks:
                callbacks.remove(_block)
        _apps.clear()
        _provider = None
        _patched = False
