from collections.abc import Awaitable
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import MutableMapping
from collections.abc import Sequence
import functools
from types import ModuleType
from types import TracebackType
from typing import TYPE_CHECKING
from typing import Any
from typing import Callable
from typing import Optional
from typing import TypedDict
from typing import TypeVar
from typing import Union

from ddtrace.appsec._iast._constants import IAST
from ddtrace.appsec._iast._iast_request_context_base import get_iast_stacktrace_reported
from ddtrace.appsec._iast._iast_request_context_base import is_iast_request_enabled
from ddtrace.appsec._iast._iast_request_context_base import set_iast_request_endpoint
from ddtrace.appsec._iast._iast_request_context_base import set_iast_stacktrace_reported
from ddtrace.appsec._iast._logs import iast_instrumentation_wrapt_debug_log
from ddtrace.appsec._iast._logs import iast_propagation_listener_log_log
from ddtrace.appsec._iast._metrics import _set_metric_iast_instrumented_source
from ddtrace.appsec._iast._patch_modules import WrapFunctonsForIAST
from ddtrace.appsec._iast._taint_tracking import OriginType
from ddtrace.appsec._iast._taint_tracking import origin_to_str
from ddtrace.appsec._iast._taint_tracking._taint_objects import taint_pyobject
from ddtrace.appsec._iast._taint_tracking._taint_objects_base import is_pyobject_tainted
from ddtrace.appsec._iast._taint_utils import taint_dictionary
from ddtrace.appsec._iast._taint_utils import taint_structure
from ddtrace.appsec._iast.secure_marks.sanitizers import cmdi_sanitizer
from ddtrace.internal import core
from ddtrace.internal.logger import get_logger
from ddtrace.internal.module import ModuleWatchdog
from ddtrace.internal.settings.asm import config as asm_config
from ddtrace.internal.span_bus import span_from_context


if TYPE_CHECKING:
    from aiohttp.web_request import BaseRequest
    from aiohttp.web_response import StreamResponse


_Result = TypeVar("_Result")


class _StarletteScope(TypedDict, total=False):
    method: str
    path_params: dict[str, Any]


MessageMapContainer: Optional[type[MutableMapping[object, object]]] = None


# Only capture MessageMapContainer if the application (or another dependency)
# imports google._upb._message on its own: importing it ourselves here would
# force-load protobuf's upb backend during bootstrap, which the module-cloning
# cleanup then unloads and can cause a second upb module to be loaded later,
# breaking isinstance checks against it.
@ModuleWatchdog.after_module_imported("google._upb._message")
def _(module: ModuleType) -> None:
    global MessageMapContainer
    MessageMapContainer = getattr(module, "MessageMapContainer", None)


log = get_logger(__name__)


def _on_request_init(
    wrapped: Callable[..., None], instance: Any, args: tuple[object, ...], kwargs: dict[str, object]
) -> None:
    wrapped(*args, **kwargs)
    if is_iast_request_enabled():
        try:
            instance.query_string = taint_pyobject(
                pyobject=instance.query_string,
                source_name=origin_to_str(OriginType.QUERY),
                source_value=instance.query_string,
                source_origin=OriginType.QUERY,
            )
            instance.path = taint_pyobject(
                pyobject=instance.path,
                source_name=origin_to_str(OriginType.PATH),
                source_value=instance.path,
                source_origin=OriginType.PATH,
            )
        except Exception:
            iast_propagation_listener_log_log("Unexpected exception while tainting pyobject", exc_info=True)


def _on_flask_patch(flask_version: tuple[int, int, int]) -> None:
    """Handle Flask framework patch event.

    Args:
        flask_version: The version tuple of Flask being patched
    """
    if asm_config._iast_enabled:
        try:
            iast_funcs = WrapFunctonsForIAST()

            iast_funcs.wrap_function(
                "werkzeug.datastructures",
                "Headers.items",
                functools.partial(if_iast_taint_yield_tuple_for, (OriginType.HEADER_NAME, OriginType.HEADER)),
            )

            iast_funcs.wrap_function(
                "werkzeug.datastructures",
                "EnvironHeaders.__getitem__",
                functools.partial(if_iast_taint_returned_object_for, OriginType.HEADER, False),
            )
            # Since werkzeug 3.1.0 get doesn't call to __getitem__
            iast_funcs.wrap_function(
                "werkzeug.datastructures",
                "EnvironHeaders.get",
                functools.partial(if_iast_taint_returned_object_for, OriginType.HEADER, False),
            )
            _set_metric_iast_instrumented_source(OriginType.HEADER_NAME)
            _set_metric_iast_instrumented_source(OriginType.HEADER)

            iast_funcs.wrap_function(
                "werkzeug.datastructures",
                "ImmutableMultiDict.__getitem__",
                functools.partial(if_iast_taint_returned_object_for, OriginType.PARAMETER, False),
            )
            _set_metric_iast_instrumented_source(OriginType.PARAMETER)

            if flask_version >= (2, 0, 0):
                # instance.query_string: raising an error on werkzeug/_internal.py "AttributeError: read only property"
                iast_funcs.wrap_function("werkzeug.wrappers.request", "Request.__init__", _on_request_init)

            _set_metric_iast_instrumented_source(OriginType.PATH)
            _set_metric_iast_instrumented_source(OriginType.QUERY)

            iast_funcs.wrap_function(
                "werkzeug.wrappers.request",
                "Request.get_data",
                functools.partial(taint_dictionary, OriginType.BODY, OriginType.BODY),
            )
            iast_funcs.wrap_function(
                "werkzeug.wrappers.request",
                "Request.get_json",
                functools.partial(taint_dictionary, OriginType.BODY, OriginType.BODY),
            )

            _set_metric_iast_instrumented_source(OriginType.BODY)

            if flask_version < (2, 0, 0):
                iast_funcs.wrap_function(
                    "werkzeug._internal",
                    "_DictAccessorProperty.__get__",
                    functools.partial(if_iast_taint_returned_object_for, OriginType.QUERY, False),
                )
                _set_metric_iast_instrumented_source(OriginType.QUERY)

            iast_funcs.patch()

            # Instrumented on _ddtrace.appsec._asm_request_context._on_wrapped_view
            _set_metric_iast_instrumented_source(OriginType.PATH_PARAMETER)

            # Instrumented on _on_set_request_tags_iast
            _set_metric_iast_instrumented_source(OriginType.COOKIE_NAME)
            _set_metric_iast_instrumented_source(OriginType.COOKIE)
            _set_metric_iast_instrumented_source(OriginType.PARAMETER_NAME)

            iast_instrumentation_wrapt_debug_log("Patching flask correctly")
        except Exception:
            iast_instrumentation_wrapt_debug_log("Unexpected exception while patching Flask", exc_info=True)


def _iast_on_wrapped_view(kwargs: dict[str, Any]) -> dict[str, object]:
    # If IAST is enabled, taint the Flask function kwargs (path parameters)
    if kwargs and asm_config._iast_enabled:
        if not is_iast_request_enabled():
            return kwargs

        _kwargs = {}
        for k, v in kwargs.items():
            _kwargs[k] = taint_pyobject(
                pyobject=v, source_name=k, source_value=v, source_origin=OriginType.PATH_PARAMETER
            )
        return _kwargs
    return kwargs


def _on_wsgi_environ(
    wrapped: Callable[..., _Result], _instance: object, args: tuple[object, ...], kwargs: dict[str, object]
) -> _Result:
    if is_iast_request_enabled():
        return wrapped(*((taint_structure(args[0], OriginType.HEADER_NAME, OriginType.HEADER),) + args[1:]), **kwargs)

    return wrapped(*args, **kwargs)


def _on_django_patch() -> None:
    """Handle Django framework patch event."""
    if asm_config._iast_enabled:
        try:
            iast_funcs = WrapFunctonsForIAST()

            iast_funcs.wrap_function(
                "django.http.request",
                "QueryDict.__getitem__",
                functools.partial(if_iast_taint_returned_object_for, OriginType.PARAMETER, False),
            )
            iast_funcs.wrap_function("django.utils.shlex", "quote", cmdi_sanitizer)

            iast_funcs.patch()

            # we instrument those sources on _on_django_func_wrapped
            _set_metric_iast_instrumented_source(OriginType.HEADER_NAME)
            _set_metric_iast_instrumented_source(OriginType.HEADER)
            _set_metric_iast_instrumented_source(OriginType.PATH_PARAMETER)
            _set_metric_iast_instrumented_source(OriginType.PATH)
            _set_metric_iast_instrumented_source(OriginType.COOKIE)
            _set_metric_iast_instrumented_source(OriginType.COOKIE_NAME)
            _set_metric_iast_instrumented_source(OriginType.PARAMETER)
            _set_metric_iast_instrumented_source(OriginType.PARAMETER_NAME)
            _set_metric_iast_instrumented_source(OriginType.BODY)
            iast_instrumentation_wrapt_debug_log("Patching Django correctly")
        except Exception:
            iast_instrumentation_wrapt_debug_log("Unexpected exception while patching Django", exc_info=True)


def _on_django_middleware(ctx: core.ExecutionContext[core.Event], call_trace: bool = True, **kwargs: object) -> None:
    if not asm_config._iast_enabled or not is_iast_request_enabled():
        return

    request = ctx.find_item("request")
    if request:
        _taint_django_func_call(request, {})


def _on_django_func_wrapped(
    fn_args: tuple[object, ...], fn_kwargs: dict[str, Any], first_arg_expected_type: type[object], *_: object
) -> None:
    # If IAST is enabled, and we're wrapping a Django view call, taint the kwargs (view's
    # path parameters)
    if asm_config._iast_enabled and fn_args and isinstance(fn_args[0], first_arg_expected_type):
        if not is_iast_request_enabled():
            return

        _taint_django_func_call(fn_args[0], fn_kwargs)


def _taint_django_func_call(http_req: Any, kwargs: dict[str, Any]) -> None:
    resolver_match = getattr(http_req, "resolver_match", None)
    if resolver_match is not None:
        set_iast_request_endpoint(http_req.method, resolver_match.route)

    http_req.COOKIES = taint_structure(http_req.COOKIES, OriginType.COOKIE_NAME, OriginType.COOKIE)
    if (
        getattr(http_req, "_body", None) is not None
        and len(http_req._body) > 0
        and not is_pyobject_tainted(getattr(http_req, "_body", None))
    ):
        try:
            http_req._body = taint_pyobject(
                http_req._body,
                source_name=origin_to_str(OriginType.BODY),
                source_value=http_req._body,
                source_origin=OriginType.BODY,
            )
        except AttributeError:
            log.debug("IAST can't set attribute http_req._body", exc_info=True)
    # This condition is only for testing purposes.
    # In real applications, http_req.body is typically a property that can be set.
    # Here we check if it's not a property to handle test cases where body is directly assigned.
    elif (
        getattr(http_req, "body", None) is not None
        and not isinstance(getattr(http_req, "body", None), property)
        and len(http_req.body) > 0
        and not is_pyobject_tainted(getattr(http_req, "body", None))
    ):
        try:
            http_req.body = taint_pyobject(
                http_req.body,
                source_name=origin_to_str(OriginType.BODY),
                source_value=http_req.body,
                source_origin=OriginType.BODY,
            )
        except AttributeError:
            iast_propagation_listener_log_log("IAST can't set attribute http_req.body", exc_info=True)

    http_req.GET = taint_structure(http_req.GET, OriginType.PARAMETER_NAME, OriginType.PARAMETER)
    http_req.POST = taint_structure(http_req.POST, OriginType.PARAMETER_NAME, OriginType.BODY)
    http_req.headers = taint_structure(http_req.headers, OriginType.HEADER_NAME, OriginType.HEADER)
    http_req.path = taint_pyobject(
        http_req.path, source_name="path", source_value=http_req.path, source_origin=OriginType.PATH
    )
    http_req.path_info = taint_pyobject(
        http_req.path_info,
        source_name=origin_to_str(OriginType.PATH),
        source_value=http_req.path,
        source_origin=OriginType.PATH,
    )
    # ``environ`` only exists on WSGI ``HttpRequest``; Django ``ASGIRequest`` builds an equivalent
    # ``META`` dict from the ASGI scope and does not expose ``environ``.
    try:
        http_req.environ["PATH_INFO"] = taint_pyobject(
            http_req.environ["PATH_INFO"],
            source_name=origin_to_str(OriginType.PATH),
            source_value=http_req.path,
            source_origin=OriginType.PATH,
        )
    except AttributeError:
        iast_propagation_listener_log_log("IAST can't set attribute http_req.environ", exc_info=True)
    http_req.META = taint_structure(http_req.META, OriginType.HEADER_NAME, OriginType.HEADER)
    if kwargs:
        try:
            for k, v in kwargs.items():
                kwargs[k] = taint_pyobject(v, source_name=k, source_value=v, source_origin=OriginType.PATH_PARAMETER)
        except Exception:
            iast_propagation_listener_log_log("Unexpected exception while tainting path parameters", exc_info=True)


def _custom_protobuf_getattribute(self: object, name: str) -> object:
    saved_getattribute: Callable[[object, str], object] = getattr(type(self), "__saved_getattr")
    ret = saved_getattribute(self, name)
    if isinstance(ret, IAST.TEXT_TYPES):
        ret = taint_pyobject(
            pyobject=ret,
            source_name=OriginType.GRPC_BODY,
            source_value=ret,
            source_origin=OriginType.GRPC_BODY,
        )
    elif MessageMapContainer is not None and isinstance(ret, MutableMapping):
        if isinstance(ret, MessageMapContainer) and len(ret):
            # Patch the message-values class
            first_key = next(iter(ret))
            value_type = type(ret[first_key])
            _patch_protobuf_class(value_type)
        else:
            ret = taint_structure(ret, OriginType.GRPC_BODY, OriginType.GRPC_BODY)

    return ret


setattr(_custom_protobuf_getattribute, "__datadog_custom", True)


# Used to replace the Protobuf message class "getattribute" with a custom one that taints the return
# of the original __getattribute__ method
def _patch_protobuf_class(cls: type[object]) -> None:
    getattr_method = getattr(cls, "__getattribute__")
    if not getattr_method:
        return

    if not hasattr(getattr_method, "__datadog_custom"):
        try:
            # Replace the class __getattribute__ method with our custom one
            # (replacement is done at the class level because it would incur on a recursive loop with the instance)
            setattr(cls, "__saved_getattr", getattr_method)
            setattr(cls, "__getattribute__", _custom_protobuf_getattribute)
        except TypeError:
            # Avoid failing on Python 3.12 while patching immutable types
            pass


def _on_grpc_response(message: object) -> None:
    if asm_config._iast_enabled:
        msg_cls = type(message)
        _patch_protobuf_class(msg_cls)


def if_iast_taint_yield_tuple_for(
    origins: tuple[OriginType, OriginType],
    wrapped: Callable[..., Iterable[tuple[str, str]]],
    instance: object,
    args: tuple[object, ...],
    kwargs: dict[str, object],
) -> Iterator[tuple[str, str]]:
    if is_iast_request_enabled():
        try:
            for key, value in wrapped(*args, **kwargs):
                new_key = taint_pyobject(pyobject=key, source_name=key, source_value=key, source_origin=origins[0])
                new_value = taint_pyobject(
                    pyobject=value, source_name=key, source_value=value, source_origin=origins[1]
                )
                yield new_key, new_value
        except Exception:
            iast_propagation_listener_log_log("Unexpected exception while tainting pyobject", exc_info=True)
    else:
        for key, value in wrapped(*args, **kwargs):
            yield key, value


def if_iast_taint_returned_object_for(
    origin: OriginType,
    override_pyobject_tainted: bool,
    wrapped: Callable[..., Any],
    instance: object,
    args: tuple[object, ...],
    kwargs: dict[str, object],
) -> object:
    value = wrapped(*args, **kwargs)
    if is_iast_request_enabled():
        try:
            if not is_pyobject_tainted(value) or override_pyobject_tainted:
                name = str(args[0]) if len(args) else "http.request.body"
                if origin == OriginType.HEADER and name.lower() in ["cookie", "cookies"]:
                    origin = OriginType.COOKIE
                return taint_pyobject(pyobject=value, source_name=name, source_value=value, source_origin=origin)
        except Exception:
            iast_propagation_listener_log_log("Unexpected exception while tainting pyobject", exc_info=True)
    return value


def if_iast_taint_starlette_datastructures(
    origin: OriginType,
    wrapped: Callable[..., Iterable[str]],
    instance: object,
    args: tuple[object, ...],
    kwargs: dict[str, object],
) -> Iterable[str]:
    value = wrapped(*args, **kwargs)
    if is_iast_request_enabled():
        try:
            res = []
            for element in value:
                if not is_pyobject_tainted(element):
                    res.append(
                        taint_pyobject(
                            pyobject=element,
                            source_name=element,
                            source_value=element,
                            source_origin=origin,
                        )
                    )
                else:
                    res.append(element)
            return res
        except Exception:
            iast_propagation_listener_log_log("Unexpected exception while tainting pyobject", exc_info=True)
    return value


def _on_iast_fastapi_patch() -> None:
    if not asm_config._iast_enabled:
        return
    try:
        iast_funcs = WrapFunctonsForIAST()
        # Cookies sources
        iast_funcs.wrap_function(
            "starlette.requests",
            "cookie_parser",
            functools.partial(taint_dictionary, OriginType.COOKIE_NAME, OriginType.COOKIE),
        )
        _set_metric_iast_instrumented_source(OriginType.COOKIE)
        _set_metric_iast_instrumented_source(OriginType.COOKIE_NAME)

        # Parameter sources
        iast_funcs.wrap_function(
            "starlette.datastructures",
            "QueryParams.__getitem__",
            functools.partial(if_iast_taint_returned_object_for, OriginType.PARAMETER, False),
        )
        iast_funcs.wrap_function(
            "starlette.datastructures",
            "QueryParams.get",
            functools.partial(if_iast_taint_returned_object_for, OriginType.PARAMETER, False),
        )
        _set_metric_iast_instrumented_source(OriginType.PARAMETER)

        iast_funcs.wrap_function(
            "starlette.datastructures",
            "QueryParams.keys",
            functools.partial(if_iast_taint_starlette_datastructures, OriginType.PARAMETER_NAME),
        )
        _set_metric_iast_instrumented_source(OriginType.PARAMETER_NAME)

        # Header sources
        iast_funcs.wrap_function(
            "starlette.datastructures",
            "Headers.__getitem__",
            functools.partial(if_iast_taint_returned_object_for, OriginType.HEADER, False),
        )
        iast_funcs.wrap_function(
            "starlette.datastructures",
            "Headers.get",
            functools.partial(if_iast_taint_returned_object_for, OriginType.HEADER, False),
        )
        _set_metric_iast_instrumented_source(OriginType.HEADER)

        iast_funcs.wrap_function(
            "starlette.datastructures",
            "Headers.keys",
            functools.partial(if_iast_taint_starlette_datastructures, OriginType.HEADER_NAME),
        )
        _set_metric_iast_instrumented_source(OriginType.HEADER_NAME)

        # Path source
        iast_funcs.wrap_function("starlette.datastructures", "URL.__init__", _iast_instrument_starlette_url)
        _set_metric_iast_instrumented_source(OriginType.PATH)

        # Body source
        iast_funcs.wrap_function("starlette.requests", "Request.__init__", _iast_instrument_starlette_request)
        iast_funcs.wrap_function("starlette.requests", "Request.body", _iast_instrument_starlette_request_body)
        iast_funcs.wrap_function(
            "starlette.datastructures",
            "FormData.__getitem__",
            functools.partial(if_iast_taint_returned_object_for, OriginType.BODY, True),
        )
        iast_funcs.wrap_function(
            "starlette.datastructures",
            "FormData.get",
            functools.partial(if_iast_taint_returned_object_for, OriginType.BODY, True),
        )
        iast_funcs.wrap_function(
            "starlette.datastructures",
            "FormData.keys",
            functools.partial(if_iast_taint_starlette_datastructures, OriginType.PARAMETER_NAME),
        )

        iast_funcs.patch()

        _set_metric_iast_instrumented_source(OriginType.BODY)

        # Instrumented on _iast_starlette_scope_taint
        _set_metric_iast_instrumented_source(OriginType.PATH_PARAMETER)
    except Exception:
        iast_propagation_listener_log_log("Unexpected exception while tainting pyobject", exc_info=True)


def _on_aiohttp_request_start(
    ctx: core.ExecutionContext[core.Event], request: "BaseRequest", max_body_size: int
) -> None:
    if not is_iast_request_enabled():
        return
    try:
        # The event comes from aiohttp's middleware, so aiohttp and multidict are importable here.
        from ddtrace.appsec._iast._aiohttp import taint_request_sources

        taint_request_sources(ctx, request)
    except Exception:
        iast_propagation_listener_log_log("Unexpected exception while tainting aiohttp request", exc_info=True)


def _aiohttp_response_sends_body(method: str, status: int) -> bool:
    if method == "HEAD" or status in (204, 304) or 100 <= status < 200:
        return False
    return not (method == "CONNECT" and 200 <= status < 300)


def _on_aiohttp_response(request: "BaseRequest", response: "StreamResponse") -> None:
    if not is_iast_request_enabled() or get_iast_stacktrace_reported():
        return
    try:
        from .taint_sinks.stacktrace_leak import has_stacktrace_marker
        from .taint_sinks.stacktrace_leak import iast_check_stacktrace_leak

        if not _aiohttp_response_sends_body(request.method, response.status):
            return
        body = getattr(response, "body", None)
        if isinstance(body, (bytes, bytearray)) and has_stacktrace_marker(body):
            if iast_check_stacktrace_leak(body.decode("utf-8", errors="ignore")):
                set_iast_stacktrace_reported(True)
    except Exception:
        iast_propagation_listener_log_log(
            "Unexpected exception checking aiohttp response for stacktrace leak", exc_info=True
        )


def _on_pre_tracedrequest_iast(ctx: core.ExecutionContext[core.Event]) -> None:
    current_span = span_from_context(ctx)
    _on_set_request_tags_iast(ctx.get_item("flask_request"), current_span, ctx.get_item("flask_config"))


def _on_set_request_tags_iast(request: Any, span: object, flask_config: object) -> None:
    if is_iast_request_enabled():
        try:
            if request.url_rule is not None:
                set_iast_request_endpoint(request.method, request.url_rule.rule)
            request.cookies = taint_structure(
                request.cookies,
                OriginType.COOKIE_NAME,
                OriginType.COOKIE,
                override_pyobject_tainted=True,
            )

            request.args = taint_structure(
                request.args,
                OriginType.PARAMETER_NAME,
                OriginType.PARAMETER,
                override_pyobject_tainted=True,
            )

            request.form = taint_structure(
                request.form,
                OriginType.PARAMETER_NAME,
                OriginType.PARAMETER,
                override_pyobject_tainted=True,
            )
        except Exception:
            iast_propagation_listener_log_log("Unexpected exception while tainting Flask request", exc_info=True)


def _on_django_finalize_response_pre(
    ctx: core.ExecutionContext[core.Event], after_request_tags: object, request: object, response: Any
) -> None:
    if not response or not is_iast_request_enabled() or get_iast_stacktrace_reported():
        return

    try:
        from .taint_sinks.stacktrace_leak import iast_check_stacktrace_leak

        content = response.content.decode("utf-8", errors="ignore")
        iast_check_stacktrace_leak(content)
    except Exception:
        iast_propagation_listener_log_log("Unexpected exception checking for stacktrace leak", exc_info=True)


def _on_django_technical_500_response(
    request: object,
    response: object,
    exc_type: type[BaseException],
    exc_value: Optional[BaseException],
    tb: Optional[TracebackType],
) -> None:
    if not exc_value or tb is None or not asm_config._iast_enabled or not is_iast_request_enabled():
        return

    try:
        from .taint_sinks.stacktrace_leak import asm_report_stacktrace_leak_from_django_debug_page

        exc_name = exc_type.__name__
        module = tb.tb_frame.f_globals.get("__name__", "")
        asm_report_stacktrace_leak_from_django_debug_page(exc_name, module)
    except Exception:
        iast_propagation_listener_log_log(
            "Unexpected exception checking for stacktrace leak on 500 response view", exc_info=True
        )


def _on_flask_finalize_request_post(response: Optional[Sequence[Union[bytes, bytearray, str]]], _: object) -> None:
    if not response or not is_iast_request_enabled() or get_iast_stacktrace_reported():
        return

    try:
        from .taint_sinks.stacktrace_leak import iast_check_stacktrace_leak

        chunk = response[0]
        if isinstance(chunk, (bytes, bytearray)):
            iast_check_stacktrace_leak(chunk.decode("utf-8", errors="ignore"))
    except Exception:
        log.debug("Unexpected exception checking for stacktrace leak", exc_info=True)


def _on_asgi_finalize_response(body: Optional[Union[bytes, bytearray, str]], *_: object) -> None:
    if not body or not is_iast_request_enabled() or not isinstance(body, (bytes, bytearray)):
        return

    try:
        from .taint_sinks.stacktrace_leak import iast_check_stacktrace_leak

        content = body.decode("utf-8", errors="ignore")
        iast_check_stacktrace_leak(content)
    except Exception:
        log.debug("Unexpected exception checking for stacktrace leak", exc_info=True)


def _on_werkzeug_render_debugger_html(html: Optional[str]) -> None:
    # we don't check is_iast_request_enabled() due to werkzeug.render_debugger_html works outside the request
    if not html or not asm_config._iast_enabled:
        return

    try:
        from .taint_sinks.stacktrace_leak import iast_check_stacktrace_leak

        iast_check_stacktrace_leak(html)
        set_iast_stacktrace_reported(True)
    except Exception:
        log.debug("Unexpected exception checking for stacktrace leak", exc_info=True)


def _iast_instrument_starlette_request(
    wrapped: Callable[..., None], instance: Any, args: tuple[object, ...], kwargs: dict[str, object]
) -> None:
    def receive(self: Any) -> Callable[[], Awaitable[object]]:
        """This pattern comes from a Request._receive property, which returns a callable"""

        async def wrapped_property_call() -> object:
            body = await self._receive()
            return taint_structure(body, OriginType.BODY, OriginType.BODY, override_pyobject_tainted=True)

        return wrapped_property_call

    # `self._receive` is set in `__init__`, so we wait for the constructor to finish before setting the new property
    wrapped(*args, **kwargs)
    instance.__class__.receive = property(receive)


async def _iast_instrument_starlette_request_body(
    wrapped: Callable[..., Awaitable[bytes]], instance: object, args: tuple[object, ...], kwargs: dict[str, object]
) -> bytes:
    result = await wrapped(*args, **kwargs)

    return taint_pyobject(
        result, source_name=origin_to_str(OriginType.PATH), source_value=result, source_origin=OriginType.BODY
    )


def _iast_instrument_starlette_scope(scope: _StarletteScope, route: Optional[str]) -> None:
    try:
        if is_iast_request_enabled():
            set_iast_request_endpoint(scope.get("method"), route)
            path_params = scope.get("path_params")
            if path_params:
                for k, v in path_params.items():
                    path_params[k] = taint_pyobject(
                        v, source_name=k, source_value=v, source_origin=OriginType.PATH_PARAMETER
                    )
    except Exception:
        iast_propagation_listener_log_log("Unexpected exception while tainting path parameters", exc_info=True)


def _iast_instrument_starlette_url(
    wrapped: Callable[..., None], instance: Any, args: tuple[object, ...], kwargs: dict[str, object]
) -> None:
    def path(self: Any) -> str:
        url_path: str = self.components.path
        return taint_pyobject(
            url_path,
            source_name=origin_to_str(OriginType.PATH),
            source_value=url_path,
            source_origin=OriginType.PATH,
        )

    instance.__class__.path = property(path)
    wrapped(*args, **kwargs)
