from inspect import unwrap
import weakref

import flask
import werkzeug
from werkzeug.exceptions import NotFound

from ddtrace._trace.events import ServiceMode
from ddtrace._trace.template import TemplateRenderEvent
from ddtrace.constants import _SPAN_MEASURED_KEY
from ddtrace.contrib import trace_utils
from ddtrace.ext import http
from ddtrace.internal import core
from ddtrace.internal.compat import maybe_stringify
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.constants import FLASK_ENDPOINT
from ddtrace.internal.constants import FLASK_RESOURCE_FULL
from ddtrace.internal.constants import FLASK_URL_RULE
from ddtrace.internal.constants import FLASK_VIEW_ARGS
from ddtrace.internal.core.events.update import ContextUpdateEvent
from ddtrace.internal.core.events.web import WebRequestBodyEvent
from ddtrace.internal.core.events.web import WebRequestHandleEvent
from ddtrace.internal.core.events.web import WebRequestInspectEvent
from ddtrace.internal.core.events.web import WebRequestUpdateEvent
from ddtrace.internal.core.events.web import WebResponseBodyEvent
from ddtrace.internal.endpoints import endpoint_collection
from ddtrace.internal.packages import get_version_for_package
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.schema import schematize_url_operation
from ddtrace.internal.schema.span_attribute_schema import SpanDirection
from ddtrace.internal.settings.appsec_telemetry import config as appsec_telemetry_config
from ddtrace.internal.span_bus import find_context_with_span
from ddtrace.internal.span_bus import span_from_context


# Not all versions of flask/werkzeug have this mixin
try:
    from werkzeug.wrappers.json import JSONMixin

    _HAS_JSON_MIXIN = True
except ImportError:
    _HAS_JSON_MIXIN = False

# DispatcherMiddleware has shipped since werkzeug 1.0 (below our floor); guard the import for safety only.
try:
    from werkzeug.middleware.dispatcher import DispatcherMiddleware as _DispatcherMiddleware
except ImportError:
    _DispatcherMiddleware = None  # type: ignore[assignment,misc]

from wrapt import wrap_function_wrapper as _w

from ddtrace import config
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.contrib.internal.trace_utils import unwrap as _u
from ddtrace.contrib.internal.wsgi.wsgi import _DDWSGIMiddlewareBase
from ddtrace.contrib.internal.wsgi.wsgi import construct_url
from ddtrace.internal.logger import get_logger
from ddtrace.internal.utils import ArgumentError
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils.importlib import func_name
from ddtrace.internal.utils.version import parse_version
from ddtrace.trace import tracer

from .wrappers import _wrap_call_with_tracing_check
from .wrappers import flask_span_event
from .wrappers import simple_call_wrapper
from .wrappers import with_tracing_enabled
from .wrappers import wrap_function
from .wrappers import wrap_view


log = get_logger(__name__)

FLASK_VERSION = "flask.version"

# Configure default configuration
config._add(
    "flask",
    dict(
        # Flask service configuration
        _default_service=schematize_service_name("flask"),
        collect_view_args=True,
        distributed_tracing_enabled=True,
        template_default_name="<memory>",
        trace_signals=True,
    ),
)


def get_version() -> str:
    return get_version_for_package("flask")


def _supported_versions() -> dict[str, str]:
    return {"flask": ">=1.1.4"}


def get_werkzeug_version() -> str:
    return get_version_for_package("werkzeug")


if _HAS_JSON_MIXIN:

    class RequestWithJson(werkzeug.Request, JSONMixin):
        pass

    _RequestType = RequestWithJson
else:
    _RequestType = werkzeug.Request

# Extract flask version into a tuple e.g. (0, 12, 1) or (1, 0, 2)
# DEV: This makes it so we can do `if flask_version >= (0, 12, 0):`
# DEV: Example tests:
#      (0, 10, 0) > (0, 10)
#      (0, 10, 0) >= (0, 10, 0)
#      (0, 10, 1) >= (0, 10)
#      (0, 11, 1) >= (0, 10)
#      (0, 11, 1) >= (0, 10, 2)
#      (1, 0, 0) >= (0, 10)
#      (0, 9) == (0, 9)
#      (0, 9, 0) != (0, 9)
#      (0, 8, 5) <= (0, 9)
flask_version_str = get_version()
flask_version = parse_version(flask_version_str)

werkzeug_version_str = get_werkzeug_version()
werkzeug_version = parse_version(werkzeug_version_str)


class _FlaskWSGIMiddleware(_DDWSGIMiddlewareBase):
    _request_span_name = schematize_url_operation("flask.request", protocol="http", direction=SpanDirection.INBOUND)
    _application_span_name = "flask.application"
    _response_span_name = "flask.response"

    def _request_event_fields(self, environ):
        # _traced_start_response reports the response before a product decides to block it.
        return {**super()._request_event_fields(environ), "tag_response_on_start": False}

    def _traced_start_response(self, start_response, ctx, app_span, status, headers, exc_info=None):
        try:
            core.dispatch_event(_response_metadata(ctx, flask.request, status, headers))
        except Exception:
            log.debug("Failed to read Flask response metadata", exc_info=True)
        inspection = WebRequestInspectEvent(context=ctx, skip_blocked=True)
        core.dispatch_event(inspection)
        override = None
        if inspection.blocking_exception is not None:
            override = self._blocked_response(ctx, ctx.get_item("environ"))
        if override is None:
            return start_response(status, headers)
        # The status must be sent here. The body is replaced once the application returns.
        blocked_status, blocked_headers, _ = override
        result = start_response(str(blocked_status), list(blocked_headers.items()))
        core.dispatch_event(
            WebRequestUpdateEvent(context=ctx, status_code=blocked_status, response_headers=blocked_headers)
        )
        return result

    def _request_span_modifier(self, req_span, environ, parsed_headers=None):
        ctx = core.current
        # Create a werkzeug request from the `environ` to make interacting with it easier
        # DEV: This executes before a request context is created
        request = _RequestType(environ)
        try:
            core.dispatch_event(_request_metadata(ctx, request, environ))
        except Exception:
            # Reading a malformed request can fail, and reporting that is up to the application.
            log.debug("Failed to read Flask request metadata", exc_info=True)
        if core.has_listeners(WebRequestBodyEvent.event_name):
            core.dispatch_event(WebRequestBodyEvent(context=ctx, request=request, environ=environ))


def _request_metadata(ctx, request, environ):
    url = raw_uri = None
    try:
        url = request.base_url
        try:
            raw_uri = construct_url(environ)
        except Exception:
            raw_uri = request.url
    except Exception:
        log.debug("Failed to build the URL of a Flask request", exc_info=True)
    return WebRequestUpdateEvent(
        context=ctx,
        # Default resource is method and path:
        #   GET /
        #   POST /save
        # The route replaces it once Flask matched the request.
        # OTel span names never use the raw path; the span is named from the method and route later.
        resource=None if config._otel_trace_semantics_enabled else f"{request.method} {request.path}",
        # Requests that a product blocks before this point are not measured.
        tags={FLASK_VERSION: flask_version_str, _SPAN_MEASURED_KEY: 1},
        method=request.method,
        url=url,
        raw_uri=raw_uri,
        query=request.query_string,
        parsed_query=request.args,
        request_headers=request.headers,
        request_cookies=request.cookies,
        peer_ip=request.remote_addr,
    )


def _route_tags(request, span, is_request_span):
    """The resource and tags of a request that Flask matched to a route, without those that the span already has."""
    resource = None
    tags = {}
    try:
        # DEV: This name will include the blueprint name as well (e.g. `bp.index`)
        if not span.get_tag(FLASK_ENDPOINT) and request.endpoint:
            resource = " ".join((request.method, request.endpoint))
            tags[FLASK_ENDPOINT] = request.endpoint

        if not span.get_tag(FLASK_URL_RULE) and request.url_rule and request.url_rule.rule:
            resource = " ".join((request.method, request.url_rule.rule))
            tags[FLASK_URL_RULE] = request.url_rule.rule
            if is_request_span and config._otel_trace_semantics_enabled:
                tags[http.ROUTE] = request.url_rule.rule
            # Side-channel tag for backend resource remapping; resource itself stays app-local.
            if request.script_root:
                tags[FLASK_RESOURCE_FULL] = " ".join((request.method, request.script_root + request.url_rule.rule))
    except Exception:
        log.debug("Failed to read the route of a Flask request", exc_info=True)
    return resource, tags


def _view_args(request):
    """The tags and path parameters of the view arguments."""
    tags = {}
    try:
        view_args = request.view_args if config.flask.get("collect_view_args") else None
        if not view_args:
            return tags, None
        for name, value in view_args.items():
            # DEV: view args can be string/int/float/path/uuid/etc
            #      https://flask.palletsprojects.com/en/1.1.x/api/#url-route-registrations
            is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
            try:
                tags[f"{FLASK_VIEW_ARGS}.{name}"] = value if is_number else str(value)
            except Exception:
                log.debug("Failed to read the view argument %s", name, exc_info=True)
        return tags, view_args
    except Exception:
        log.debug("Failed to read the view arguments of a Flask request", exc_info=True)
        return tags, None


def _report_route(request):
    """Report the matched route on the request span and on the active one, usually flask.application."""
    active_span = tracer.current_span()
    if active_span is None:
        return
    resource, tags = _route_tags(request, active_span, is_request_span=False)
    view_tags, path_params = _view_args(request)
    tags = {COMPONENT: config.flask.integration_name, **tags, **view_tags}
    if path_params is None:
        core.dispatch_event(ContextUpdateEvent(resource=resource, tags=tags))
    else:
        core.dispatch_event(
            WebRequestUpdateEvent(
                integration_config=config.flask, resource=resource, tags=tags, path_params=path_params
            )
        )

    ctx = core.current
    while ctx is not None and ctx.get_item("req_span") is None:
        ctx = ctx.parent
    if ctx is None:
        return
    # Also update the outer request span before start_response so timed-out workers keep the route resource.
    resource, tags = _route_tags(request, span_from_context(ctx), is_request_span=True)
    if route := tags.get(http.ROUTE):
        # Only with OTel semantics, which name the span from the normalized method and the route.
        core.dispatch_event(
            WebRequestUpdateEvent(
                context=ctx,
                integration_config=config.flask,
                resource=resource,
                resource_route=route,
                tags=tags,
                method=request.method,
            )
        )
    elif tags:
        core.dispatch_event(ContextUpdateEvent(context=ctx, resource=resource, tags=tags))


def _response_metadata(ctx, request, status, headers):
    span = span_from_context(ctx)
    code, _, _ = status.partition(" ")
    resource, tags = _route_tags(request, span, is_request_span=True)
    # Override root span resource name to be `<method> 404` for 404 requests
    # DEV: We do this because we want to make it easier to see all unknown requests together
    #      Also, we do this to reduce the cardinality on unknown urls
    # DEV: If we have an endpoint or url rule tag, then we don't need to do this,
    #      we still want `GET /product/<int:product_id>` grouped together,
    #      even if it is a 404
    route = tags.get(FLASK_URL_RULE) or span.get_tag(FLASK_URL_RULE)
    if not route and not tags.get(FLASK_ENDPOINT) and not span.get_tag(FLASK_ENDPOINT):
        resource = " ".join((request.method, code))
    view_tags, path_params = _view_args(request)
    response_headers, cookies = _response_headers(headers)
    return WebRequestUpdateEvent(
        context=ctx,
        resource=resource,
        tags={COMPONENT: config.flask.integration_name, **tags, **view_tags},
        method=request.method,
        status_code=code,
        path_params=path_params,
        response_headers=response_headers,
        route=route,
        response_cookies=cookies,
    )


def _response_headers(headers):
    cookies = {}
    try:
        for header in headers:
            if header[0] == "Set-Cookie":
                name, _, value = header[1].partition("=")
                cookies[name] = value
        return dict(headers), cookies
    except Exception:
        log.debug("Failed to read Flask response headers", exc_info=True)
        return None, cookies


def patch():
    """
    Patch `flask` module for tracing
    """
    # Check to see if we have patched Flask yet or not
    if getattr(flask, "_datadog_patch", False):
        return
    flask._datadog_patch = True

    core.dispatch("flask.patch", (flask_version,))
    # flask.app.Flask methods that have custom tracing (add metadata, wrap functions, etc)
    _w("flask", "Flask.wsgi_app", patched_wsgi_app)
    _w("flask", "Flask.dispatch_request", request_patcher("dispatch_request"))
    _w("flask", "Flask.preprocess_request", request_patcher("preprocess_request"))
    _w("flask", "Flask.add_url_rule", patched_add_url_rule)
    _w("flask", "Flask.endpoint", patched_endpoint)

    # Walk DispatcherMiddleware at construction so mounted sub-apps are discovered before any traffic.
    try:
        _w("werkzeug.middleware.dispatcher", "DispatcherMiddleware.__init__", patched_dispatcher_middleware_init)
    except (ImportError, AttributeError):
        log.debug("Failed to patch werkzeug DispatcherMiddleware.__init__ for endpoint discovery")

    _w("flask", "Flask.finalize_request", patched_finalize_request)

    if flask_version >= (2, 0, 0):
        _w("flask", "Flask.register_error_handler", patched_register_error_handler)
    else:
        _w("flask", "Flask._register_error_handler", patched__register_error_handler)

    flask_hooks = [
        "before_request",
        "after_request",
        "teardown_request",
        "teardown_appcontext",
    ]
    if flask_version < (2, 3, 0):
        flask_hooks.append("before_first_request")

    for hook in flask_hooks:
        _w("flask", f"Flask.{hook}", patched_flask_hook)
    _w("flask", "after_this_request", patched_flask_hook)

    flask_app_traces = [
        "process_response",
        "handle_exception",
        "handle_http_exception",
        "handle_user_exception",
        "do_teardown_request",
        "do_teardown_appcontext",
        "send_static_file",
    ]
    if flask_version < (2, 2, 0):
        flask_app_traces.append("try_trigger_before_first_request_functions")

    for name in flask_app_traces:
        _w("flask", f"Flask.{name}", simple_call_wrapper(f"flask.{name}"))
    # flask static file helpers
    _w("flask", "send_file", simple_call_wrapper("flask.send_file"))

    # flask.json.jsonify
    _w("flask", "jsonify", patched_jsonify)

    _w("flask.templating", "_render", patched_render)
    _w("flask", "render_template", _build_render_template_wrapper("render_template"))
    _w("flask", "render_template_string", _build_render_template_wrapper("render_template_string"))
    if werkzeug_version >= (2, 1, 0):
        try:
            _w("werkzeug.debug.tbtools", "DebugTraceback.render_debugger_html", patched_render_debugger_html)
        except AttributeError:
            log.debug("Failed to patch DebugTraceback.render_debugger_html, not supported by this werkzeug version")
    else:
        try:
            _w("werkzeug.debug.tbtools", "Traceback.render_summary", patched_render_debugger_html)
        except AttributeError:
            log.debug("Failed to patch Traceback.render_summary, not supported by this werkzeug version")

    bp_hooks = [
        "after_app_request",
        "after_request",
        "before_app_request",
        "before_request",
        "teardown_request",
        "teardown_app_request",
    ]
    if flask_version < (2, 3, 0):
        bp_hooks.append("before_app_first_request")

    for hook in bp_hooks:
        _w("flask", f"Blueprint.{hook}", patched_flask_hook)

    if config.flask["trace_signals"]:
        signals = [
            "template_rendered",
            "request_started",
            "request_finished",
            "request_tearing_down",
            "got_request_exception",
            "appcontext_tearing_down",
        ]
        # These were added in 0.11.0
        if flask_version >= (0, 11):
            signals.append("before_render_template")

        # These were added in 0.10.0
        if flask_version >= (0, 10):
            signals.append("appcontext_pushed")
            signals.append("appcontext_popped")
            signals.append("message_flashed")

        for signal in signals:
            module = "flask"

            # v0.9 missed importing `appcontext_tearing_down` in `flask/__init__.py`
            #  https://github.com/pallets/flask/blob/0.9/flask/__init__.py#L35-L37
            #  https://github.com/pallets/flask/blob/0.9/flask/signals.py#L52
            # DEV: Version 0.9 doesn't have a patch version
            if flask_version <= (0, 9) and signal == "appcontext_tearing_down":
                module = "flask.signals"

            # DEV: Patch `receivers_for` instead of `connect` to ensure we don't mess with `disconnect`
            _w(module, f"{signal}.receivers_for", patched_signal_receivers_for(signal))


def unpatch():
    if not getattr(flask, "_datadog_patch", False):
        return
    flask._datadog_patch = False

    props = [
        # Flask
        "Flask.wsgi_app",
        "Flask.dispatch_request",
        "Flask.add_url_rule",
        "Flask.endpoint",
        "Flask.preprocess_request",
        "Flask.process_response",
        "Flask.handle_exception",
        "Flask.handle_http_exception",
        "Flask.handle_user_exception",
        "Flask.do_teardown_request",
        "Flask.do_teardown_appcontext",
        "Flask.send_static_file",
        # Flask Hooks
        "Flask.before_request",
        "Flask.after_request",
        "Flask.teardown_request",
        "Flask.teardown_appcontext",
        # Blueprint Hooks
        "Blueprint.after_app_request",
        "Blueprint.after_request",
        "Blueprint.before_app_request",
        "Blueprint.before_request",
        "Blueprint.teardown_request",
        "Blueprint.teardown_app_request",
        # Signals
        "template_rendered.receivers_for",
        "request_started.receivers_for",
        "request_finished.receivers_for",
        "request_tearing_down.receivers_for",
        "got_request_exception.receivers_for",
        "appcontext_tearing_down.receivers_for",
        # Top level props
        "after_this_request",
        "send_file",
        "jsonify",
        "render_template",
        "render_template_string",
        "templating._render",
    ]

    props.append("Flask.finalize_request")

    if flask_version >= (2, 0, 0):
        props.append("Flask.register_error_handler")
    else:
        props.append("Flask._register_error_handler")

    # These were added in 0.11.0
    if flask_version >= (0, 11):
        props.append("before_render_template.receivers_for")

    # These were added in 0.10.0
    if flask_version >= (0, 10):
        props.append("appcontext_pushed.receivers_for")
        props.append("appcontext_popped.receivers_for")
        props.append("message_flashed.receivers_for")

    # These were removed in 2.2.0
    if flask_version < (2, 2, 0):
        props.append("Flask.try_trigger_before_first_request_functions")

    # These were removed in 2.3.0
    if flask_version < (2, 3, 0):
        props.append("Flask.before_first_request")
        props.append("Blueprint.before_app_first_request")

    try:
        import werkzeug.middleware.dispatcher as _wmd

        _u(_wmd.DispatcherMiddleware, "__init__")
    except (ImportError, AttributeError):
        pass

    for prop in props:
        # Handle 'flask.request_started.receivers_for'
        obj = flask

        # v0.9.0 missed importing `appcontext_tearing_down` in `flask/__init__.py`
        #  https://github.com/pallets/flask/blob/0.9/flask/__init__.py#L35-L37
        #  https://github.com/pallets/flask/blob/0.9/flask/signals.py#L52
        # DEV: Version 0.9 doesn't have a patch version
        if flask_version <= (0, 9) and prop == "appcontext_tearing_down.receivers_for":
            obj = flask.signals

        if "." in prop:
            attr, _, prop = prop.partition(".")
            obj = getattr(obj, attr, object())
        _u(obj, prop)


def patched_wsgi_app(wrapped, instance, args, kwargs):
    environ, start_response = args
    # Registration is gated on asm_config, not tracing — keep this above the tracing short-circuit.
    _collect_routes_once(instance, environ.get("SCRIPT_NAME") or "")
    if not is_tracing_enabled():
        return wrapped(*args, **kwargs)
    middleware = _FlaskWSGIMiddleware(wrapped, None, config.flask)
    return middleware(environ, start_response)


_collected_scripts_by_app: weakref.WeakKeyDictionary[flask.Flask, set[str]] = weakref.WeakKeyDictionary()


def _collect_flask_routes(app, script_name):
    """Register every rule in ``app.url_map`` into endpoint_collection, prefixed by ``script_name``."""
    try:
        url_map = app.url_map
    except Exception:
        return
    prefix = script_name.rstrip("/") if script_name else ""
    for rule in url_map.iter_rules():
        try:
            full_path = prefix + rule.rule
            # ``rule.methods is None`` means the route responds to every method — emit the ``*`` wildcard.
            methods: list[str] = ["*"] if rule.methods is None else list(rule.methods)
            for method in methods:
                endpoint_collection.add_endpoint(method, full_path, operation_name="flask.request")
        except Exception:
            log.debug("Failed to register Flask rule %r for endpoint collection", rule, exc_info=True)


def _walk_wsgi_mounts(wsgi_app, script_name):
    """Yield ``(flask_app, full_prefix)`` for every Flask app reachable through nested DispatcherMiddleware."""
    if _DispatcherMiddleware is not None and isinstance(wsgi_app, _DispatcherMiddleware):
        yield from _walk_wsgi_mounts(wsgi_app.app, script_name)
        parent = script_name.rstrip("/") if script_name else ""
        for mount_prefix, mounted in wsgi_app.mounts.items():
            yield from _walk_wsgi_mounts(mounted, parent + mount_prefix)
        return
    # ``app.wsgi_app`` is a bound method (``__self__`` is the Flask app); bare instances also match.
    target = getattr(wsgi_app, "__self__", wsgi_app)
    if isinstance(target, flask.Flask):
        yield target, script_name


def _collect_routes_once(app, script_name=""):
    """Walk ``app`` (and any DM reachable from its wsgi_app) once per ``(app, script_name)``."""
    if not appsec_telemetry_config.ENDPOINT_COLLECTION_ENABLED:
        return
    if not isinstance(app, flask.Flask):
        return
    # Normalize trailing ``/`` so ``/api`` and ``/api/`` share a cache entry (they register identically).
    script_name = script_name.rstrip("/")
    scripts = _collected_scripts_by_app.get(app)
    if scripts is None:
        scripts = set()
        try:
            _collected_scripts_by_app[app] = scripts
        except TypeError:
            # Unhashable Flask subclass — guard so it doesn't crash the request path.
            return
    if script_name in scripts:
        return
    scripts.add(script_name)
    try:
        _collect_flask_routes(app, script_name)
        # Safety net for Pattern A (DM assigned onto ``app.wsgi_app``): the eager DM-init walk normally
        # covers this; descending again here also catches DMs constructed before this app was patched.
        for sub_app, sub_prefix in _walk_wsgi_mounts(app.wsgi_app, script_name):
            if sub_app is app:
                continue
            _collect_routes_once(sub_app, sub_prefix)
    except Exception:
        log.debug("Failed to collect Flask routes for endpoint collection", exc_info=True)


def patched_dispatcher_middleware_init(wrapped, instance, args, kwargs):
    """Walk DM mounts eagerly at construction so sub-apps that never receive traffic still reach discovery."""
    wrapped(*args, **kwargs)
    if not appsec_telemetry_config.ENDPOINT_COLLECTION_ENABLED:
        return
    try:
        for sub_app, sub_prefix in _walk_wsgi_mounts(getattr(instance, "app", None), ""):
            _collect_routes_once(sub_app, sub_prefix)
        for mount_prefix, mounted in (getattr(instance, "mounts", None) or {}).items():
            for sub_app, sub_prefix in _walk_wsgi_mounts(mounted, mount_prefix):
                _collect_routes_once(sub_app, sub_prefix)
    except Exception:
        log.debug("Failed to walk DispatcherMiddleware mounts for endpoint collection", exc_info=True)


def patched_finalize_request(wrapped, instance, args, kwargs):
    """
    Wrapper for flask.app.Flask.finalize_request
    """
    rv = wrapped(*args, **kwargs)
    if getattr(rv, "is_sequence", False) and core.has_listeners(WebResponseBodyEvent.event_name):
        core.dispatch_event(WebResponseBodyEvent(context=core.current, body=rv.response, headers=rv.headers))
    return rv


def patched_render_debugger_html(wrapped, instance, args, kwargs):
    res = wrapped(*args, **kwargs)
    core.dispatch("werkzeug.render_debugger_html", (res,))
    return res


def patched_add_url_rule(wrapped, instance, args, kwargs):
    """Wrap views and re-walk under each known SCRIPT_NAME so late-registered routes reach endpoint discovery."""

    def _wrap(rule, endpoint=None, view_func=None, provide_automatic_options=None, **kwargs):
        wrapped_view = None
        if view_func is not None:
            # TODO: `if hasattr(view_func, 'view_class')` then this was generated from a `flask.views.View`
            #   should we do something special with these views? Change the name/resource? Add tags?
            core.dispatch("service_entrypoint.patch", (unwrap(view_func),))
            wrapped_view = wrap_view(instance, view_func, name=endpoint, resource=rule)
        result = wrapped(
            rule,
            endpoint=endpoint,
            view_func=wrapped_view,
            provide_automatic_options=provide_automatic_options,
            **kwargs,
        )
        if appsec_telemetry_config.ENDPOINT_COLLECTION_ENABLED:
            try:
                scripts = _collected_scripts_by_app.get(instance)
            except TypeError:
                scripts = None
            if scripts:
                for script_name in list(scripts):
                    _collect_flask_routes(instance, script_name)
        return result

    return _wrap(*args, **kwargs)


def patched_endpoint(wrapped, instance, args, kwargs):
    """Wrapper for flask.app.Flask.endpoint to ensure all endpoints are wrapped"""
    endpoint = kwargs.get("endpoint", args[0])

    def _wrapper(func):
        core.dispatch("service_entrypoint.patch", (unwrap(func),))
        return wrapped(endpoint)(wrap_function(instance, func, resource=endpoint))

    return _wrapper


def patched_flask_hook(wrapped, instance, args, kwargs):
    func = get_argument_value(args, kwargs, 0, "f")
    return wrapped(wrap_function(instance, func))


def _build_render_template_wrapper(name):
    name = "flask.%s" % name

    def traced_render(wrapped, instance, args, kwargs):
        if not is_tracing_enabled():
            return wrapped(*args, **kwargs)
        with core.context_with_event(
            TemplateRenderEvent(
                component=config.flask.integration_name,
                integration_config=config.flask,
                operation_name=name,
                service_mode=ServiceMode.RESOLVE_AFTER_START,
            )
        ):
            return wrapped(*args, **kwargs)

    return traced_render


def patched_render(wrapped, instance, args, kwargs):
    if not is_tracing_enabled():
        return wrapped(*args, **kwargs)

    template_position = 1 if flask_version >= (2, 2, 0) else 0
    try:
        template = get_argument_value(args, kwargs, template_position, "template")
    except ArgumentError:
        template = None

    # The functions of flask.templating are not traced, so this can also be the context of the view that called them.
    ctx = find_context_with_span()
    if ctx is None:
        return wrapped(*args, **kwargs)
    try:
        name = maybe_stringify(getattr(template, "name", None) or config.flask.get("template_default_name"))
    except Exception:
        log.debug("Failed to read the name of a Flask template", exc_info=True)
        name = None
    if name is not None:
        core.dispatch_event(ContextUpdateEvent(context=ctx, resource=name, tags={"flask.template_name": name}))
    return wrapped(*args, **kwargs)


def patched__register_error_handler(wrapped, instance, args, kwargs):
    def _wrap(key, code_or_exception, f):
        return wrapped(key, code_or_exception, wrap_function(instance, f))

    return _wrap(*args, **kwargs)


def patched_register_error_handler(wrapped, instance, args, kwargs):
    def _wrap(code_or_exception, f):
        return wrapped(code_or_exception, wrap_function(instance, f))

    return _wrap(*args, **kwargs)


def request_patcher(name):
    @with_tracing_enabled
    def _patched_request(wrapped, instance, args, kwargs):
        _report_route(flask.request)
        event = flask_span_event(
            f"flask.{name}",
            service=trace_utils.int_service(None, config.flask),
            ignored_exceptions=(NotFound,),
        )
        with core.context_with_event(event) as ctx:
            if core.has_listeners(WebRequestHandleEvent.event_name):
                core.dispatch_event(WebRequestHandleEvent(context=ctx, request=flask.request))
            return wrapped(*args, **kwargs)

    return _patched_request


def patched_signal_receivers_for(signal):
    def outer(wrapped, instance, args, kwargs):
        sender = get_argument_value(args, kwargs, 0, "sender")
        # See if they gave us the flask.app.Flask as the sender
        app = None
        if isinstance(sender, flask.Flask):
            app = sender
        for receiver in wrapped(*args, **kwargs):
            yield _wrap_call_with_tracing_check(receiver, app, func_name(receiver), signal=signal)

    return outer


def patched_jsonify(wrapped, instance, args, kwargs):
    if not is_tracing_enabled():
        return wrapped(*args, **kwargs)

    with core.context_with_event(flask_span_event("flask.jsonify", service_mode=ServiceMode.KEEP)):
        return wrapped(*args, **kwargs)
