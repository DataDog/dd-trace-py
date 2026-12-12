import inspect
import os
import sys

import graphql
from graphql import build_schema
from graphql import graphql_sync
import pytest

from ddtrace.contrib.internal.graphql.patch import _graphql_version as graphql_version
from ddtrace.contrib.internal.graphql.patch import patch
from ddtrace.contrib.internal.graphql.patch import unpatch
from ddtrace.internal import core
from ddtrace.trace import tracer
from tests.utils import override_config
from tests.utils import snapshot


@pytest.fixture(autouse=True)
def enable_graphql_patching():
    patch()
    yield
    unpatch()


@pytest.fixture
def enable_graphql_resolvers():
    with override_config("graphql", dict(resolvers_enabled=True)):
        yield


@pytest.fixture
def test_schema():
    return graphql.GraphQLSchema(
        query=graphql.GraphQLObjectType(
            name="RootQueryType",
            fields={"hello": graphql.GraphQLField(graphql.GraphQLString, None, lambda obj, info: "friend")},
        )
    )


@pytest.fixture
def test_source_str():
    return "query HELLO { hello }"


@pytest.fixture
def test_middleware():
    def dummy_middleware(next_middleware, root, info, **args):
        with tracer.trace("test_middleware"):
            return next_middleware(root, info, **args)

    yield dummy_middleware


@pytest.fixture
def test_source(test_source_str):
    return graphql.Source(test_source_str)


@pytest.mark.asyncio
async def test_graphql(test_schema, test_source_str, snapshot_context):
    with snapshot_context():
        if graphql_version < (3, 0):
            result = graphql.graphql(test_schema, test_source_str)
        else:
            result = await graphql.graphql(test_schema, test_source_str)
        assert result.data == {"hello": "friend"}


@pytest.mark.asyncio
async def test_graphql_with_traced_resolver(test_schema, test_source_str, snapshot_context, enable_graphql_resolvers):
    with snapshot_context():
        if graphql_version < (3, 0):
            result = graphql.graphql(test_schema, test_source_str)
        else:
            result = await graphql.graphql(test_schema, test_source_str)
        assert result.data == {"hello": "friend"}


def resolve_fail(root, info):
    undefined_var = None
    return undefined_var.property


@snapshot(
    ignores=["meta.error.stack", "meta.events"],
    variants={"2.x": graphql_version >= (3, 0), "3.x": graphql_version < (3, 0)},
)
def test_graphql_fail(enable_graphql_resolvers):
    query = """
    query {
      fail
    }
    """

    resolvers = {
        "Query": {
            "fail": resolve_fail,
        }
    }
    schema_definition = """
    type Query {
        fail: String
    }
    """

    test_schema = build_schema(schema_definition)
    result = graphql_sync(
        test_schema, query, root_value=None, field_resolver=lambda _type, _field: resolvers[_type.name][_field.name]
    )

    assert result.errors is not None
    assert len(result.errors) == 1
    assert isinstance(result.errors[0], graphql.error.GraphQLError)
    assert "'NoneType' object has no attribute 'name'" in result.errors[0].message


@pytest.mark.asyncio
async def test_graphql_error(test_schema, snapshot_context):
    with snapshot_context(ignores=["meta.error.type", "meta.error.message", "meta.events"]):
        if graphql_version < (3, 0):
            result = graphql.graphql(test_schema, "query my_query{ invalid_schema }")
        else:
            result = await graphql.graphql(test_schema, "query my_query{ invalid_schema }")
        assert len(result.errors) == 1
        assert isinstance(result.errors[0], graphql.error.GraphQLError)
        assert "Cannot query field" in result.errors[0].message


@snapshot(token_override="tests.contrib.graphql.test_graphql.test_graphql")
@pytest.mark.skipif(graphql_version >= (3, 0), reason="graphql version>=3.0 does not return a promise")
def test_graphql_v2_promise(test_schema, test_source_str):
    promise = graphql.graphql(test_schema, test_source_str, return_promise=True)
    result = promise.get()
    assert result.data == {"hello": "friend"}


@snapshot(
    token_override="tests.contrib.graphql.test_graphql.test_graphql_error",
    ignores=["meta.error.type", "meta.error.message"],
)
@pytest.mark.skipif(graphql_version >= (3, 0), reason="graphql.graphql is NOT async in v2.0")
def test_graphql_error_v2_promise(test_schema):
    promise = graphql.graphql(test_schema, "query my_query{ invalid_schema }", return_promise=True)
    result = promise.get()
    assert len(result.errors) == 1
    assert isinstance(result.errors[0], graphql.error.GraphQLError)
    assert result.errors[0].message == 'Cannot query field "invalid_schema" on type "RootQueryType".'


@snapshot()
@pytest.mark.skipif(graphql_version >= (3, 0), reason="graphql.graphql is NOT async in v2.0")
def test_graphql_v2_with_document(test_schema, test_source_str):
    source = graphql.language.source.Source(test_source_str, "GraphQL request")
    document_ast = graphql.language.parser.parse(source)
    result = graphql.graphql(test_schema, document_ast)
    assert result.data == {"hello": "friend"}


@snapshot()
def test_graphql_with_document_with_no_location(test_schema, test_source_str):
    source = graphql.language.source.Source(test_source_str, "GraphQL request")
    document_ast = graphql.language.parser.parse(source, no_location=True)
    result = graphql.execute(test_schema, document_ast)
    assert result.data == {"hello": "friend"}


@snapshot(token_override="tests.contrib.graphql.test_graphql.test_graphql")
@pytest.mark.skipif(graphql_version < (3, 0), reason="graphql.graphql_sync is NOT supported in v2.0")
def test_graphql_sync(test_schema, test_source_str):
    result = graphql.graphql_sync(test_schema, test_source_str)
    assert result.data == {"hello": "friend"}


@snapshot()
def test_graphql_execute_with_middleware(test_schema, test_source_str, test_middleware, enable_graphql_resolvers):
    with tracer.trace("test-execute-instrumentation"):
        source = graphql.language.source.Source(test_source_str, "GraphQL request")
        ast = graphql.language.parser.parse(source)
        # execute() can be imported from two modules, ensure both are patched
        res1 = graphql.execute(test_schema, ast, middleware=[test_middleware])
        res2 = graphql.execution.execute(test_schema, ast, middleware=[test_middleware])
        assert res1.data == {"hello": "friend"}
        assert res2.data == {"hello": "friend"}


@snapshot(token_override="tests.contrib.graphql.test_graphql.test_graphql_execute_with_middleware")
@pytest.mark.skipif(graphql_version < (3, 1), reason="graphql.execute_sync is not supported in graphql<3.1")
def test_graphql_execute_sync_with_middlware_manager(
    test_schema, test_source_str, test_middleware, enable_graphql_resolvers
):
    with tracer.trace("test-execute-instrumentation"):
        source = graphql.language.source.Source(test_source_str, "GraphQL request")
        ast = graphql.language.parser.parse(source)
        middleware_manager = graphql.MiddlewareManager(test_middleware)
        # execute_sync() can be imported from two modules, ensure both are patched
        res1 = graphql.execute_sync(test_schema, ast, middleware=middleware_manager)
        res2 = graphql.execution.execute_sync(test_schema, ast, middleware=middleware_manager)
        assert res1.data == {"hello": "friend"}
        assert res2.data == {"hello": "friend"}


@pytest.mark.parametrize("entry_point", ["execute", "execute_sync"])
@pytest.mark.parametrize("positional", [False, True])
@pytest.mark.parametrize("use_manager", [False, True])
@pytest.mark.parametrize("resolver_error", [False, True])
def test_execute_argument_forwarding(
    entry_point, positional, use_manager, resolver_error, enable_graphql_resolvers, test_spans
):
    calls = []
    root = {"hello": "friend"}
    context = object()
    error = ValueError("resolver failed")

    def resolve(root_value, info, name):
        assert root_value is root
        assert info.context is context
        assert name == "world"
        calls.append("resolver")
        if resolver_error:
            raise error
        return root_value["hello"] + " " + name

    def first(next_resolver, root_value, info, **kwargs):
        calls.append("first")
        return next_resolver(root_value, info, **kwargs)

    def second(next_resolver, root_value, info, **kwargs):
        calls.append("second")
        return next_resolver(root_value, info, **kwargs)

    schema = graphql.GraphQLSchema(
        query=graphql.GraphQLObjectType(
            "Query",
            {"hello": graphql.GraphQLField(graphql.GraphQLString, {"name": graphql.GraphQLString}, resolve=resolve)},
        )
    )
    document = graphql.parse("query Hello($name: String!) { hello(name: $name) }")
    middlewares = [first, second]
    middleware = graphql.MiddlewareManager(*middlewares) if use_manager else middlewares
    execute = getattr(graphql, entry_point)
    arguments = dict(
        schema=schema,
        document=document,
        root_value=root,
        context_value=context,
        variable_values={"name": "world"},
        operation_name="Hello",
        middleware=middleware,
    )
    if positional:
        bound = inspect.signature(execute).bind_partial(**arguments)
        bound.apply_defaults()
        result = execute(*bound.args, **bound.kwargs)
    else:
        result = execute(**arguments)

    assert calls == ["second", "first", "resolver"]
    assert middlewares == [first, second]
    if use_manager:
        assert middleware.middlewares == (first, second)
    if resolver_error:
        assert result.data == {"hello": None}
        assert result.errors[0].original_error is error
    else:
        assert result.data == {"hello": "friend world"}
        assert result.errors is None

    execution_spans = list(test_spans.filter_spans(name="graphql.execute"))
    resolver_spans = list(test_spans.filter_spans(name="graphql.resolve"))
    assert len(execution_spans) == 1
    assert len(resolver_spans) == 1
    assert resolver_spans[0].parent_id == execution_spans[0].span_id
    assert execution_spans[0].error == int(resolver_error)


def test_execute_sync_patch_lifecycle(test_schema, test_source_str, enable_graphql_resolvers, test_spans):
    document = graphql.parse(test_source_str)
    test_spans.pop()
    for operation, expected_spans in [(patch, 1), (patch, 1), (unpatch, 0), (unpatch, 0), (patch, 1)]:
        operation()
        result = graphql.execute_sync(test_schema, document)
        assert result.data == {"hello": "friend"}
        assert len(list(test_spans.filter_spans(name="graphql.execute"))) == expected_spans
        assert len(list(test_spans.filter_spans(name="graphql.resolve"))) == expected_spans
        test_spans.pop()


@snapshot(ignores=["meta.error.stack", "meta.events"])
def test_regression_graphql_error_locations_none():
    """
    Ensure GraphQLError with `locations=None` does not cause patching issues.
    """
    error = graphql.GraphQLError(message="Test error with no locations")
    error.locations = None
    result = graphql.ExecutionResult(data=None, errors=[error])

    assert result.errors[0].locations is None


@pytest.mark.snapshot
@pytest.mark.skipif(graphql_version < (3, 0), reason="graphql.graphql_sync is NOT supported in v2.0")
@pytest.mark.parametrize(
    "service_name, schema_version",
    [(None, None), ("my-service", None), (None, "v0"), ("my-service", "v0"), (None, "v1"), ("my-service", "v1")],
)
def test_span_schematization(ddtrace_run_python_code_in_subprocess, schema_version, service_name):
    code = """
import sys
import pytest
import graphql
from tests.contrib.graphql.test_graphql import test_schema
from tests.contrib.graphql.test_graphql import test_source_str
from tests.contrib.graphql.test_graphql import enable_graphql_patching

def test(test_schema, test_source_str):
    result = graphql.graphql_sync(test_schema, test_source_str)
    assert result.data == {"hello": "friend"}

if __name__ == "__main__":
    sys.exit(pytest.main(["-x", __file__]))
    """

    env = os.environ.copy()
    if service_name:
        env["DD_SERVICE"] = service_name
    if schema_version:
        env["DD_TRACE_SPAN_ATTRIBUTE_SCHEMA"] = schema_version
    out, err, status, _ = ddtrace_run_python_code_in_subprocess(code, env=env)
    assert status == 0, out.decode()
    assert err == b"", err.decode()


SECRET = "SECRET-1234"


@pytest.fixture
def disable_graphql_source():
    with override_config("graphql", dict(source_enabled=False)):
        yield


@pytest.fixture
def disable_graphql_error_messages():
    with override_config("graphql", dict(error_messages_enabled=False)):
        yield


@pytest.fixture
def count_schema():
    return build_schema("type Query { count(n: Int): Int }")


@snapshot()
def test_graphql_source_disabled(test_schema, test_source_str, disable_graphql_source):
    result = graphql_sync(test_schema, test_source_str)

    assert result.data == {"hello": "friend"}


@snapshot(ignores=["meta.events"])
def test_graphql_source_and_error_messages_disabled(
    enable_graphql_resolvers, disable_graphql_source, disable_graphql_error_messages
):
    def resolve_count(root, info, n):
        raise ValueError("cannot count %s" % n)

    schema = graphql.GraphQLSchema(
        query=graphql.GraphQLObjectType(
            "Query",
            {
                "count": graphql.GraphQLField(
                    graphql.GraphQLInt,
                    args={"n": graphql.GraphQLArgument(graphql.GraphQLString)},
                    resolve=resolve_count,
                )
            },
        )
    )

    result = graphql_sync(schema, 'query COUNT { count(n: "%s") }' % SECRET)

    assert SECRET in result.errors[0].message


def _graphql_spans(test_spans):
    return [span for span in test_spans.get_spans() if span.name.startswith("graphql.")]


def _recorded_text(span):
    texts = [span.resource, *map(str, span.get_tags().values())]
    for event in span._get_events():
        texts.extend(str(value) for value in event.attributes.values())
    return " ".join(texts)


@pytest.mark.parametrize(
    "source, resource",
    [("query HELLO { hello }", "query HELLO"), ("{ hello }", "query")],
    ids=["named", "anonymous"],
)
def test_source_disabled_names_execute_after_the_operation(
    test_schema, source, resource, disable_graphql_source, test_spans
):
    result = graphql_sync(test_schema, source)

    assert result.data == {"hello": "friend"}
    spans = _graphql_spans(test_spans)
    assert {span.name for span in spans} >= {"graphql.parse", "graphql.validate", "graphql.execute"}
    for span in spans:
        assert span.get_tag("graphql.source") is None
        assert "hello }" not in span.resource
    (execute_span,) = test_spans.filter_spans(name="graphql.execute")
    assert execute_span.resource == resource
    request_spans = [
        span for span in spans if span.name not in ("graphql.parse", "graphql.validate", "graphql.execute")
    ]
    assert len(request_spans) == 1
    assert request_spans[0].resource == resource


def test_source_disabled_nested_execute_leaves_the_outer_execute_resource(
    test_schema, disable_graphql_source, test_spans
):
    inner_document = graphql.parse("query INNER { hello }")

    def resolve_nested(root, info):
        return graphql.execute(test_schema, inner_document).data["hello"]

    schema = graphql.GraphQLSchema(
        query=graphql.GraphQLObjectType(
            "Query", {"nested": graphql.GraphQLField(graphql.GraphQLString, resolve=resolve_nested)}
        )
    )

    result = graphql_sync(schema, "query A { nested } query B { nested }", operation_name="A")

    assert result.data == {"nested": "friend"}
    outer_span, inner_span = sorted(test_spans.filter_spans(name="graphql.execute"), key=lambda span: span.start_ns)
    assert outer_span.resource == "graphql.execute"
    assert inner_span.resource == "query INNER"


def test_source_disabled_request_keeps_its_name_when_parsing_fails(test_schema, disable_graphql_source, test_spans):
    result = graphql_sync(test_schema, "{ hello(")

    assert result.errors
    spans = _graphql_spans(test_spans)
    request_spans = [
        span for span in spans if span.name not in ("graphql.parse", "graphql.validate", "graphql.execute")
    ]
    assert len(request_spans) == 1
    assert request_spans[0].resource == request_spans[0].name
    for span in spans:
        assert span.get_tag("graphql.source") is None


def test_syntax_error_type_is_recorded_by_default(test_spans):
    with pytest.raises(graphql.GraphQLError):
        graphql.parse('{ hello(name "%s") }' % SECRET)

    (parse_span,) = test_spans.filter_spans(name="graphql.parse")
    assert parse_span.get_tag("error.type") == "graphql.error.syntax_error.GraphQLSyntaxError"
    assert SECRET in parse_span.get_tag("error.message")


def test_error_messages_disabled_keeps_validation_errors_without_messages(
    count_schema, disable_graphql_error_messages, test_spans
):
    result = graphql_sync(count_schema, '{ count(n: "%s") }' % SECRET)

    assert SECRET in result.errors[0].message
    (validate_span,) = test_spans.filter_spans(name="graphql.validate")
    assert validate_span.error == 1
    assert validate_span.get_tag("error.type") == "graphql.error.graphql_error.GraphQLError"
    assert validate_span.get_tag("error.message") is None
    assert validate_span.get_tag("error.stack") is None
    (event,) = validate_span._get_events()
    assert event.name == "dd.graphql.query.error"
    assert "message" not in event.attributes
    assert event.attributes["locations"] == ["1:12"]


def test_error_messages_disabled_records_a_syntax_error_without_its_message(disable_graphql_error_messages, test_spans):
    with pytest.raises(graphql.GraphQLError) as raised:
        graphql.parse('{ hello(name "%s") }' % SECRET)

    assert SECRET in str(raised.value)
    (parse_span,) = test_spans.filter_spans(name="graphql.parse")
    assert parse_span.error == 1
    assert parse_span.get_tag("error.type") == "graphql.error.graphql_error.GraphQLError"
    assert parse_span.get_tag("error.message") is None
    assert parse_span.get_tag("error.stack") is None
    assert SECRET not in _recorded_text(parse_span).replace(parse_span.get_tag("graphql.source"), "")


def test_error_messages_disabled_drops_a_resolver_error_message_and_stack(disable_graphql_error_messages, test_spans):
    def resolve_boom(root, info):
        raise ValueError(SECRET)

    schema = graphql.GraphQLSchema(
        query=graphql.GraphQLObjectType(
            "Query", {"boom": graphql.GraphQLField(graphql.GraphQLString, resolve=resolve_boom)}
        )
    )

    result = graphql_sync(schema, "{ boom }")

    assert result.errors[0].message == SECRET
    (execute_span,) = test_spans.filter_spans(name="graphql.execute")
    assert execute_span.error == 1
    assert execute_span.get_tag("error.message") is None
    assert execute_span.get_tag("error.stack") is None
    (event,) = execute_span._get_events()
    assert "message" not in event.attributes
    assert "stacktrace" not in event.attributes
    assert event.attributes["path"] == "boom"


@pytest.mark.parametrize(
    "source, variables",
    [
        ('{ count(n "%s") }' % SECRET, None),
        ('{ count(n: "%s") }' % SECRET, None),
        ("query Count($n: Int) { count(n: $n) }", {"n": SECRET}),
    ],
    ids=["syntax_error", "inline_value", "variable_value"],
)
def test_source_and_error_messages_disabled_keep_input_values_off_every_span(
    count_schema, source, variables, disable_graphql_source, disable_graphql_error_messages, test_spans
):
    result = graphql_sync(count_schema, source, variable_values=variables)

    assert result.errors
    spans = _graphql_spans(test_spans)
    assert spans
    for span in spans:
        assert SECRET not in _recorded_text(span), span.name


class _Blocked(BaseException):
    pass


@pytest.mark.parametrize("resolvers_enabled", [True, False], ids=["resolver_spans", "no_resolver_spans"])
def test_error_messages_disabled_records_an_escaping_exception_by_type(
    resolvers_enabled, disable_graphql_error_messages, test_spans
):
    def resolve_blocked(root, info):
        raise _Blocked(SECRET)

    schema = graphql.GraphQLSchema(
        query=graphql.GraphQLObjectType(
            "Query", {"blocked": graphql.GraphQLField(graphql.GraphQLString, resolve=resolve_blocked)}
        )
    )
    dispatched = []

    def on_span_exception(*args):
        dispatched.append(args)

    core.on("span.exception", on_span_exception)
    try:
        with override_config("graphql", dict(resolvers_enabled=resolvers_enabled)):
            with pytest.raises(_Blocked) as raised:
                graphql_sync(schema, "{ blocked }")
    finally:
        core.reset_listeners("span.exception", on_span_exception)

    assert str(raised.value) == SECRET
    assert dispatched == []
    escaped = [span for span in _graphql_spans(test_spans) if span.name not in ("graphql.parse", "graphql.validate")]
    assert len(escaped) == (3 if resolvers_enabled else 2)
    for span in _graphql_spans(test_spans):
        assert SECRET not in _recorded_text(span), span.name
        assert span.get_tag("error.stack") is None
    for span in escaped:
        assert span.error == 1
        assert span.get_tag("error.type") == "tests.contrib.graphql.test_graphql._Blocked"


def test_error_messages_disabled_does_not_count_a_clean_exit_as_an_error(
    enable_graphql_resolvers, disable_graphql_error_messages, test_spans
):
    def resolve_exit(root, info):
        sys.exit(0)

    schema = graphql.GraphQLSchema(
        query=graphql.GraphQLObjectType(
            "Query", {"exit": graphql.GraphQLField(graphql.GraphQLString, resolve=resolve_exit)}
        )
    )

    with pytest.raises(SystemExit):
        graphql_sync(schema, "{ exit }")

    spans = _graphql_spans(test_spans)
    assert test_spans.filter_spans(name="graphql.resolve")
    for span in spans:
        assert span.error == 0, span.name
        assert span.get_tag("error.type") is None, span.name


def test_error_messages_disabled_keeps_configured_extensions(test_spans):
    def resolve_refused(root, info):
        raise graphql.GraphQLError("refused %s" % SECRET, extensions={"code": "REFUSED"})

    schema = graphql.GraphQLSchema(
        query=graphql.GraphQLObjectType(
            "Query", {"refused": graphql.GraphQLField(graphql.GraphQLString, resolve=resolve_refused)}
        )
    )

    with override_config("graphql", dict(error_messages_enabled=False, _error_extensions=["code"])):
        graphql_sync(schema, "{ refused }")

    (execute_span,) = test_spans.filter_spans(name="graphql.execute")
    (event,) = execute_span._get_events()
    assert event.attributes["extensions.code"] == "REFUSED"
    assert "message" not in event.attributes
    assert SECRET not in _recorded_text(execute_span)


@pytest.mark.parametrize("error_messages_enabled", [True, False])
def test_span_exception_is_dispatched_only_with_error_messages(
    error_messages_enabled, enable_graphql_resolvers, test_spans
):
    dispatched = []

    def on_span_exception(span, exc_type, exc_val, exc_tb):
        dispatched.append(exc_val)

    def resolve_boom(root, info):
        raise ValueError(SECRET)

    schema = graphql.GraphQLSchema(
        query=graphql.GraphQLObjectType(
            "Query", {"boom": graphql.GraphQLField(graphql.GraphQLString, resolve=resolve_boom)}
        )
    )

    core.on("span.exception", on_span_exception)
    try:
        with override_config("graphql", dict(error_messages_enabled=error_messages_enabled)):
            graphql_sync(schema, "{ boom }")
            with pytest.raises(graphql.GraphQLError):
                graphql.parse('{ hello(name "%s") }' % SECRET)
    finally:
        core.reset_listeners("span.exception", on_span_exception)

    if error_messages_enabled:
        assert dispatched
    else:
        assert dispatched == []


def test_error_messages_disabled_records_only_the_type_on_resolver_spans(
    enable_graphql_resolvers, disable_graphql_error_messages, test_spans
):
    def resolve_boom(root, info):
        raise ValueError(SECRET)

    schema = graphql.GraphQLSchema(
        query=graphql.GraphQLObjectType(
            "Query", {"boom": graphql.GraphQLField(graphql.GraphQLString, resolve=resolve_boom)}
        )
    )

    result = graphql_sync(schema, "{ boom }")

    assert result.errors[0].message == SECRET
    (resolve_span,) = test_spans.filter_spans(name="graphql.resolve")
    assert resolve_span.error == 1
    assert resolve_span.get_tag("error.type") == "builtins.ValueError"
    assert resolve_span.get_tag("error.message") is None
    assert resolve_span.get_tag("error.stack") is None
    for span in _graphql_spans(test_spans):
        assert SECRET not in _recorded_text(span), span.name
