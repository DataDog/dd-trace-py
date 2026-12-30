from ddtrace.appsec._asm_request_context import set_waf_address
from ddtrace.appsec._constants import SPAN_DATA_NAMES
from ddtrace.appsec._contrib.fastapi import _ASGIReceive
from ddtrace.appsec._contrib.fastapi import _on_asgi_request_parse_body
from ddtrace.internal.core.events.web import WebRequestBodyEvent
from ddtrace.internal.core.subscriber import Subscriber
from ddtrace.internal.settings.asm import config as asm_config


async def _read_body(event: WebRequestBodyEvent, receive: _ASGIReceive) -> None:
    event.receive, body = await _on_asgi_request_parse_body(receive, event.context.event.request_headers)
    if body is not None:
        set_waf_address(SPAN_DATA_NAMES.REQUEST_BODY, body)


class AppSecAsgiRequestBodySubscriber(Subscriber):
    event_names = (WebRequestBodyEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: WebRequestBodyEvent) -> None:
        if asm_config._asm_enabled and event_instance.receive is not None:
            event_instance.pending = _read_body(event_instance, event_instance.receive)
