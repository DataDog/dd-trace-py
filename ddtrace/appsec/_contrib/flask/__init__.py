from collections.abc import Mapping
from typing import Any
from typing import Optional
from typing import cast

from ddtrace.contrib.internal.trace_utils_base import _get_request_header_user_agent
from ddtrace.contrib.internal.trace_utils_base import http_block_metadata
from ddtrace.contrib.internal.trace_utils_base import set_url_tags_server
from ddtrace.internal import core
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native._native import SpanData
from ddtrace.internal.utils import http as http_utils


logger = get_logger(__name__)


def _get_content_length(environ: Mapping[str, Any]) -> Optional[int]:
    content_length = environ.get("CONTENT_LENGTH")
    transfer_encoding = environ.get("HTTP_TRANSFER_ENCODING")

    if transfer_encoding == "chunked" or content_length is None:
        return None

    try:
        return max(0, int(content_length))
    except Exception:
        return 0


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


def listen() -> None:
    core.on("flask.blocked_request_callable", _on_flask_blocked_request)
