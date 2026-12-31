from typing import Any
from typing import Awaitable
from typing import Callable

from wrapt import wrap_function_wrapper as _w

from ddtrace import config
from ddtrace._trace.events import DatastoreOperationEvent
from ddtrace.contrib.internal.trace_utils import ext_service
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.ext import SpanTypes
from ddtrace.internal import core
from ddtrace.internal.core.events.update import ContextUpdateEvent
from ddtrace.internal.schema import schematize_cloud_api_operation
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils.wrappers import unwrap as _u
from ddtrace.vendor.packaging.version import parse as parse_version


DD_PATCH_ATTR = "_datadog_patch"

SERVICE_NAME = schematize_service_name("algoliasearch")
APP_NAME = "algoliasearch"
V0 = parse_version("0.0")
V1 = parse_version("1.0")
V2 = parse_version("2.0")
# 4.0 prereleases sort below 4.0 and already ship the rewritten client, so the
# cutoff has to sit below them rather than at 4.0 itself.
V4 = parse_version("4.0.dev0")

try:
    import algoliasearch

    try:
        from algoliasearch.version import VERSION
    except ImportError:
        # algoliasearch >= 4 is a generated client and replaced the version
        # submodule with a package level __version__.
        VERSION = getattr(algoliasearch, "__version__", "")

    algoliasearch_version = parse_version(VERSION) if VERSION else V0

    # Default configuration
    config._add("algoliasearch", dict(_default_service=SERVICE_NAME, collect_query_text=False))
except ImportError:
    algoliasearch_version = V0
    VERSION = ""


def get_version() -> str:
    return VERSION


def _supported_versions() -> dict[str, str]:
    return {"algoliasearch": ">=2.6.3"}


def patch():
    if algoliasearch_version == V0:
        return

    if getattr(algoliasearch, DD_PATCH_ATTR, False):
        return

    algoliasearch._datadog_patch = True

    if algoliasearch_version < V2 and algoliasearch_version >= V1:
        _w(algoliasearch.index, "Index.search", _patched_search)
    elif algoliasearch_version >= V2 and algoliasearch_version < V4:
        from algoliasearch import search_index

        _w(search_index, "SearchIndex.search", _patched_search)
    elif algoliasearch_version >= V4:
        _patch_v4()


def unpatch():
    if algoliasearch_version == V0:
        return

    if getattr(algoliasearch, DD_PATCH_ATTR, False):
        setattr(algoliasearch, DD_PATCH_ATTR, False)

        if algoliasearch_version < V2 and algoliasearch_version >= V1:
            _u(algoliasearch.index.Index, "search")
        elif algoliasearch_version >= V2 and algoliasearch_version < V4:
            from algoliasearch import search_index

            _u(search_index.SearchIndex, "search")
        elif algoliasearch_version >= V4:
            _unpatch_v4()


def _v4_search_methods():
    # 4.0 prereleases ship a different client layout, so only report what is actually there.
    try:
        from algoliasearch.search import client
    except ImportError:
        return []

    methods = (("SearchClientSync", _patched_search_single_index), ("SearchClient", _patched_search_single_index_async))
    return [
        (client_class, wrapper)
        for class_name, wrapper in methods
        if hasattr(client_class := getattr(client, class_name, None), "search_single_index")
    ]


def _patch_v4():
    for client_class, wrapper in _v4_search_methods():
        _w(client_class, "search_single_index", wrapper)


def _unpatch_v4():
    for client_class, _ in _v4_search_methods():
        _u(client_class, "search_single_index")


# DEV: this maps serves the dual purpose of enumerating the algoliasearch.search() query_args that
# will be sent along as tags, as well as converting arguments names into tag names compliant with
# tag naming recommendations set out here: https://docs.datadoghq.com/tagging/
QUERY_ARGS_DD_TAG_MAP = {
    "page": "page",
    "hitsPerPage": "hits_per_page",
    "attributesToRetrieve": "attributes_to_retrieve",
    "attributesToHighlight": "attributes_to_highlight",
    "attributesToSnippet": "attributes_to_snippet",
    "minWordSizefor1Typo": "min_word_size_for_1_typo",
    "minWordSizefor2Typos": "min_word_size_for_2_typos",
    "getRankingInfo": "get_ranking_info",
    "aroundLatLng": "around_lat_lng",
    "numericFilters": "numeric_filters",
    "tagFilters": "tag_filters",
    "queryType": "query_type",
    "optionalWords": "optional_words",
    "distinct": "distinct",
}


def _search_context(query_text: Any, query_args: Any) -> core.ExecutionContext[DatastoreOperationEvent]:
    tags: dict[str, Any] = {}
    if config.algoliasearch.collect_query_text and query_text is not None:
        tags["query.text"] = query_text

    if query_args and isinstance(query_args, dict):
        for query_arg, tag_name in QUERY_ARGS_DD_TAG_MAP.items():
            value = query_args.get(query_arg)
            if value is not None:
                # Booleans are string tags here, not metrics.
                tags[f"query.args.{tag_name}"] = str(value) if isinstance(value, (bool, bytes)) else value

    event = DatastoreOperationEvent(
        component=config.algoliasearch.integration_name,
        integration_config=config.algoliasearch,
        operation_name=schematize_cloud_api_operation(
            "algoliasearch.search", cloud_provider="algoliasearch", cloud_service="search"
        ),
        span_type=SpanTypes.HTTP,
        tags=tags,
    )
    event.resolve_service_on_end = False
    ctx = core.context_with_event(event)
    # Set after the span starts, so the span keeps the version of its trace.
    ctx.set_item("service", ext_service(None, config.algoliasearch))
    return ctx


def _set_result(
    ctx: core.ExecutionContext[DatastoreOperationEvent], processing_time_ms: Any, number_of_hits: Any
) -> None:
    counters = {"processing_time_ms": processing_time_ms, "number_of_hits": number_of_hits}
    tags = {name: value for name, value in counters.items() if value is not None}
    core.dispatch_event(ContextUpdateEvent(context=ctx, tags=tags))


def _patched_search(
    func: Callable[..., Any], instance: Any, wrapt_args: tuple[Any, ...], wrapt_kwargs: dict[str, Any]
) -> Any:
    """
    wrapt_args is called the way it is to distinguish it from the 'args'
    argument to the algoliasearch.index.Index.search() method.
    """

    if algoliasearch_version < V2 and algoliasearch_version >= V1:
        function_query_arg_name = "args"
    elif algoliasearch_version >= V2 and algoliasearch_version < V4:
        function_query_arg_name = "request_options"
    else:
        return func(*wrapt_args, **wrapt_kwargs)

    if not is_tracing_enabled():
        return func(*wrapt_args, **wrapt_kwargs)

    query_text = get_argument_value(wrapt_args, wrapt_kwargs, 0, "query", optional=True)
    query_args = get_argument_value(wrapt_args, wrapt_kwargs, 1, function_query_arg_name, optional=True)

    with _search_context(query_text, query_args) as ctx:
        # Result would look like this
        # {
        #   'hits': [
        #     {
        #       .... your search results ...
        #     }
        #   ],
        #   'processingTimeMS': 1,
        #   'nbHits': 1,
        #   'hitsPerPage': 20,
        #   'exhaustiveNbHits': true,
        #   'params': 'query=xxx',
        #   'nbPages': 1,
        #   'query': 'xxx',
        #   'page': 0
        # }
        result = func(*wrapt_args, **wrapt_kwargs)

        if isinstance(result, dict):
            _set_result(ctx, result.get("processingTimeMS"), result.get("nbHits"))

        return result


def _v4_search_params(wrapt_args: tuple[Any, ...], wrapt_kwargs: dict[str, Any]) -> dict[str, Any]:
    """
    Normalize the search parameters of a 4.x search_single_index() call into a dict keyed by
    the API parameter names used in QUERY_ARGS_DD_TAG_MAP.

    The generated client accepts a plain dict, a SearchParamsObject, a SearchParams wrapper
    around one, or a SearchParamsString (a pre-encoded query string, which is left unparsed).
    """
    params: Any = get_argument_value(wrapt_args, wrapt_kwargs, 1, "search_params", optional=True)
    # SearchParams is a oneOf wrapper holding the concrete model.
    params = getattr(params, "actual_instance", params)
    if hasattr(params, "to_dict"):
        try:
            params = params.to_dict()
        except Exception:
            # The client serializes the same model, so it reports the error to the caller itself.
            return {}
    return params if isinstance(params, dict) else {}


def _v4_search_context(
    wrapt_args: tuple[Any, ...], wrapt_kwargs: dict[str, Any]
) -> core.ExecutionContext[DatastoreOperationEvent]:
    params = _v4_search_params(wrapt_args, wrapt_kwargs)
    return _search_context(params.get("query"), params)


def _set_v4_result(ctx: core.ExecutionContext[DatastoreOperationEvent], result: Any) -> None:
    # result is a SearchResponse model, whose counters are optional.
    _set_result(ctx, getattr(result, "processing_time_ms", None), getattr(result, "nb_hits", None))


def _patched_search_single_index(
    func: Callable[..., Any], instance: Any, wrapt_args: tuple[Any, ...], wrapt_kwargs: dict[str, Any]
) -> Any:
    if not is_tracing_enabled():
        return func(*wrapt_args, **wrapt_kwargs)

    with _v4_search_context(wrapt_args, wrapt_kwargs) as ctx:
        result = func(*wrapt_args, **wrapt_kwargs)
        _set_v4_result(ctx, result)
        return result


async def _patched_search_single_index_async(
    func: Callable[..., Awaitable[Any]], instance: Any, wrapt_args: tuple[Any, ...], wrapt_kwargs: dict[str, Any]
) -> Any:
    if not is_tracing_enabled():
        return await func(*wrapt_args, **wrapt_kwargs)

    with _v4_search_context(wrapt_args, wrapt_kwargs) as ctx:
        result = await func(*wrapt_args, **wrapt_kwargs)
        _set_v4_result(ctx, result)
        return result
