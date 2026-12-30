from collections import deque
from functools import lru_cache

from tornado.routing import PathMatches
from tornado.web import HTTPError

from ddtrace import config
from ddtrace._trace.events import ServiceMode
from ddtrace.contrib._events.web_framework import WebFrameworkRequestEvent
from ddtrace.contrib._events.web_framework import blocked_response
from ddtrace.internal import core
from ddtrace.internal._exceptions import BlockingException
from ddtrace.internal._exceptions import find_exception
from ddtrace.internal.core.events.web import WebRequestBodyEvent
from ddtrace.internal.core.events.web import WebRequestInspectEvent
from ddtrace.internal.core.events.web import WebRequestUpdateEvent
from ddtrace.internal.core.events.web import WebResponseBodyEvent
from ddtrace.internal.logger import get_logger
from ddtrace.internal.utils import ArgumentError
from ddtrace.internal.utils import get_argument_value
from ddtrace.trace import tracer

from .constants import BLOCKED_RESPONSE_KEY
from .constants import CONFIG_KEY
from .constants import REQUEST_CONTEXT_KEY
from .stack_context import TracerStackContext


log = get_logger(__name__)


async def execute(func, handler, args, kwargs):
    """
    Wrap the handler execute method so that the entire request is within the same
    ``TracerStackContext``. This simplifies users code when the automatic ``Context``
    retrieval is used via ``Tracer.trace()`` method.
    """
    # retrieve tracing settings
    settings = handler.settings[CONFIG_KEY]
    service = settings["default_service"]
    distributed_tracing = settings["distributed_tracing"]

    request = handler.request
    method = getattr(request, "method", "")
    request_event = WebFrameworkRequestEvent(
        http_operation="tornado.request",
        component=config.tornado.integration_name,
        integration_config=config.tornado,
        service=service,
        request_method=method,
        request_url="",
        request_headers=request.headers,
        headers_case_sensitive=True,
        activate_distributed_headers=True,
        distributed_headers_config_override=distributed_tracing,
        tagged_by_updates=True,
        # Applications may replace the service.
        service_mode=ServiceMode.RESOLVE_ONCE,
    )
    with TracerStackContext():
        # on_finish ends the context, possibly after this coroutine returned
        with core.context_with_event(request_event, dispatch_end_event=False) as ctx:
            setattr(request, REQUEST_CONTEXT_KEY, ctx)
            protocol = getattr(request, "protocol", "http")
            host = getattr(request, "host", "")
            uri = getattr(request, "uri", "")
            full_url = f"{protocol}://{host}{uri}"
            query_string = getattr(request, "query", "")
            query_parameters = (
                request.arguments if hasattr(request, "arguments") else getattr(request, "query_arguments", {})
            )
            headers = {k.lower(): v for k, v in getattr(request, "headers", {}).items()}
            cookies = {k: handler.get_cookie(k) for k in handler.cookies.keys()}

            headers.pop("cookie", None)  # Remove Cookie from headers to avoid duplication

            http_route, path_params = _find_route(handler.application.default_router.rules, handler.request)
            if http_route is None and not config._otel_trace_semantics_enabled:
                # Without OTel semantics an unmatched request is reported with this placeholder route.
                http_route = _UNMATCHED_ROUTE
            core.dispatch_event(
                WebRequestUpdateEvent(
                    context=ctx,
                    method=method,
                    url=full_url,
                    query=query_string,
                    request_headers=headers,
                    raw_uri=full_url,
                    parsed_query=query_parameters,
                    peer_ip=request.remote_ip,
                    route=http_route,
                    headers_case_sensitive=True,
                    request_cookies=cookies,
                    path_params=path_params,
                )
            )

            def get_blocked_response(exc=None):
                return blocked_response(
                    ctx,
                    exc,
                    method=method,
                    get_url=lambda: full_url,
                    query=query_string,
                    integration_config=config.tornado,
                )

            inspect_event = WebRequestInspectEvent(context=ctx)
            core.dispatch_event(inspect_event)
            if inspect_event.blocking_exception is None:
                core.dispatch_event(WebRequestBodyEvent(context=ctx, request=request))
            blocked = get_blocked_response()
            if blocked is not None:
                # Tornado still has to run its own _execute, which releases the connection. It does not call the
                # method of a handler that already finished.
                _send_blocked_response(handler, ctx, blocked)
            try:
                return await func(*args, **kwargs)
            except BaseException as exc:
                if handler._finished and find_exception(exc, BlockingException):
                    # The response is complete and on_finish ended the request, so there is nothing left to block.
                    return None
                blocked = get_blocked_response(exc)
                if blocked is None:
                    raise
                future = _send_blocked_response(handler, ctx, blocked)
                if future is not None:
                    await future


def _send_blocked_response(handler, ctx, response):
    status, headers, body = response
    is_redirect = 300 <= status < 400 and bool(headers.get("location"))
    ctx.set_item(BLOCKED_RESPONSE_KEY, "redirect" if is_redirect else "page")
    try:
        handler.clear()
        handler.set_status(status)
        handler._transforms = ()
        if is_redirect:
            return handler.redirect(headers["location"], status=status)
        for name, value in headers.items():
            handler.set_header(name, value)
        return handler.finish(body)
    except Exception:
        # The application may have sent its headers or finished already, and finishing runs its on_finish.
        log.debug("failed to send the blocked response", exc_info=True)
        return None


# Regex group prefixes that mark a group as non-capturing (kept verbatim in the route).
# Full Python re syntax for groups starting with '(':
#   (?:...)   non-capturing group
#   (?=...)   positive lookahead
#   (?!...)   negative lookahead
#   (?<=...)  positive lookbehind
#   (?<!...)  negative lookbehind
#   (?>...)   atomic group
#   (?(...)   conditional group
#   (?P=name) named backreference  — NOT a capturing group despite starting with ?P
#
# Capturing groups — intentionally absent, they become %s in the route:
#   (...)         positional capturing group
#   (?P<name>...) named capturing group
#
# Comments — handled separately in _regex_to_route, removed entirely from the route:
#   (?#...)  inline comment — matches nothing, contributes nothing to the path
_NON_CAPTURING_PREFIXES = ("?:", "?=", "?!", "?<=", "?<!", "?>", "?(", "?P=")


@lru_cache(maxsize=512)
def _regex_to_route(pattern: str) -> str:
    """
    Convert a compiled regex pattern to an ``http.route``-style string.

    This mirrors what Tornado's ``PathMatches._find_groups`` produces: capturing
    groups (positional ``(...)`` and named ``(?P<name>...)``) are replaced with
    ``%s``, while non-capturing constructs (``(?:...)``, lookaheads, lookbehinds)
    are kept verbatim so the route remains readable.

    Unlike ``_find_groups`` this never returns ``None`` — it always produces a
    usable route string regardless of pattern complexity.
    """
    # Strip the anchors that Tornado's PathMatches.__init__ appends.
    if pattern.startswith("^"):
        pattern = pattern[1:]
    if pattern.endswith("$"):
        pattern = pattern[:-1]

    result = []
    i = 0
    n = len(pattern)

    while i < n:
        if pattern[i] == "\\":
            # Escaped character — copy both chars and move on.
            result.append(pattern[i : i + 2])
            i += 2
            continue

        if pattern[i] == "[":
            # Character class — copy verbatim until the closing ']'.
            # Inside '[…]', '(' is literal, not a group boundary.
            j = i + 1
            if j < n and pattern[j] == "^":
                j += 1
            # A ']' immediately after '[' or '[^' is a literal ']', not the end.
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                if pattern[j] == "\\":
                    j += 2
                else:
                    j += 1
            if j < n:
                j += 1  # skip the closing ']'
            result.append(pattern[i:j])
            i = j
            continue

        if pattern[i] != "(":
            result.append(pattern[i])
            i += 1
            continue

        # Peek past the opening parenthesis to decide whether this is capturing.
        suffix = pattern[i + 1 :]
        capturing = not any(suffix.startswith(p) for p in _NON_CAPTURING_PREFIXES)

        # Find the matching closing paren, respecting nesting and escapes.
        depth = 1
        j = i + 1
        while j < n and depth > 0:
            if pattern[j] == "\\":
                j += 2
            elif pattern[j] == "(":
                depth += 1
                j += 1
            elif pattern[j] == ")":
                depth -= 1
                j += 1
            else:
                j += 1

        if suffix.startswith("?#"):
            # Inline comment (?#...) — matches nothing, omit from route entirely.
            pass
        else:
            result.append("%s" if capturing else pattern[i:j])
        i = j

    return "".join(result)


def _path_for_path_match(matcher: PathMatches) -> str:
    if matcher._path is not None:
        return matcher._path

    return _regex_to_route(matcher.regex.pattern)


_UNMATCHED_ROUTE = "^$"


def _find_route(initial_rule_set, request):
    """
    We have to walk through the same chain of rules that tornado does to find a matching rule.
    """
    rules = deque()

    for rule in initial_rule_set:
        rules.append(rule)

    while len(rules) > 0:
        rule = rules.popleft()
        matcher = rule.matcher
        if (m := matcher.match(request)) is not None:
            if isinstance(matcher, PathMatches):
                path_args = m.get("path_args", []) or m.get("path_kwargs", {})
                return _path_for_path_match(matcher), path_args

            elif hasattr(rule.target, "rules"):
                rules.extendleft(reversed(rule.target.rules))

    return None, {}


def _on_flush(func, handler, args, kwargs):
    """
    Wrap the ``RequestHandler.flush`` method.
    """
    ctx = getattr(handler.request, REQUEST_CONTEXT_KEY, None)
    blocked = ctx.get_item(BLOCKED_RESPONSE_KEY) if ctx is not None else None
    # Products describe the page of a blocked request, but not a redirect.
    if ctx is not None and blocked != "redirect":
        event = WebResponseBodyEvent(
            context=ctx,
            integration_config=config.tornado,
            status_code=getattr(handler, "_status_code", None),
            headers=getattr(handler, "_headers", None),
            body=getattr(handler, "_write_buffer", []),
            is_blocked=blocked is not None,
        )
        core.dispatch_event(event)
        if event.blocking_exception is not None:
            raise event.blocking_exception
    return func(*args, **kwargs)


def on_finish(func, handler, args, kwargs):
    """
    Wrap the ``RequestHandler.on_finish`` method. This is the last executed method
    after the response has been sent, and it's used to retrieve and close the
    current request span (if available).
    """
    request = handler.request
    ctx = getattr(request, REQUEST_CONTEXT_KEY, None)
    # tornado calls this again if the application finishes the response twice
    if ctx is not None and not ctx.ended:
        # use the class name as a resource; if an handler is not available, the
        # default handler class will be used so we don't pollute the resource
        # space here
        klass = handler.__class__
        ctx.event.response_status_code = handler.get_status()
        core.dispatch_event(
            WebRequestUpdateEvent(
                context=ctx,
                resource=f"{klass.__module__}.{klass.__name__}",
                method=request.method,
                url=request.full_url().rsplit("?", 1)[0],
                query=request.query,
                status_code=handler.get_status(),
            )
        )
        ctx.dispatch_ended_event()
    return func(*args, **kwargs)


def log_exception(func, handler, args, kwargs):
    """
    Wrap the ``RequestHandler.log_exception``. This method is called when an
    Exception is not handled in the user code. In this case, we save the exception
    in the current active span. If the Tornado ``Finish`` exception is raised, this wrapper
    will not be called because ``Finish`` is not an exception.
    """
    # safe-guard: expected arguments -> log_exception(self, typ, value, tb)
    try:
        value = get_argument_value(args, kwargs, 1, "value")
    except ArgumentError:
        value = None

    if not value:
        return func(*args, **kwargs)

    # retrieve the current span
    current_span = tracer.current_span()

    if not current_span:
        return func(*args, **kwargs)

    if isinstance(value, HTTPError):
        # Tornado uses HTTPError exceptions to stop and return a status code that
        # is not a 2xx. In this case we want to check the status code to be sure that
        # only 5xx are traced as errors, while any other HTTPError exception is handled as
        # usual.
        if config._http_server.is_error_code(value.status_code):
            current_span.set_exc_info(*args)
    else:
        # any other uncaught exception should be reported as error
        current_span.set_exc_info(*args)

    return func(*args, **kwargs)
