from collections.abc import Callable
from collections.abc import MutableMapping
from typing import Any
from typing import Optional
from typing import Union
from typing import cast

from bottle import HTTPResponse
from bottle import request
from bottle import response

from ddtrace import config
from ddtrace.contrib._events.web_framework import WebFrameworkEvents
from ddtrace.contrib._events.web_framework import WebFrameworkRequestEvent
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.internal import core
from ddtrace.internal.logger import get_logger
from ddtrace.internal.utils.deprecations import DDTraceDeprecationWarning
from ddtrace.internal.utils.deprecations import deprecate
from ddtrace.internal.utils.formats import asbool


log = get_logger(__name__)


class TracePlugin:
    name = "trace"
    api = 2

    def __init__(
        self,
        service: Optional[str] = "bottle",
        tracer: Optional[object] = None,
        distributed_tracing: Optional[bool] = None,
    ) -> None:
        if tracer is not None:
            deprecate(
                "The tracer parameter is deprecated",
                message="The global tracer will be used instead.",
                category=DDTraceDeprecationWarning,
                removal_version="5.0.0",
            )
        self.service = config._get_service(default=service)
        if distributed_tracing is not None:
            config.bottle.distributed_tracing = distributed_tracing

    @property
    def distributed_tracing(self) -> bool:
        return cast(bool, config.bottle.distributed_tracing)

    @distributed_tracing.setter
    def distributed_tracing(self, distributed_tracing: Union[bool, str, None]) -> None:
        config.bottle["distributed_tracing"] = asbool(distributed_tracing)

    def apply(self, callback: Callable[..., Any], route: Any) -> Callable[..., Any]:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            if not is_tracing_enabled():
                return callback(*args, **kwargs)

            method = request.method
            event = WebFrameworkRequestEvent(
                http_operation="bottle.request",
                service=self.service,
                resource=f"{method} {route.rule}",
                component=config.bottle.integration_name,
                request_headers=cast(MutableMapping[str, str], request.headers),
                request_url=request.url,
                query=request.query_string,
                request_route="/".join([request.script_name.rstrip("/"), route.rule.lstrip("/")]),
                request_method=method,
                integration_config=config.bottle,
                headers_case_sensitive=True,
                activate_distributed_headers=True,
            )
            with core.context_with_event(event):
                try:
                    core.dispatch(WebFrameworkEvents.WEB_REQUEST_INSPECT.value, (event,))
                    if event.response_override is None:
                        result = callback(*args, **kwargs)
                    else:
                        status, headers, body = event.response_override
                        result = HTTPResponse(body=body, status=status, headers=headers)
                except BaseException as error:
                    _complete_request(event, None, error)
                    raise
                _complete_request(event, result, None)
                return result

        return wrapped


def _complete_request(event: WebFrameworkRequestEvent, result: Any, error: Optional[BaseException]) -> None:
    try:
        if isinstance(result, HTTPResponse):
            event.response_status_code = result.status_code
            event.response_headers = result.headers
            event.response_from_exception = False
        elif isinstance(error, HTTPResponse):
            event.response_status_code = error.status_code
            event.response_from_exception = True
            event.response_headers = error.headers
        else:
            event.response_status_code = 500 if isinstance(error, Exception) else response.status_code
            event.response_headers = response.headers
            event.response_from_exception = False
    except Exception:
        log.debug("Failed to collect Bottle response metadata", exc_info=True)
