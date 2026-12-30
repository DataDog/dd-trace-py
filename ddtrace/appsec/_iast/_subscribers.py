"""IAST subscribers of the web request events."""

from ddtrace.appsec._iast._iast_request_context_base import is_iast_request_enabled
from ddtrace.appsec._iast._iast_request_context_base import set_iast_request_endpoint
from ddtrace.appsec._iast._logs import iast_propagation_listener_log_log
from ddtrace.appsec._iast._taint_tracking import OriginType
from ddtrace.appsec._iast._taint_tracking._taint_objects import taint_pyobject
from ddtrace.ext import http
from ddtrace.internal.core.events.web import WebRequestHandleEvent
from ddtrace.internal.core.events.web import WebResponseBodyEvent
from ddtrace.internal.core.subscriber import Subscriber
from ddtrace.internal.logger import get_logger
from ddtrace.internal.span_bus import span_from_context


log = get_logger(__name__)


class IastAsgiResponseBodySubscriber(Subscriber):
    event_names = (WebResponseBodyEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: WebResponseBodyEvent) -> None:
        if not event_instance.is_chunk or not event_instance.body or not is_iast_request_enabled():
            return

        try:
            from ddtrace.appsec._iast.taint_sinks.stacktrace_leak import iast_check_stacktrace_leak

            content = event_instance.body.decode("utf-8", errors="ignore")
            iast_check_stacktrace_leak(content)
        except Exception:
            log.debug("Unexpected exception checking for stacktrace leak", exc_info=True)


class IastStarletteRouteSubscriber(Subscriber):
    event_names = (WebRequestHandleEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: WebRequestHandleEvent) -> None:
        if event_instance.framework != "starlette":
            return
        scope = event_instance.request
        try:
            if is_iast_request_enabled():
                route = span_from_context(event_instance.context).get_tag(http.ROUTE)
                set_iast_request_endpoint(scope.get("method"), route)
                if scope.get("path_params"):
                    for k, v in scope["path_params"].items():
                        scope["path_params"][k] = taint_pyobject(
                            v, source_name=k, source_value=v, source_origin=OriginType.PATH_PARAMETER
                        )
        except Exception:
            iast_propagation_listener_log_log("Unexpected exception while tainting path parameters", exc_info=True)
