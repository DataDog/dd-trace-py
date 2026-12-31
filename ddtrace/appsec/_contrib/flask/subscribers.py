import functools
import io
import json
from typing import Any

from ddtrace.appsec._asm_request_context import block_request
from ddtrace.appsec._asm_request_context import call_waf_callback
from ddtrace.appsec._asm_request_context import get_blocked
from ddtrace.appsec._asm_request_context import iast_disabled_taint_sources
from ddtrace.appsec._asm_request_context import in_asm_context
from ddtrace.appsec._asm_request_context import set_block_request_callable
from ddtrace.appsec._asm_request_context import set_waf_address
from ddtrace.appsec._constants import SPAN_DATA_NAMES
from ddtrace.appsec._contrib.flask import _flask_block_request_callable
from ddtrace.appsec._contrib.flask import _get_content_length
from ddtrace.appsec._utils import build_blocked_response
from ddtrace.internal.constants import REQUEST_PATH_PARAMS
from ddtrace.internal.core.events.web import WebRequestBodyEvent
from ddtrace.internal.core.events.web import WebRequestHandleEvent
from ddtrace.internal.core.events.web import WebViewCallEvent
from ddtrace.internal.core.subscriber import Subscriber
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings.asm import config as asm_config
from ddtrace.internal.span_bus import span_from_context
from ddtrace.internal.utils.http import MediaType
from ddtrace.internal.utils.http import classify_media_type
import ddtrace.vendor.xmltodict as xmltodict


logger = get_logger(__name__)

_BODY_METHODS = {"POST", "PUT", "DELETE", "PATCH"}


def _get_json(request: Any) -> Any:
    # Only the werkzeug versions that have a JSONMixin parse the body here, others go through request.data.
    if any(base.__name__ == "JSONMixin" for base in type(request).__mro__):
        return request.json
    return None


class AppSecFlaskRequestBodySubscriber(Subscriber):
    event_names = (WebRequestBodyEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: WebRequestBodyEvent) -> None:
        request = event_instance.request
        environ = event_instance.environ
        if environ is None or event_instance.framework != "flask":
            return
        req_body = None
        if asm_config._asm_enabled and request.method in _BODY_METHODS:
            media_type = classify_media_type(request.content_type)
            wsgi_input = environ.get("wsgi.input", "")

            # Copy wsgi input if not seekable
            seekable = False
            body = b""
            if wsgi_input:
                try:
                    seekable = wsgi_input.seekable()
                # expect AttributeError in normal error cases
                except Exception:
                    seekable = False
                if not seekable:
                    # https://gist.github.com/mitsuhiko/5721547
                    # Provide wsgi.input as an end-of-file terminated stream.
                    # In that case wsgi.input_terminated is set to True
                    # and an app is required to read to the end of the file and disregard CONTENT_LENGTH for reading.
                    if environ.get("wsgi.input_terminated"):
                        body = wsgi_input.read()
                    else:
                        content_length = _get_content_length(environ)
                        if content_length:
                            body = wsgi_input.read(content_length)
                    environ["wsgi.input"] = io.BytesIO(body)

            try:
                with iast_disabled_taint_sources():
                    if media_type is MediaType.JSON:
                        if json_body := _get_json(request):
                            req_body = json_body
                        elif request.data is None or request.data == b"":
                            req_body = None
                        else:
                            req_body = json.loads(request.data.decode("UTF-8"))
                    elif media_type is MediaType.XML:
                        req_body = xmltodict.parse(request.get_data())
                    elif hasattr(request, "form"):
                        req_body = {
                            k: vs if len(vs) > 1 else vs[0] for k, vs in request.form.to_dict(flat=False).items()
                        }
                    else:
                        # no raw body
                        req_body = None
            except Exception:
                logger.debug("Failed to parse request body", exc_info=True)
            finally:
                # Reset wsgi input to the beginning
                if wsgi_input:
                    if seekable:
                        wsgi_input.seek(0)
                    else:
                        environ["wsgi.input"] = io.BytesIO(initial_bytes=body)
        if req_body is not None:
            set_waf_address(SPAN_DATA_NAMES.REQUEST_BODY, req_body)


class AppSecFlaskViewCallSubscriber(Subscriber):
    event_names = (WebViewCallEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: WebViewCallEvent) -> None:
        # if Appsec is enabled, we can try to block as we have the path parameters at that point
        if event_instance.framework != "flask" or not asm_config._asm_enabled or not in_asm_context():
            return
        logger.debug("asm_context::flask::srb_on_request_param")
        if event_instance.kwargs:
            set_waf_address(REQUEST_PATH_PARAMS, event_instance.kwargs)
        call_waf_callback()
        block_config = get_blocked()
        if block_config is None:
            return
        if block_config.type == "none":
            # Flask picks the content type of the redirect.
            event_instance.response_override = block_config.status_code, {"location": block_config.location}, b""
        else:
            # The view must not run if the page cannot be built.
            event_instance.response_override = 403, {}, b""
            headers, content = build_blocked_response(block_config)
            event_instance.response_override = block_config.status_code, dict(headers), content


class AppSecFlaskRequestHandleSubscriber(Subscriber):
    event_names = (WebRequestHandleEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: WebRequestHandleEvent) -> None:
        if not asm_config._asm_enabled or event_instance.framework != "flask":
            return
        set_block_request_callable(
            functools.partial(
                _flask_block_request_callable,
                span_from_context(event_instance.context),
                event_instance.request,
                event_instance.config,
            )
        )
        if get_blocked():
            block_request()
