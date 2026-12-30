"""IAST subscribers of the web request events."""

from ddtrace.appsec._iast._handlers import _on_set_request_tags_iast
from ddtrace.appsec._iast._iast_request_context import _iast_end_request
from ddtrace.appsec._iast._iast_request_context_base import get_iast_stacktrace_reported
from ddtrace.appsec._iast._iast_request_context_base import is_iast_request_enabled
from ddtrace.appsec._iast._taint_tracking import OriginType
from ddtrace.appsec._iast._taint_tracking._taint_objects import taint_pyobject
from ddtrace.internal.core.events.web import WebRequestHandleEvent
from ddtrace.internal.core.events.web import WebRequestReturnedEvent
from ddtrace.internal.core.events.web import WebResponseBodyEvent
from ddtrace.internal.core.events.web import WebViewCallEvent
from ddtrace.internal.core.subscriber import Subscriber
from ddtrace.internal.logger import get_logger


log = get_logger(__name__)


class IastRequestReturnedSubscriber(Subscriber):
    event_names = (WebRequestReturnedEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: WebRequestReturnedEvent) -> None:
        _iast_end_request(event_instance.context)


class IastFlaskViewCallSubscriber(Subscriber):
    event_names = (WebViewCallEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: WebViewCallEvent) -> None:
        # If IAST is enabled, taint the Flask function kwargs (path parameters)
        if event_instance.framework != "flask" or not event_instance.kwargs or not is_iast_request_enabled():
            return
        event_instance.kwargs = {
            k: taint_pyobject(pyobject=v, source_name=k, source_value=v, source_origin=OriginType.PATH_PARAMETER)
            for k, v in event_instance.kwargs.items()
        }


class IastFlaskRequestHandleSubscriber(Subscriber):
    event_names = (WebRequestHandleEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: WebRequestHandleEvent) -> None:
        if event_instance.framework == "flask":
            _on_set_request_tags_iast(event_instance.request, None, None)


class IastFlaskResponseBodySubscriber(Subscriber):
    event_names = (WebResponseBodyEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: WebResponseBodyEvent) -> None:
        response = event_instance.body
        if (
            event_instance.framework != "flask"
            or not response
            or not is_iast_request_enabled()
            or get_iast_stacktrace_reported()
        ):
            return

        try:
            from ddtrace.appsec._iast.taint_sinks.stacktrace_leak import iast_check_stacktrace_leak

            content = response[0].decode("utf-8", errors="ignore")

            iast_check_stacktrace_leak(content)
        except Exception:
            log.debug("Unexpected exception checking for stacktrace leak", exc_info=True)
