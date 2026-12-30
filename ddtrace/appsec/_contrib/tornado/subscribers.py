import json

from ddtrace.appsec._asm_request_context import call_waf_callback
from ddtrace.appsec._asm_request_context import get_headers
from ddtrace.appsec._asm_request_context import iast_disabled_taint_sources
from ddtrace.appsec._asm_request_context import set_waf_address
from ddtrace.appsec._constants import SPAN_DATA_NAMES
from ddtrace.internal.core.events.web import WebRequestBodyEvent
from ddtrace.internal.core.subscriber import Subscriber
from ddtrace.internal.settings.asm import config as asm_config
from ddtrace.internal.utils.http import MediaType
from ddtrace.internal.utils.http import classify_media_type


class AppSecTornadoRequestBodySubscriber(Subscriber):
    event_names = (WebRequestBodyEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: WebRequestBodyEvent) -> None:
        if event_instance.framework != "tornado" or not asm_config._asm_enabled:
            return
        request = event_instance.request
        with iast_disabled_taint_sources():
            request._parse_body()
            request_headers = get_headers() or {}
            parsed_body = request.body_arguments
            if parsed_body:
                parsed_body = {k: v[0] if len(v) == 1 else list(v) for k, v in parsed_body.items()}
            else:
                media_type = classify_media_type(request_headers.get("content-type"))
                _body: bytes = request.body
                try:
                    if media_type is MediaType.JSON:
                        parsed_body = json.loads(_body)
                except BaseException:
                    pass  # nosec
                try:
                    if not parsed_body and media_type is MediaType.XML:
                        import ddtrace.vendor.xmltodict as xmltodict

                        parsed_body = xmltodict.parse(_body)
                except BaseException:
                    pass  # nosec
        if parsed_body:
            set_waf_address(SPAN_DATA_NAMES.REQUEST_BODY, parsed_body)
            call_waf_callback()
