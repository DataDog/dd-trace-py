import inspect
import sys
import types
from typing import Any
from typing import Mapping
from typing import Optional
import weakref

import starlette
from starlette import requests as starlette_requests
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from wrapt import wrap_function_wrapper as _w

from ddtrace import config
from ddtrace._trace.http_tags import copy_server_url_tags
from ddtrace._trace.http_tags import set_instrumentation_resource
from ddtrace._trace.otel.http.resource import INSTRUMENTATION_HTTP_ROUTE
from ddtrace._trace.otel.http.tags import set_otel_resource_for_method
from ddtrace.contrib import trace_utils
from ddtrace.contrib.internal.asgi.middleware import _DD_ROUTE_RESOURCE_RESOLVER
from ddtrace.contrib.internal.asgi.middleware import TraceMiddleware
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.ext import http
from ddtrace.internal import core
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal.compat import is_wrapted
from ddtrace.internal.endpoints import endpoint_collection
from ddtrace.internal.logger import get_logger
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.settings import env
from ddtrace.internal.telemetry import get_config as _get_config
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils import get_blocked
from ddtrace.internal.utils import set_argument_value
from ddtrace.internal.utils.cache import IdentityWeakKeyDictionary
from ddtrace.internal.utils.formats import asbool
from ddtrace.internal.utils.wrappers import unwrap as _u
from ddtrace.trace import Span
from ddtrace.trace import tracer
from ddtrace.vendor.packaging.version import parse as parse_version


log = get_logger(__name__)

config._add(
    "starlette",
    dict(
        _default_service=schematize_service_name("starlette"),
        request_span_name="starlette.request",
        distributed_tracing=True,
        obfuscate_404_resource=env.get("DD_ASGI_OBFUSCATE_404_RESOURCE", default=False),
        trace_asgi_websocket_messages=asbool(
            _get_config("DD_TRACE_WEBSOCKET_MESSAGES_ENABLED", default=_get_config("DD_ASGI_TRACE_WEBSOCKET", True))
        ),
        asgi_websocket_messages_inherit_sampling=asbool(
            _get_config("DD_TRACE_WEBSOCKET_MESSAGES_INHERIT_SAMPLING", default=True)
        )
        and asbool(_get_config("DD_TRACE_WEBSOCKET_MESSAGES_SEPARATE_TRACES", default=True)),
        websocket_messages_separate_traces=asbool(
            _get_config("DD_TRACE_WEBSOCKET_MESSAGES_SEPARATE_TRACES", default=True)
        ),
    ),
)


def get_version() -> str:
    return getattr(starlette, "__version__", "")


_STARLETTE_VERSION = parse_version(get_version())
_STARLETTE_VERSION_LTE_0_33_0 = _STARLETTE_VERSION <= parse_version("0.33.0")


def _supported_versions() -> dict[str, str]:
    return {"starlette": ">=0.14.0"}


def traced_init(wrapped, instance, args, kwargs):
    mw = list(kwargs.pop("middleware", None) or [])
    mw.insert(
        0,
        Middleware(
            TraceMiddleware,
            integration_config=config.starlette,
            span_modifier=_set_route_resource_resolver,
        ),
    )
    kwargs.update({"middleware": mw})

    wrapped(*args, **kwargs)


def traced_route_init(wrapped, _instance, args, kwargs):
    # Endpoint registration for the endpoint_collection is NOT done here because at
    # Route.__init__ time, we don't know the mount prefix for sub-app routes.
    # Instead, _collect_routes_from_app walks the full route tree on first request
    # and registers endpoints with their complete paths (mount prefix + local route).
    handler = get_argument_value(args, kwargs, 1, "endpoint")
    core.dispatch("service_entrypoint.patch", (inspect.unwrap(handler),))
    return wrapped(*args, **kwargs)


def _collect_routes_from_app(app, prefix=""):
    """Walk an ASGI app's route tree and register all endpoints with their full paths.

    Registered as a listener for the "asgi.collect_routes" core event, dispatched once
    on first request via the ASGI TraceMiddleware. At that point the app is fully
    constructed (all mounts done). Endpoint registration cannot happen at
    Route.__init__ time because the mount prefix is unknown then (sub-apps are
    created before being mounted).
    """
    routes = getattr(app, "routes", None)
    if not routes:
        return
    for route in routes:
        try:
            if isinstance(route, starlette.routing.Mount):
                mount_path = prefix + route.path
                _collect_routes_from_app(route, prefix=mount_path)
            elif hasattr(starlette.routing, "Host") and isinstance(route, starlette.routing.Host):
                # Host-based routing: recurse into the host's app without adding a path prefix
                _collect_routes_from_app(route, prefix=prefix)
            elif isinstance(route, starlette.routing.Route):
                full_path = prefix + route.path
                response_class = getattr(route, "response_class", None)
                media_type = getattr(response_class, "media_type", None)
                response_body_type = [media_type] if isinstance(media_type, str) else []
                response_code = getattr(route, "status_code", None)
                response_code = [response_code] if isinstance(response_code, int) else []
                for m in getattr(route, "methods", None) or []:
                    endpoint_collection.add_endpoint(
                        m,
                        full_path,
                        operation_name="fastapi.request",
                        response_body_type=response_body_type,
                        response_code=response_code,
                    )
        except Exception:
            log.debug("failed to collect endpoint for route %r", route, exc_info=True)


def _set_route_resource_resolver(_span: Span, scope: Mapping[str, Any]) -> None:
    datadog_context = scope.get("datadog")
    if datadog_context is not None:
        datadog_context[_DD_ROUTE_RESOURCE_RESOLVER] = _resolve_route_resource


def _resolve_route_resource(scope: Mapping[str, Any], span: Span) -> None:
    """Resolve a Starlette route template before ASGI finishes the request span."""
    # FastAPI can resolve the route without populating resource_paths.
    # Preserve named spans and apply the resolved template to unnamed mounted
    # spans; fallback matching cannot traverse FastAPI's included routers.
    effective_path = _get_fastapi_effective_path(scope)
    if effective_path:
        if not span._get_attribute(http.ROUTE):
            _set_route_resource(span, scope.get("method"), effective_path)
            span._set_attribute(http.ROUTE, effective_path)
        return

    app = scope.get("app")
    route_match = _find_matching_route_path_cached(app, scope)
    if route_match is None:
        return

    path, is_route = route_match
    method = scope.get("method")
    _set_route_resource(span, method, path)
    if is_route:
        span._set_attribute(http.ROUTE, path)


# Fallback route matching walks every route, and it runs for each request that
# never reached a route handler (CORS preflight, 404s, other short-circuiting
# middleware), before the span finishes and again at teardown. Results only
# depend on a few scope values, so they are cached per app, up to this many
# distinct requests per app. The oldest entry is dropped when the cache is full.
_ROUTE_MATCH_CACHE_MAXSIZE = 1024
_MISSING = object()


class _RouteMatchCache:
    __slots__ = (
        "route_ids",
        "known_matches",
        "route_matches",
        "route_refs",
        "stale",
        "cacheable",
        "uses_host",
        "results",
    )

    # Each result is stored with the number of top-level routes the walk checked
    # and whether it checked all of them. A walk that stopped at a full match
    # only depends on the routes before and at that match, so a cache hit only
    # compares those routes, instead of walking every top-level route.

    def __init__(self, routes: Any) -> None:
        # Routes are only held weakly. Their endpoints can refer back to the app
        # (closures, bound methods), and a strong reference from this cache value
        # would keep the app, its weak key, alive forever. The ids detect added,
        # removed, replaced or reordered top-level routes; the weakref callbacks
        # mark the cache stale once a recorded route is freed, so a new route
        # reusing its id is never mistaken for it.
        stale: list[bool] = []
        self.stale = stale
        self.route_ids = list(map(id, routes))
        # The matches() each top-level route had when the cache was built, so a
        # matcher installed later (on the route or its class) is noticed on a hit.
        self.known_matches = _known_route_matches()
        self.route_matches = self._stock_matches(routes)
        self.uses_host = False
        self.results: dict[tuple, tuple[Optional[tuple[str, bool]], int, bool]] = {}
        try:
            self.route_refs = [weakref.ref(route, lambda _ref: stale.append(True)) for route in routes]
        except TypeError:
            # A route that cannot be weakly referenced: match without caching.
            self.route_refs = []
            self.cacheable = False
            return
        self.cacheable = self._base_matches_is_stock() and self._scan(
            routes, self.known_matches, getattr(starlette.routing, "Host", None), set()
        )

    def _base_matches_is_stock(self) -> bool:
        """Return False if Route.matches was replaced on the class.

        FastAPI's APIRoute.matches calls it, so an APIRoute can depend on a
        replacement while its own matches() is still the stock one.
        """
        return id(starlette.routing.Route.matches) in self.known_matches

    def _stock_matches(self, routes: Any) -> list:
        """Return each route's matches() if it is a stock one, else None.

        A custom matches() can refer back to the app, like the routes above, so
        the cache must not hold a reference to it.
        """
        known_matches = self.known_matches
        return [func if id(func) in known_matches else None for func in map(_unbound_matches, routes)]

    def _scan(self, routes: Any, known_matches: frozenset[int], host_class: Any, seen: set[int]) -> bool:
        """Return True if every route the matcher can visit matches on cache-key scope values only."""
        if id(routes) in seen:
            return True
        seen.add(id(routes))
        for route in routes:
            is_host_route = host_class is not None and isinstance(route, host_class)
            if not isinstance(route, (starlette.routing.Route, starlette.routing.Mount)) and not is_host_route:
                # _match_route_path never calls matches() on these routes.
                continue
            # Check the callable the matcher will actually call: a matches() set on
            # the route instance overrides the one on its class.
            if id(_unbound_matches(route)) not in known_matches:
                return False
            if is_host_route:
                self.uses_host = True
            if not isinstance(route, starlette.routing.Route):
                child_routes = getattr(route.app, "routes", None)
                if child_routes and not self._scan(child_routes, known_matches, host_class, seen):
                    return False
        return True

    def is_valid_for(self, routes: Any, checked: int, exhausted: bool) -> bool:
        """Return True if the first ``checked`` routes are the recorded ones, in order.

        ``exhausted`` means the walk checked every route, so the route count must match too.
        """
        if self.stale or not self._base_matches_is_stock():
            return False
        route_ids = self.route_ids
        if exhausted:
            if len(routes) != len(route_ids) or list(map(id, routes)) != route_ids:
                return False
            checked = len(route_ids)
        elif len(routes) < checked or list(map(id, routes[:checked])) != route_ids[:checked]:
            return False
        # Same routes: also confirm they still use the matcher that was vetted.
        return self._stock_matches(routes[:checked]) == self.route_matches[:checked]

    def key(self, scope: Mapping[str, Any]) -> tuple:
        host = None
        if self.uses_host:
            for name, value in scope.get("headers") or ():
                if name == b"host":
                    host = value
                    break
        return (scope.get("type"), scope.get("method"), scope.get("path"), scope.get("root_path", ""), host)

    def store(self, key: tuple, result: tuple[Optional[tuple[str, bool]], int, bool]) -> None:
        results = self.results
        try:
            while len(results) >= _ROUTE_MATCH_CACHE_MAXSIZE:
                del results[next(iter(results))]
        except (KeyError, RuntimeError, StopIteration):
            # Another thread changed the cache at the same time; skip caching this result.
            return
        results[key] = result


_route_match_caches: IdentityWeakKeyDictionary[Any, _RouteMatchCache] = IdentityWeakKeyDictionary()


def _unbound_matches(route: Any) -> Any:
    route_matches = getattr(route, "matches", None)
    # Only unwrap a plain bound method. A wrapt wrapper also exposes __func__, but
    # it is the function being wrapped, not the one that will be called.
    return route_matches.__func__ if type(route_matches) is types.MethodType else route_matches


def _is_stock_matches(func: Any, module_name: str) -> bool:
    """Return True if func looks like the matches() defined in module_name, not a replacement or wrapper."""
    return type(func) is types.FunctionType and func.__module__ == module_name and not hasattr(func, "__wrapped__")


def _capture_stock_matches(owners: tuple, module_name: str) -> tuple:
    stock = []
    for owner in owners:
        func = getattr(owner, "matches", None)
        if owner is not None and _is_stock_matches(func, module_name):
            stock.append(func)
    return tuple(stock)


# Captured once, the first time patch() runs (starlette may still be importing
# when this module loads). A matches() put on these classes later, or one that
# replaced them earlier, is not in this list, so routes using it are never cached.
_starlette_stock_matches: Optional[tuple] = None
_fastapi_stock_matches: Optional[tuple] = None


def _capture_starlette_stock_matches() -> None:
    global _starlette_stock_matches
    if _starlette_stock_matches is None:
        _starlette_stock_matches = _capture_stock_matches(
            (starlette.routing.Route, starlette.routing.Mount, getattr(starlette.routing, "Host", None)),
            "starlette.routing",
        )


def _known_route_matches() -> frozenset[int]:
    """Return ids of the matches() functions that only depend on type, method, path, root_path and host.

    They are compared by id because a wrapt wrapper is equal to the function it
    wraps. The captured tuples keep the functions alive, so an id is never reused.
    """
    global _fastapi_stock_matches
    # FastAPI-only instrumentation never runs Starlette's patch(), so capture here too.
    _capture_starlette_stock_matches()
    # FastAPI's APIRoute.matches only reads its effective route context from the
    # scope. Fallback matching runs only when there is none (see _resolve_route_resource).
    # FastAPI may be imported after this module, so its matcher is captured the
    # first time it is seen.
    if _fastapi_stock_matches is None:
        fastapi_routing = sys.modules.get("fastapi.routing")
        api_route = getattr(fastapi_routing, "APIRoute", None)
        if api_route is not None:
            _fastapi_stock_matches = _capture_stock_matches((api_route,), "fastapi.routing")
    return frozenset(map(id, (_starlette_stock_matches or ()) + (_fastapi_stock_matches or ())))


def _find_matching_route_path_cached(app: Any, scope: Mapping[str, Any]) -> Optional[tuple[str, bool]]:
    routes = getattr(app, "routes", None)
    if not routes:
        return None

    try:
        cache = _route_match_caches.get(app)
        if cache is None:
            cache = _route_match_caches[app] = _RouteMatchCache(routes)
    except TypeError:
        # The app cannot be weakly referenced: match without caching.
        return _find_matching_route_path(routes, scope)

    if not cache.cacheable:
        # Results are never stored for this app, so there is nothing to look up or validate.
        return _find_matching_route_path(routes, scope)

    entry = cache.results.get(cache.key(scope), _MISSING)
    if entry is not _MISSING and cache.is_valid_for(routes, entry[1], entry[2]):
        return entry[0]

    result, checked, exhausted = _find_matching_route_path_and_stop(routes, scope)
    if cache.is_valid_for(routes, checked, exhausted):
        cache.store(cache.key(scope), (result, checked, exhausted))
    else:
        # The routes changed since the cache was built, maybe during this walk: start
        # over, without storing a result that may come from the old routes.
        _route_match_caches[app] = _RouteMatchCache(routes)
    return result


def _find_matching_route_path(routes: Any, scope: Mapping[str, Any], prefix: str = "") -> Optional[tuple[str, bool]]:
    return _find_matching_route_path_and_stop(routes, scope, prefix)[0]


def _find_matching_route_path_and_stop(
    routes: Any, scope: Mapping[str, Any], prefix: str = ""
) -> tuple[Optional[tuple[str, bool]], int, bool]:
    """Return the match, the number of routes checked, and whether every route was checked.

    The walk stops at the first full match, so routes after it cannot change the result.
    """
    if not routes:
        return None, 0, True

    partial_match = None
    for index, route in enumerate(routes):
        route_match = _match_route_path(route, scope, prefix)
        if route_match is None:
            continue

        match, resolved_route = route_match
        if match == starlette.routing.Match.FULL:
            return resolved_route, index + 1, False
        if match == starlette.routing.Match.PARTIAL and partial_match is None:
            partial_match = resolved_route

    return partial_match, len(routes), True


def _match_route_path(route: Any, scope: Mapping[str, Any], prefix: str) -> Optional[tuple[Any, tuple[str, bool]]]:
    host_class = getattr(starlette.routing, "Host", None)
    is_host_route = host_class is not None and isinstance(route, host_class)
    if not isinstance(route, (starlette.routing.Route, starlette.routing.Mount)) and not is_host_route:
        return None

    match, child_scope = route.matches(scope)
    if match == starlette.routing.Match.NONE:
        return None

    if isinstance(route, starlette.routing.Route):
        return match, (prefix + route.path, True)

    child_routes = getattr(route.app, "routes", None)
    if child_routes:
        updated_scope = dict(scope)
        updated_scope.update(child_scope)
        path_prefix = prefix if is_host_route else prefix + route.path
        child_match = _find_matching_route_path(child_routes, updated_scope, path_prefix)
        if child_match is not None:
            return match, child_match

    if isinstance(route, starlette.routing.Mount):
        return match, (prefix + route.path, False)
    return None


def patch():
    if getattr(starlette, "_datadog_patch", False):
        return

    starlette._datadog_patch = True

    _w("starlette.applications", "Starlette.__init__", traced_init)
    _capture_starlette_stock_matches()

    core.on("asgi.collect_routes", _collect_routes_from_app)

    # We need to check that Fastapi instrumentation hasn't already patched these
    if not is_wrapted(starlette.routing.Route.__init__):
        _w("starlette.routing", "Route.__init__", traced_route_init)
    if not is_wrapted(starlette.routing.Route.handle):
        _w("starlette.routing", "Route.handle", traced_handler)
    if not is_wrapted(starlette.routing.Mount.handle):
        _w("starlette.routing", "Mount.handle", traced_handler)

    if not is_wrapted(starlette.background.BackgroundTasks.add_task):
        _w("starlette.background", "BackgroundTasks.add_task", _trace_background_tasks(starlette))


def unpatch():
    if not getattr(starlette, "_datadog_patch", False):
        return

    starlette._datadog_patch = False

    core.reset_listeners("asgi.collect_routes", _collect_routes_from_app)

    _u(starlette.applications.Starlette, "__init__")

    # We need to check that Fastapi instrumentation hasn't already unpatched these
    if is_wrapted(starlette.routing.Route.handle):
        _u(starlette.routing.Route, "handle")

    if is_wrapted(starlette.routing.Mount.handle):
        _u(starlette.routing.Mount, "handle")

    if is_wrapted(starlette.background.BackgroundTasks.add_task):
        _u(starlette.background.BackgroundTasks, "add_task")


def _is_duplicate_route_call(scope: dict, instance: Any) -> bool:
    seen_routes = scope["datadog"].setdefault("_dd_seen_routes", set())
    # Route objects are app-lifetime singletons so id() is stable for the duration of the request.
    if id(instance) in seen_routes:
        return True
    seen_routes.add(id(instance))
    return False


def _get_fastapi_effective_path(scope: Mapping[str, Any]) -> Optional[str]:
    effective_route_context = scope.get("fastapi", {}).get("effective_route_context")
    if effective_route_context is None:
        return None
    return getattr(effective_route_context, "path_format", None)


def _set_route_resource(span: Span, method: Optional[str], route: str) -> None:
    resource = f"{method} {route}" if method else route
    set_instrumentation_resource(span, resource)
    if config._otel_trace_semantics_enabled and method:
        set_otel_resource_for_method(span, method, route)
        span._set_ctx_item(INSTRUMENTATION_HTTP_ROUTE, route)


def traced_handler(wrapped, instance, args, kwargs):
    # Since handle can be called multiple times for one request, we take the path of each instance
    # Then combine them at the end to get the correct resource names
    scope: Optional[dict[str, Any]] = get_argument_value(args, kwargs, 0, "scope")
    if not scope:
        return wrapped(*args, **kwargs)

    # Our ASGI TraceMiddleware has not been called, skip since
    # we won't have a request span to attach this information onto
    # DEV: This can happen if patching happens after the app has been created
    if "datadog" not in scope:
        log.warning("datadog context not present in ASGI request scope, trace middleware may be missing")
        return wrapped(*args, **kwargs)

    # FastAPI >= 0.137 calls super().handle() from APIRoute.handle, causing traced_handler to fire
    # twice for the same route instance on a single request, which doubles resource_paths.
    if _is_duplicate_route_call(scope, instance):
        return wrapped(*args, **kwargs)

    request_spans: list[Span] = scope["datadog"].get("request_spans", [])

    full_path = _get_fastapi_effective_path(scope)

    # Only accumulate resource_paths for the pre-0.137 path; when full_path is available,
    # the composed path is read directly from effective_route_context and resource_paths
    # is never consumed.
    if full_path is None:
        if "resource_paths" not in scope["datadog"]:
            scope["datadog"]["resource_paths"] = [instance.path]
        else:
            scope["datadog"]["resource_paths"].append(instance.path)

    resource_paths: list[str] = scope["datadog"].get("resource_paths", [])

    if full_path is not None:
        if request_spans:
            _set_route_resource(request_spans[0], scope.get("method"), full_path)
            request_spans[0]._set_attribute(http.ROUTE, full_path)
    elif len(request_spans) == len(resource_paths):
        # Iterate through the request_spans and assign the correct resource name to each
        for index, span in enumerate(request_spans):
            # We want to set the full resource name on the first request span
            # And one part less of the full resource name for each proceeding request span
            # e.g. full path is /subapp/hello/{name}, first request span gets that as resource name
            # Second request span gets /hello/{name}
            path = "".join(resource_paths[index:])

            _set_route_resource(span, scope.get("method"), path)
            # route should only be in the root span
            if index == 0:
                span._set_attribute(http.ROUTE, path)
    # at least always update the root asgi span resource name request_spans[0].resource = "".join(resource_paths)
    elif request_spans and resource_paths:
        route = "".join(resource_paths)
        _set_route_resource(request_spans[0], scope.get("method"), route)
        request_spans[0]._set_attribute(http.ROUTE, route)
    else:
        log.debug(
            "unable to update the request span resource name, request_spans:%r, resource_paths:%r",
            request_spans,
            resource_paths,
        )
    # Only run ASM/WAF processing on the final Route handler, not on intermediate Mount handlers.
    # With sub-applications, traced_handler is called for each routing layer (Mount then Route).
    # Running ASM on Mount would cause duplicate WAF triggers and incomplete path_params.
    if isinstance(instance, starlette.routing.Route):
        request_cookies = ""
        for name, value in scope.get("headers", []):
            if name == b"cookie":
                request_cookies = value.decode("utf-8", errors="ignore")
                break

        if request_spans:
            core.dispatch("starlette.route.handle", (scope, request_spans[0].get_tag(http.ROUTE)))

            trace_utils.set_http_meta(
                request_spans[0],
                "starlette",
                request_path_params=scope.get("path_params"),
                request_cookies=starlette_requests.cookie_parser(request_cookies),
                route=request_spans[0].get_tag(http.ROUTE),
            )
        core.dispatch("asgi.start_request", ("starlette",))
        blocked = get_blocked()
        if blocked:
            raise BlockingException(blocked)

    # https://github.com/encode/starlette/issues/1336
    if _STARLETTE_VERSION_LTE_0_33_0 and len(request_spans) > 1:
        copy_server_url_tags(request_spans[0], request_spans[-1])

    return wrapped(*args, **kwargs)


def _trace_background_tasks(module):
    def traced_background_tasks(wrapped, instance, args, kwargs):
        if not is_tracing_enabled():
            return wrapped(*args, **kwargs)

        task = get_argument_value(args, kwargs, 0, "func")
        current_span = tracer.current_span()
        module_name = getattr(module, "__name__", "<unknown>")
        task_name = getattr(task, "__name__", "<unknown>")

        async def traced_task(*args, **kwargs):
            with tracer.start_span(
                f"{module_name}.background_task", resource=task_name, child_of=None, activate=True
            ) as span:
                if current_span:
                    span.link_span(current_span.context)
                if inspect.iscoroutinefunction(task):
                    await task(*args, **kwargs)
                else:
                    await run_in_threadpool(task, *args, **kwargs)

        args, kwargs = set_argument_value(args, kwargs, 0, "func", traced_task)
        return wrapped(*args, **kwargs)

    return traced_background_tasks
