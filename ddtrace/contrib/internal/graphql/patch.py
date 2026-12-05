from collections.abc import Callable
from collections.abc import Iterable
from io import StringIO
import re
import sys
import traceback
from typing import Any
from typing import Optional
from typing import Union

import graphql
from graphql import MiddlewareManager
from graphql.error import GraphQLError
from graphql.execution import ExecutionResult
from graphql.language.source import Source

from ddtrace import config
from ddtrace.constants import _SPAN_MEASURED_KEY
from ddtrace.constants import ERROR_MSG
from ddtrace.constants import ERROR_STACK
from ddtrace.constants import ERROR_TYPE
from ddtrace.contrib import trace_utils
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.contrib.internal.trace_utils import set_service_and_source
from ddtrace.ext import SpanTypes
from ddtrace.internal import core
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.schema import schematize_url_operation
from ddtrace.internal.schema.span_attribute_schema import SpanDirection
from ddtrace.internal.settings import env
from ddtrace.internal.utils import ArgumentError
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils import set_argument_value
from ddtrace.internal.utils.formats import asbool
from ddtrace.internal.utils.version import parse_version
from ddtrace.internal.wrapping import unwrap
from ddtrace.internal.wrapping import wrap
from ddtrace.trace import Span
from ddtrace.trace import tracer


_graphql_version_str = graphql.__version__
_graphql_version = parse_version(_graphql_version_str)

if _graphql_version < (3, 0):
    from graphql.language.ast import Document
else:
    from graphql.language.ast import DocumentNode as Document


def get_version() -> str:
    return _graphql_version_str


def _supported_versions() -> dict[str, str]:
    return {"graphql": ">=3.1"}


def _parse_error_extensions(error_extensions: Optional[str]):
    """Parse the user provided error extensions."""
    if error_extensions is not None:
        fields = [e.strip() for e in error_extensions.split(",")]
        return fields
    return None


config._add(
    "graphql",
    dict(
        _default_service=schematize_service_name("graphql"),
        resolvers_enabled=asbool(env.get("DD_TRACE_GRAPHQL_RESOLVERS_ENABLED", default=False)),
        _error_extensions=_parse_error_extensions(env.get("DD_TRACE_GRAPHQL_ERROR_EXTENSIONS")),
        source_enabled=asbool(env.get("DD_TRACE_GRAPHQL_SOURCE_ENABLED", default=True)),
        error_messages_enabled=asbool(env.get("DD_TRACE_GRAPHQL_ERROR_MESSAGES_ENABLED", default=True)),
    ),
)

_GRAPHQL_SOURCE = "graphql.source"
_GRAPHQL_OPERATION_TYPE = "graphql.operation.type"
_GRAPHQL_OPERATION_NAME = "graphql.operation.name"


def patch():
    if getattr(graphql, "_datadog_patch", False):
        return
    graphql._datadog_patch = True

    for module_str, func_name, wrapper in _get_patching_candidates():
        _update_patching(wrap, module_str, func_name, wrapper)


def unpatch():
    if not getattr(graphql, "_datadog_patch", False) or _graphql_version < (2, 0):
        return

    for module_str, func_name, wrapper in _get_patching_candidates():
        _update_patching(unwrap, module_str, func_name, wrapper)

    graphql._datadog_patch = False


def _get_patching_candidates():
    if _graphql_version < (3, 0):
        return [
            ("graphql.graphql", "execute_graphql", _traced_query),
            ("graphql.language.parser", "parse", _traced_parse),
            ("graphql.validation.validation", "validate", _traced_validate),
            ("graphql.execution.executor", "execute", _traced_execute),
        ]
    candidates = [
        ("graphql.graphql", "graphql_impl", _traced_query),
        ("graphql.language.parser", "parse", _traced_parse),
        ("graphql.validation.validate", "validate", _traced_validate),
        ("graphql.execution.execute", "execute", _traced_execute),
    ]
    if _graphql_version >= (3, 3):
        # execute_sync no longer delegates to execute in graphql-core 3.3.
        candidates.append(("graphql.execution.execute", "execute_sync", _traced_execute_sync))
    return candidates


def _update_patching(operation, module_str, func_name, wrapper):
    module = sys.modules[module_str]
    func = getattr(module, func_name)
    operation(func, wrapper)


def _traced_parse(func, args, kwargs):
    if not is_tracing_enabled():
        return func(*args, **kwargs)

    # If graphql.parse() is called outside graphql.graphql(), graphql.parse will
    # be a top level span. Therefore we must explicitly set the service name.
    with tracer.trace(
        name="graphql.parse",
        span_type=SpanTypes.GRAPHQL,
    ) as span:
        set_service_and_source(span, trace_utils.int_service(None, config.graphql), config.graphql)
        span._set_attribute(COMPONENT, config.graphql.integration_name)

        if config.graphql.source_enabled:
            source = get_argument_value(args, kwargs, 0, "source")
            span._set_attribute(_GRAPHQL_SOURCE, _get_source_str(source))
        return _call_recording_errors_by_type(span, func, *args, **kwargs)


def _traced_validate(func, args, kwargs):
    if not is_tracing_enabled():
        return func(*args, **kwargs)

    document = get_argument_value(args, kwargs, 1, "ast")
    # If graphql.validate() is called outside graphql.graphql(), graphql.validate will
    # be a top level span. Therefore we must explicitly set the service name.
    with tracer.trace(
        name="graphql.validate",
        span_type=SpanTypes.GRAPHQL,
    ) as span:
        set_service_and_source(span, trace_utils.int_service(None, config.graphql), config.graphql)
        span._set_attribute(COMPONENT, config.graphql.integration_name)

        if config.graphql.source_enabled:
            span._set_attribute(_GRAPHQL_SOURCE, _get_source_str(document))
        errors = _call_recording_errors_by_type(span, func, *args, **kwargs)
        _set_span_errors(errors, span)
        return errors


def _traced_execute_sync(func: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    return _traced_execute(func, args, kwargs, is_sync=True)


def _traced_execute(
    func: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any], is_sync: bool = False
) -> Any:
    if not is_tracing_enabled():
        return func(*args, **kwargs)

    if config.graphql.resolvers_enabled:
        # patch resolvers
        args, kwargs = _inject_trace_middleware_to_args(_resolver_middleware, args, kwargs, is_sync=is_sync)

    # set resource name
    if _graphql_version < (3, 0):
        document = get_argument_value(args, kwargs, 1, "document_ast")
    else:
        document = get_argument_value(args, kwargs, 1, "document")
    operation = _get_operation(document)
    source_enabled = config.graphql.source_enabled
    if source_enabled:
        source_str = _get_source_str(document)
        resource = source_str or None
    else:
        source_str = ""
        resource = _get_operation_resource(operation)
        if resource:
            _set_request_span_resource(resource)

    with tracer.trace(
        name="graphql.execute",
        resource=resource,
        span_type=SpanTypes.GRAPHQL,
    ) as span:
        set_service_and_source(span, trace_utils.int_service(None, config.graphql), config.graphql)
        span._set_attribute(COMPONENT, config.graphql.integration_name)

        span._set_attribute(_SPAN_MEASURED_KEY, 1)

        _set_span_operation_tags(span, operation)
        if source_enabled:
            span._set_attribute(_GRAPHQL_SOURCE, source_str)

        result = _call_recording_errors_by_type(span, func, *args, **kwargs)
        if isinstance(result, ExecutionResult):
            # set error tags if the result contains a list of GraphqlErrors, skip if it's a promise
            _set_span_errors(result.errors, span)
        return result


def _traced_query(func, args, kwargs):
    if not is_tracing_enabled():
        return func(*args, **kwargs)

    # set resource name
    resource = None
    if config.graphql.source_enabled:
        source = get_argument_value(args, kwargs, 1, "source")
        resource = _get_source_str(source) or None

    with tracer.trace(
        name=_request_span_name(),
        resource=resource,
        span_type=SpanTypes.GRAPHQL,
    ) as span:
        set_service_and_source(span, trace_utils.int_service(None, config.graphql), config.graphql)
        span._set_attribute(COMPONENT, config.graphql.integration_name)

        # mark span as measured and set sample rate
        span._set_attribute(_SPAN_MEASURED_KEY, 1)

        result = _call_recording_errors_by_type(span, func, *args, **kwargs)
        if isinstance(result, ExecutionResult):
            # set error tags if the result contains a list of GraphqlErrors, skip if it's a promise
            # If the wrapped validate and execute functions return a list of errors we will duplicate
            # the span errors here.
            _set_span_errors(result.errors, span)
        return result


def _resolver_middleware(next_middleware, root, info, **args):
    """
    trace middleware which wraps the resolvers of graphql fields.
    Note - graphql middlewares can not be a partial. It must be a class or a function.
    """
    if not is_tracing_enabled():
        return next_middleware(root, info, **args)

    with tracer.trace(
        name="graphql.resolve",
        resource=info.field_name,
        span_type=SpanTypes.GRAPHQL,
    ) as span:
        span._set_attribute(COMPONENT, config.graphql.integration_name)

        return _call_recording_errors_by_type(span, next_middleware, root, info, **args)


def _call_recording_errors_by_type(span: Span, func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Call func inside span. With error messages disabled, an exception that escapes func,
    including one that derives only from BaseException, is recorded by its type, and a GraphQL
    error also as a span event without its message, then propagates unchanged; the span does
    not record its message or traceback, or dispatch it to span.exception listeners. Like
    Span.set_exc_info, it does not count SystemExit with exit code 0 as an error.
    """
    if config.graphql.error_messages_enabled:
        return func(*args, **kwargs)
    span._ignore_exception(BaseException)
    try:
        return func(*args, **kwargs)
    except GraphQLError as error:
        _set_span_errors([error], span)
        raise
    except BaseException as error:
        if not (isinstance(error, SystemExit) and error.code == 0):
            span.error = 1
            span._set_attribute(ERROR_TYPE, "%s.%s" % (type(error).__module__, type(error).__name__))
        raise


def _get_middleware_index(is_sync: bool) -> int:
    """Return the positional index of middleware for this GraphQL version."""
    if _graphql_version >= (3, 3):
        # execute_sync omits subscribe_field_resolver and enable_early_execution.
        return 9 if is_sync else 11
    if _graphql_version >= (3, 2, 10):
        # max_coercion_errors was inserted before middleware in 3.2.10.
        return 10
    if _graphql_version >= (3, 2):
        return 9
    return 8


def _inject_trace_middleware_to_args(
    trace_middleware: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any], is_sync: bool = False
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    """
    Adds a trace middleware to graphql.execute(..., middleware, ...)
    """
    middleware_index = _get_middleware_index(is_sync)

    # get middlewares from args or kwargs
    try:
        middlewares = get_argument_value(args, kwargs, middleware_index, "middleware") or []
        if isinstance(middlewares, MiddlewareManager):
            # First we must get the middlewares iterable from the MiddlewareManager then append
            # trace_middleware. For the trace_middleware to be called a new MiddlewareManager will
            # need to initialized. This is handled in graphql.execute():
            # https://github.com/graphql-python/graphql-core/blob/v3.2.1/src/graphql/execution/execute.py#L254
            middlewares: Iterable = middlewares.middlewares
    except ArgumentError:
        middlewares = []

    # Note - graphql middlewares are called in reverse order
    # add trace_middleware to the end of the list to wrap the execution of resolver and all middlewares
    middlewares = list(middlewares) + [trace_middleware]

    # update args and kwargs to contain trace_middleware
    args, kwargs = set_argument_value(args, kwargs, middleware_index, "middleware", middlewares)
    return args, kwargs


def _get_source_str(obj: Union[str, Source, Document]) -> str:
    """
    Parses graphql Documents and "Source" objects to retrieve
    the graphql source input for a request.
    """
    if isinstance(obj, str):
        source_str = obj
    elif isinstance(obj, Source):
        source_str = obj.body
    elif isinstance(obj, Document) and obj.loc is not None:
        source_str = obj.loc.source.body
    else:
        source_str = ""
    # remove new lines, tabs and extra whitespace from source_str
    return re.sub(r"\s+", " ", source_str).strip()


def _validate_error_extensions(error: GraphQLError, error_extension_fields: list) -> dict:
    """Validate user-provided extensions format and return the formatted extensions.
    All extensions values MUST be stringified, EXCEPT for numeric values and
    boolean values, which remain in their original type.
    """
    error_extensions = {}
    for field in error_extension_fields:
        if field in error.extensions:
            if isinstance(error.extensions[field], (int, float, bool)):
                error_extensions[field] = error.extensions[field]
            else:
                error_extensions[field] = str(error.extensions[field])

    return error_extensions


def _set_span_errors(errors: list[GraphQLError], span: Span) -> None:
    """
    Set tags on error span and set span events on each error.
    """
    if not errors:
        # do nothing if the list of graphql errors is empty
        return
    span.error = 1

    exc_type_str = "%s.%s" % (GraphQLError.__module__, GraphQLError.__name__)
    span._set_attribute(ERROR_TYPE, exc_type_str)
    messages_enabled = config.graphql.error_messages_enabled
    if messages_enabled:
        error_msgs = "\n".join([str(error) for error in errors])
        span._set_attribute(ERROR_MSG, error_msgs)
    for error in errors:
        attributes: dict[str, Any] = {}
        if messages_enabled:
            attributes["message"] = error.message
        attributes["type"] = exc_type_str
        if error.locations:
            locations = [f"{loc.line}:{loc.column}" for loc in error.locations]
            attributes["locations"] = locations

        # A traceback repeats the message, so it is left out with the message.
        if error.__traceback__ and messages_enabled:
            exc_type, exc_val, exc_tb = type(error), error, error.__traceback__
            buff = StringIO()
            traceback.print_exception(exc_type, exc_val, exc_tb, file=buff, limit=config._span_traceback_max_size)
            tb = buff.getvalue()

            attributes["stacktrace"] = tb
            span._set_attribute(ERROR_STACK, tb)

            core.dispatch("span.exception", (span, exc_type, exc_val, exc_tb))

        if error.path is not None:
            path = ",".join([str(path_obj) for path_obj in error.path])
            attributes["path"] = path

        error_extension_fields = config.graphql._error_extensions
        if error_extension_fields is not None:
            extensions = _validate_error_extensions(error, error_extension_fields)
            if extensions:
                for key in extensions:
                    attributes[f"extensions.{key}"] = extensions[key]
        span._add_event(
            name="dd.graphql.query.error",
            attributes=attributes,
        )


def _get_operation(document: Any) -> Optional[tuple[str, Optional[str]]]:
    """Return the type and name of the document's operation, or None when the document
    does not have exactly one operation.
    """
    if not isinstance(document, Document):
        return None
    operation_def = graphql.get_operation_ast(document)
    if not operation_def:
        return None
    if _graphql_version < (3, 0):
        operation_type = operation_def.operation
    else:
        # OperationDefinition.operation is an Enum in graphql-core>=3
        operation_type = operation_def.operation.value
    operation_name = operation_def.name.value if operation_def.name else None
    return operation_type, operation_name


def _get_operation_resource(operation: Optional[tuple[str, Optional[str]]]) -> Optional[str]:
    """Return the operation type and name, such as "query HELLO", for use as a resource
    that holds no query text.
    """
    if operation is None:
        return None
    operation_type, operation_name = operation
    if operation_name:
        return f"{operation_type} {operation_name}"
    return operation_type


def _set_request_span_resource(resource: str) -> None:
    """Give the enclosing graphql.request span the operation resource when its own
    resource could not be set without the query text.
    """
    request_span = tracer.current_span()
    if (
        request_span is not None
        and request_span.name == _request_span_name()
        and request_span._get_attribute(COMPONENT) == config.graphql.integration_name
        and request_span.resource == request_span.name
    ):
        request_span.resource = resource


def _request_span_name() -> str:
    return schematize_url_operation("graphql.request", protocol="graphql", direction=SpanDirection.INBOUND)


def _set_span_operation_tags(span: Span, operation: Optional[tuple[str, Optional[str]]]) -> None:
    if operation is None:
        return
    operation_type, operation_name = operation
    span._set_attribute(_GRAPHQL_OPERATION_TYPE, operation_type)
    if operation_name:
        span._set_attribute(_GRAPHQL_OPERATION_NAME, operation_name)
