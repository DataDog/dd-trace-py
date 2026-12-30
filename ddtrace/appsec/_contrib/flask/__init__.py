from collections.abc import Mapping
import functools
import io
import json
from typing import Any
from typing import Optional
from typing import cast

from ddtrace.appsec._asm_request_context import block_request
from ddtrace.appsec._asm_request_context import call_waf_callback
from ddtrace.appsec._asm_request_context import get_blocked
from ddtrace.appsec._asm_request_context import iast_disabled_taint_sources
from ddtrace.appsec._asm_request_context import in_asm_context
from ddtrace.appsec._asm_request_context import set_block_request_callable
from ddtrace.appsec._asm_request_context import set_waf_address
from ddtrace.appsec._constants import SPAN_DATA_NAMES
from ddtrace.appsec._utils import build_blocked_response
from ddtrace.contrib.internal.trace_utils_base import _get_request_header_user_agent
from ddtrace.contrib.internal.trace_utils_base import http_block_metadata
from ddtrace.contrib.internal.trace_utils_base import set_url_tags_server
from ddtrace.internal import core
from ddtrace.internal.constants import REQUEST_PATH_PARAMS
from ddtrace.internal.core.events.web import WebRequestBodyEvent
from ddtrace.internal.core.events.web import WebRequestHandleEvent
from ddtrace.internal.core.events.web import WebViewCallEvent
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native._native import SpanData
from ddtrace.internal.settings.asm import config as asm_config
from ddtrace.internal.span_bus import span_from_context
from ddtrace.internal.utils import http as http_utils
from ddtrace.internal.utils.http import MediaType
from ddtrace.internal.utils.http import classify_media_type
import ddtrace.vendor.xmltodict as xmltodict


logger = get_logger(__name__)

_BODY_METHODS = {"POST", "PUT", "DELETE", "PATCH"}


def _get_content_length(environ: Mapping[str, Any]) -> Optional[int]:
    content_length = environ.get("CONTENT_LENGTH")
    transfer_encoding = environ.get("HTTP_TRANSFER_ENCODING")

    if transfer_encoding == "chunked" or content_length is None:
        return None

    try:
        return max(0, int(content_length))
    except Exception:
        return 0


def _get_json(request: Any) -> Any:
    # Only the werkzeug versions that have a JSONMixin parse the body here, others go through request.data.
    if any(base.__name__ == "JSONMixin" for base in type(request).__mro__):
        return request.json
    return None


def _on_request_body(event: WebRequestBodyEvent) -> None:
    request = event.request
    environ = event.environ
    if environ is None or event.framework != "flask":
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
                    req_body = {k: vs if len(vs) > 1 else vs[0] for k, vs in request.form.to_dict(flat=False).items()}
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


def _on_flask_blocked_request(span: SpanData) -> None:
    request = core.find_item("flask_request")
    flask_config = core.find_item("flask_config")
    method = query = user_agent = None
    try:
        base_url = getattr(request, "base_url", None)
        query_string = getattr(request, "query_string", None)
        if base_url and query_string:
            set_url_tags_server(flask_config, cast(Any, span), base_url, query_string)
        if query_string and flask_config.trace_query_string:
            query = query_string
        method = request.method
        user_agent = _get_request_header_user_agent(request.headers)
    except Exception as e:
        logger.warning("Could not set some span tags on blocked request: %s", str(e))
    for key, value in http_block_metadata(method, 403, query=query, user_agent=user_agent).items():
        span._set_attribute(key, value)


def _on_view_call(event: WebViewCallEvent) -> None:
    # if Appsec is enabled, we can try to block as we have the path parameters at that point
    if event.framework != "flask" or not asm_config._asm_enabled or not in_asm_context():
        return
    logger.debug("asm_context::flask::srb_on_request_param")
    if event.kwargs:
        set_waf_address(REQUEST_PATH_PARAMS, event.kwargs)
    call_waf_callback()
    block_config = get_blocked()
    if block_config is None:
        return
    if block_config.type == "none":
        # Flask picks the content type of the redirect.
        event.response_override = block_config.status_code, {"location": block_config.location}, b""
    else:
        headers, content = build_blocked_response(block_config)
        event.response_override = block_config.status_code, dict(headers), content


def _flask_block_request_callable(span: SpanData) -> None:
    import flask
    from werkzeug.exceptions import abort

    from ddtrace.internal.utils import get_blocked as _get_blocked
    from ddtrace.internal.utils import set_blocked as _set_blocked

    if not _get_blocked():
        _set_blocked()
    core.dispatch("flask.blocked_request_callable", (span,))
    block_config = _get_blocked()
    ctype = block_config.content_type if block_config else "application/json"
    block_id = block_config.block_id if block_config else "(default)"
    status = block_config.status_code if block_config else 403
    if block_config and block_config.type == "none":
        abort(flask.Response(b"", status=status, headers={"location": block_config.location}))
    else:
        abort(flask.Response(http_utils._get_blocked_template(ctype, block_id), content_type=ctype, status=status))


def _on_request_handle(event: WebRequestHandleEvent) -> None:
    if not asm_config._asm_enabled or event.framework != "flask":
        return
    # _on_flask_blocked_request reads them when the application blocks the request.
    event.context.set_items({"flask_request": event.request, "flask_config": event.config})
    set_block_request_callable(functools.partial(_flask_block_request_callable, span_from_context(event.context)))
    if get_blocked():
        block_request()


def listen() -> None:
    core.on(WebRequestBodyEvent.event_name, _on_request_body)
    core.on("flask.blocked_request_callable", _on_flask_blocked_request)
    core.on(WebViewCallEvent.event_name, _on_view_call)
    core.on(WebRequestHandleEvent.event_name, _on_request_handle)
