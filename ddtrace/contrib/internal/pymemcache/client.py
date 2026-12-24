from collections.abc import Iterable
from typing import Any
from typing import Callable
from typing import Optional

from pymemcache.client.base import Client
from pymemcache.client.base import PooledClient
from pymemcache.client.hash import HashClient
from pymemcache.exceptions import MemcacheClientError
from pymemcache.exceptions import MemcacheIllegalInputError
from pymemcache.exceptions import MemcacheServerError
from pymemcache.exceptions import MemcacheUnknownCommandError
from pymemcache.exceptions import MemcacheUnknownError
import wrapt

from ddtrace.constants import _SPAN_MEASURED_KEY
from ddtrace.constants import SPAN_KIND
from ddtrace.contrib import trace_utils
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.contrib.internal.trace_utils import set_service_and_source
from ddtrace.ext import SpanKind
from ddtrace.ext import SpanTypes
from ddtrace.ext import db
from ddtrace.ext import memcached as memcachedx
from ddtrace.ext import net
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.logger import get_logger
from ddtrace.internal.schema import schematize_cache_operation
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.settings import env
from ddtrace.internal.settings._config import config
from ddtrace.internal.utils.formats import asbool
from ddtrace.trace import tracer


log = get_logger(__name__)

config._add(
    "pymemcache",
    dict(
        _default_service=schematize_service_name(memcachedx.SERVICE),
        command_enabled=asbool(env.get("DD_TRACE_MEMCACHED_COMMAND_ENABLED", default=False)),
    ),
)

# keep a reference to the original unpatched clients
_Client = Client
_HashClient = HashClient


class _WrapperBase(wrapt.ObjectProxy):
    def __init__(self, wrapped_class: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        c = wrapped_class(*args, **kwargs)
        super().__init__(c)

        # Keep per-client connection tags so spans can be enriched.
        self._datadog_tags = _get_address_tags(*args, **kwargs)

    def _trace_function_as_command(self, func: Callable[..., Any], cmd: str, *args: Any, **kwargs: Any) -> Any:
        # TODO: remove when switching to core API
        if not is_tracing_enabled():
            return func(*args, **kwargs)

        return _trace(func, cmd, self._datadog_tags, *args, **kwargs)


class WrappedClient(_WrapperBase):
    """Wrapper providing patched methods of a pymemcache Client.

    Relevant connection information is obtained during initialization and
    attached to each span.

    Keys are tagged in spans for methods that act upon a key.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(_Client, *args, **kwargs)

    def set(self, *args: Any, **kwargs: Any) -> Any:
        return self._traced_cmd("set", *args, **kwargs)

    def set_many(self, *args: Any, **kwargs: Any) -> Any:
        return self._traced_cmd("set_many", *args, **kwargs)

    def add(self, *args: Any, **kwargs: Any) -> Any:
        return self._traced_cmd("add", *args, **kwargs)

    def replace(self, *args: Any, **kwargs: Any) -> Any:
        return self._traced_cmd("replace", *args, **kwargs)

    def append(self, *args: Any, **kwargs: Any) -> Any:
        return self._traced_cmd("append", *args, **kwargs)

    def prepend(self, *args: Any, **kwargs: Any) -> Any:
        return self._traced_cmd("prepend", *args, **kwargs)

    def cas(self, *args: Any, **kwargs: Any) -> Any:
        return self._traced_cmd("cas", *args, **kwargs)

    def get(self, *args: Any, **kwargs: Any) -> Any:
        return self._traced_cmd("get", *args, **kwargs)

    def get_many(self, *args: Any, **kwargs: Any) -> Any:
        return self._traced_cmd("get_many", *args, **kwargs)

    def gets(self, *args: Any, **kwargs: Any) -> Any:
        return self._traced_cmd("gets", *args, **kwargs)

    def gets_many(self, *args: Any, **kwargs: Any) -> Any:
        return self._traced_cmd("gets_many", *args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> Any:
        return self._traced_cmd("delete", *args, **kwargs)

    def delete_many(self, *args: Any, **kwargs: Any) -> Any:
        return self._traced_cmd("delete_many", *args, **kwargs)

    def incr(self, *args: Any, **kwargs: Any) -> Any:
        return self._traced_cmd("incr", *args, **kwargs)

    def decr(self, *args: Any, **kwargs: Any) -> Any:
        return self._traced_cmd("decr", *args, **kwargs)

    def touch(self, *args: Any, **kwargs: Any) -> Any:
        return self._traced_cmd("touch", *args, **kwargs)

    def stats(self, *args: Any, **kwargs: Any) -> Any:
        return self._traced_cmd("stats", *args, **kwargs)

    def version(self, *args: Any, **kwargs: Any) -> Any:
        return self._traced_cmd("version", *args, **kwargs)

    def flush_all(self, *args: Any, **kwargs: Any) -> Any:
        return self._traced_cmd("flush_all", *args, **kwargs)

    def quit(self, *args: Any, **kwargs: Any) -> Any:
        return self._traced_cmd("quit", *args, **kwargs)

    def set_multi(self, *args: Any, **kwargs: Any) -> Any:
        """set_multi is an alias for set_many"""
        return self._traced_cmd("set_many", *args, **kwargs)

    def get_multi(self, *args: Any, **kwargs: Any) -> Any:
        """set_multi is an alias for set_many"""
        return self._traced_cmd("get_many", *args, **kwargs)

    def _traced_cmd(self, command: str, *args: Any, **kwargs: Any) -> Any:
        return self._trace_function_as_command(
            lambda *_args, **_kwargs: getattr(self.__wrapped__, command)(*_args, **_kwargs), command, *args, **kwargs
        )


class WrappedHashClient(_WrapperBase):
    """Wrapper that traces HashClient commands

    This wrapper proxies its command invocations to the underlying HashClient instance.
    When the use_pooling setting is in use, this wrapper starts a span before
    doing the proxy call.

    This is necessary because the use_pooling setting causes Client instances to be
    created and destroyed dynamically in a manner that isn't affected by the
    patch() function.
    """

    def _ensure_traced(self, cmd: str, key: Any, default_val: Any, *args: Any, **kwargs: Any) -> Any:
        """
        PooledClient creates Client instances dynamically on request, which means
        those Client instances aren't affected by the wrappers applied in patch().
        We handle this case here by calling trace() before running the command,
        specifically when the client that will be used for the command is a
        PooledClient.

        To avoid double-tracing when the key's client is not a PooledClient, we
        don't create a span and instead rely on patch(). In this case the
        underlying Client instance is long-lived and has been patched already.
        """
        client_for_key = self._get_client(key)
        if isinstance(client_for_key, PooledClient):
            return self._traced_cmd(cmd, client_for_key, key, default_val, *args, **kwargs)
        else:
            return getattr(self.__wrapped__, cmd)(key, *args, **kwargs)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(_HashClient, *args, **kwargs)

    def set(self, key: Any, *args: Any, **kwargs: Any) -> Any:
        return self._ensure_traced("set", key, False, *args, **kwargs)

    def add(self, key: Any, *args: Any, **kwargs: Any) -> Any:
        return self._ensure_traced("add", key, False, *args, **kwargs)

    def replace(self, key: Any, *args: Any, **kwargs: Any) -> Any:
        return self._ensure_traced("replace", key, False, *args, **kwargs)

    def append(self, key: Any, *args: Any, **kwargs: Any) -> Any:
        return self._ensure_traced("append", key, False, *args, **kwargs)

    def prepend(self, key: Any, *args: Any, **kwargs: Any) -> Any:
        return self._ensure_traced("prepend", key, False, *args, **kwargs)

    def cas(self, key: Any, *args: Any, **kwargs: Any) -> Any:
        return self._ensure_traced("cas", key, False, *args, **kwargs)

    def get(self, key: Any, *args: Any, **kwargs: Any) -> Any:
        return self._ensure_traced("get", key, None, *args, **kwargs)

    def gets(self, key: Any, *args: Any, **kwargs: Any) -> Any:
        return self._ensure_traced("gets", key, None, *args, **kwargs)

    def delete(self, key: Any, *args: Any, **kwargs: Any) -> Any:
        return self._ensure_traced("delete", key, False, *args, **kwargs)

    def incr(self, key: Any, *args: Any, **kwargs: Any) -> Any:
        return self._ensure_traced("incr", key, False, *args, **kwargs)

    def decr(self, key: Any, *args: Any, **kwargs: Any) -> Any:
        return self._ensure_traced("decr", key, False, *args, **kwargs)

    def touch(self, key: Any, *args: Any, **kwargs: Any) -> Any:
        return self._ensure_traced("touch", key, False, *args, **kwargs)

    def _traced_cmd(
        self, command: str, client: Optional[PooledClient], key: Any, default_val: Any, *args: Any, **kwargs: Any
    ) -> Any:
        # NB this function mimics the logic of HashClient._run_cmd, tracing the call to _safely_run_func
        if client is None:
            return default_val

        command_args = list(args)
        command_args.insert(0, key)

        return self._trace_function_as_command(
            lambda *_args, **_kwargs: self._safely_run_func(
                client, getattr(client, command), default_val, *_args, **_kwargs
            ),
            command,
            *command_args,
            **kwargs,
        )


_HashClient.client_class = WrappedClient


def _get_address_tags(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Attempt to get host and port from args passed to Client initializer."""
    tags = {}
    try:
        if len(args):
            host, port = args[0]
            tags[net.TARGET_HOST] = host
            tags[net.TARGET_PORT] = port
            tags[net.SERVER_ADDRESS] = host
    except Exception:
        log.debug("Error collecting client address tags")

    return tags


def _get_query_string(args: tuple[Any, ...]) -> str:
    """Return the query values given the arguments to a pymemcache command.

    If there are multiple query values, they are joined together
    space-separated.
    """
    keys = ""

    # shortcut if no args
    if not args:
        return keys

    # pull out the first arg which will contain any key
    arg = args[0]

    # if we get a dict, convert to list of keys
    if type(arg) is dict:
        arg = list(arg)

    if type(arg) is str:
        keys = arg
    elif type(arg) is bytes:
        keys = arg.decode()
    elif type(arg) is list and len(arg):
        if type(arg[0]) is str:
            keys = " ".join(arg)
        elif type(arg[0]) is bytes:
            keys = b" ".join(arg).decode()

    return keys


def _trace(func: Callable[..., Any], method_name: str, tags: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
    """Run and trace the given command.

    Any pymemcache exception is caught and span error information is
    set. The exception is then reraised for the application to handle
    appropriately.

    Relevant tags are set in the span.
    """
    with tracer.trace(
        schematize_cache_operation(memcachedx.CMD, cache_provider="memcached"),
        resource=method_name,
        span_type=SpanTypes.CACHE,
    ) as span:
        service = trace_utils.ext_service(None, config.pymemcache)
        set_service_and_source(span, service, config.pymemcache)
        span._set_attribute(COMPONENT, config.pymemcache.integration_name)
        span._set_attribute(db.SYSTEM, memcachedx.DBMS_NAME)

        # set span.kind to the type of operation being performed
        span._set_attribute(SPAN_KIND, SpanKind.CLIENT)

        span._set_attribute(_SPAN_MEASURED_KEY, 1)

        # try to set relevant tags, catch any exceptions so we don't mess
        # with the application
        try:
            span.set_tags(tags)
            if config.pymemcache.command_enabled:
                vals = _get_query_string(args)
                query = "{}{}{}".format(method_name, " " if vals else "", vals)
                span._set_attribute(memcachedx.QUERY, query)
        except Exception:
            log.debug("Error setting relevant pymemcache tags")

        try:
            result = func(*args, **kwargs)

            if method_name == "get_many" or method_name == "gets_many":
                # gets_many returns a map of key -> (value, cas), else an empty dict if no matches
                # get many returns a map with values, else an empty map if no matches
                span._set_attribute(
                    db.ROWCOUNT, sum(1 for doc in result if doc) if result and isinstance(result, Iterable) else 0
                )
            elif method_name == "get":
                # get returns key or None
                span._set_attribute(db.ROWCOUNT, 1 if result else 0)
            elif method_name == "gets":
                # gets returns a tuple of (None, None) if key not found, else tuple of (key, index)
                span._set_attribute(db.ROWCOUNT, 1 if result[0] else 0)
            return result
        except (
            MemcacheClientError,
            MemcacheServerError,
            MemcacheUnknownCommandError,
            MemcacheUnknownError,
            MemcacheIllegalInputError,
        ) as exc:
            span.set_exc_info(type(exc), exc, exc.__traceback__)
            raise
