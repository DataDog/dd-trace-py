from types import TracebackType
from typing import Optional

from ddtrace.appsec._iast._handlers import _iast_instrument_starlette_scope
from ddtrace.appsec._iast._handlers import _iast_on_wrapped_view
from ddtrace.appsec._iast._handlers import _on_aiohttp_request_start
from ddtrace.appsec._iast._handlers import _on_aiohttp_response
from ddtrace.appsec._iast._handlers import _on_asgi_response_body
from ddtrace.appsec._iast._handlers import _on_django_finalize_response_pre
from ddtrace.appsec._iast._handlers import _on_django_func_wrapped
from ddtrace.appsec._iast._handlers import _on_django_middleware
from ddtrace.appsec._iast._handlers import _on_django_patch
from ddtrace.appsec._iast._handlers import _on_django_technical_500_response
from ddtrace.appsec._iast._handlers import _on_flask_finalize_request_post
from ddtrace.appsec._iast._handlers import _on_flask_patch
from ddtrace.appsec._iast._handlers import _on_grpc_response
from ddtrace.appsec._iast._handlers import _on_iast_fastapi_patch
from ddtrace.appsec._iast._handlers import _on_pre_tracedrequest_iast
from ddtrace.appsec._iast._handlers import _on_request_init
from ddtrace.appsec._iast._handlers import _on_set_request_tags_iast
from ddtrace.appsec._iast._handlers import _on_werkzeug_render_debugger_html
from ddtrace.appsec._iast._handlers import _on_wsgi_environ
from ddtrace.appsec._iast._iast_request_context import _iast_end_request
from ddtrace.appsec._iast._langchain import _on_langchain_patch
from ddtrace.appsec._iast._langchain import _on_langchain_unpatch
from ddtrace.appsec._iast._langchain import langchain_listen
from ddtrace.appsec._iast.taint_sinks.sql_injection import _on_report_sqli
from ddtrace.appsec._iast.taint_sinks.sql_injection import _on_sql_patch
from ddtrace.internal import core
from ddtrace.internal.core.events.web import WebRequestHandleEvent
from ddtrace.internal.core.events.web import WebRequestReturnedEvent
from ddtrace.internal.core.events.web import WebResponseBodyEvent


def iast_instrumentation_listen() -> None:
    core.on("sql.patch", _on_sql_patch)
    core.on("django.patch", _on_django_patch)
    core.on("flask.patch", _on_flask_patch)
    core.on("fastapi.patch", _on_iast_fastapi_patch)
    core.on("langchain.patch", _on_langchain_patch)
    core.on("langchain.unpatch", _on_langchain_unpatch)


def iast_listen() -> None:
    iast_instrumentation_listen()

    def _iast_context_end(
        ctx: core.ExecutionContext[core.Event],
        _exc_info: tuple[Optional[type[BaseException]], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        _iast_end_request(ctx)

    def _on_web_request_returned(event: WebRequestReturnedEvent) -> None:
        _iast_end_request(event.context)

    core.on("grpc.client.response.message", _on_grpc_response)
    core.on("grpc.server.response.message", _on_grpc_server_response)

    core.on("django.wsgi_environ", _on_wsgi_environ, "wrapped_result")
    core.on("django.finalize_response.pre", _on_django_finalize_response_pre)
    core.on("django.func.wrapped", _on_django_func_wrapped)
    for event in (
        "django.middleware.__call__",
        "django.middleware.func",
        "django.middleware.process_exception",
        "django.middleware.process_request",
        "django.middleware.process_response",
        "django.middleware.process_template_response",
        "django.middleware.process_view",
    ):
        core.on(f"context.started.{event}", _on_django_middleware)
    core.on("django.technical_500_response", _on_django_technical_500_response)

    core.on("flask.request_init", _on_request_init)
    core.on("flask.set_request_tags", _on_set_request_tags_iast)
    core.on("flask.wrapped_view", _iast_on_wrapped_view, "check_kwargs")
    core.on("flask._patched_request", _on_pre_tracedrequest_iast)
    core.on(WebResponseBodyEvent.event_name, _on_asgi_response_body)
    core.on("flask.finalize_request.post", _on_flask_finalize_request_post)
    core.on("werkzeug.render_debugger_html", _on_werkzeug_render_debugger_html)
    core.on("aiohttp.request.response", _on_aiohttp_response)

    core.on(WebRequestHandleEvent.event_name, _iast_instrument_starlette_scope)
    core.on("aiohttp.request.start", _on_aiohttp_request_start)

    core.on("wsgi.application.returned", _iast_context_end)
    core.on(WebRequestReturnedEvent.event_name, _on_web_request_returned)
    core.on("context.ended.asgi.__call__", _iast_context_end)

    # Sink points
    core.on("db_query_check", _on_report_sqli)

    langchain_listen()


def _on_grpc_server_response(message: object) -> None:
    _on_grpc_response(message)
