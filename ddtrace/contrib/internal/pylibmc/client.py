from collections.abc import Generator
from collections.abc import Iterable
from contextlib import AbstractContextManager
from contextlib import contextmanager
import random
from typing import Any
from typing import Optional
from typing import cast

import pylibmc
from wrapt import ObjectProxy

# project
from ddtrace import config
from ddtrace.constants import _SPAN_MEASURED_KEY
from ddtrace.constants import SPAN_KIND
from ddtrace.contrib.internal.pylibmc.addrs import parse_addresses
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.contrib.internal.trace_utils import set_service_and_source
from ddtrace.ext import SpanKind
from ddtrace.ext import SpanTypes
from ddtrace.ext import db
from ddtrace.ext import memcached
from ddtrace.ext import net
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.logger import get_logger
from ddtrace.internal.schema import schematize_cache_operation
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.utils.deprecations import DDTraceDeprecationWarning
from ddtrace.internal.utils.deprecations import deprecate
from ddtrace.trace import Span
from ddtrace.trace import Tracer
from ddtrace.trace import tracer


# Original Client class
_Client = pylibmc.Client


log = get_logger(__name__)


class TracedClient(ObjectProxy):
    """TracedClient is a proxy for a pylibmc.Client that times its network operations."""

    def __init__(
        self,
        client: Any = None,
        service: Optional[str] = None,
        tracer: Optional[Tracer] = None,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        """Create a traced client that wraps the given memcached client."""
        # The client instance/service/tracer attributes are kept for compatibility
        # with the old interface: TracedClient(client=pylibmc.Client(['localhost:11211']))
        # TODO(Benjamin): Remove these in favor of patching.
        if not isinstance(client, _Client):
            # We are in the patched situation, just pass down all arguments to the pylibmc.Client
            # Note that, in that case, client isn't a real client (just the first argument)
            client = _Client(kwargs.get("servers", client), **{k: v for k, v in kwargs.items() if k != "servers"})
        else:
            deprecate(
                "TracedClient instantiation is deprecated",
                message="Use ddtrace.patch(pylibmc=True) or ddtrace.patch_all() instead.",
                removal_version="5.0.0",
                category=DDTraceDeprecationWarning,
            )

        super().__init__(client)
        self._configure_client(client, service)

    @classmethod
    def _from_client(cls, client: Any, service: Optional[str] = None) -> "TracedClient":
        traced_client = cls.__new__(cls)
        ObjectProxy.__init__(traced_client, client)
        traced_client._configure_client(client, service)
        return traced_client

    def _configure_client(self, client: Any, service: Optional[str]) -> None:
        # for API compatibility, callers can still override the service.
        # When no override is provided, use the integration default service so
        # v0 keeps the integration service while v1 follows DD_SERVICE.
        self._service = (
            service
            if service is not None
            # TODO: this should be simplified once TracedClient export is removed
            else cast(str, getattr(config.pylibmc, "_default_service", schematize_service_name(memcached.SERVICE)))
        )

        # attempt to collect the pool of urls this client talks to
        try:
            self._addresses = parse_addresses(client.addresses)
        except Exception:
            log.debug("error setting addresses", exc_info=True)

    def clone(self, *args: Any, **kwargs: Any) -> "TracedClient":
        # rewrap new connections.
        cloned = self.__wrapped__.clone(*args, **kwargs)
        return self._from_client(cloned, service=self._service)

    def add(self, *args: Any, **kwargs: Any) -> Any:
        return self._trace_cmd("add", *args, **kwargs)

    def get(self, *args: Any, **kwargs: Any) -> Any:
        return self._trace_cmd("get", *args, **kwargs)

    def set(self, *args: Any, **kwargs: Any) -> Any:
        return self._trace_cmd("set", *args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> Any:
        return self._trace_cmd("delete", *args, **kwargs)

    def gets(self, *args: Any, **kwargs: Any) -> Any:
        return self._trace_cmd("gets", *args, **kwargs)

    def touch(self, *args: Any, **kwargs: Any) -> Any:
        return self._trace_cmd("touch", *args, **kwargs)

    def cas(self, *args: Any, **kwargs: Any) -> Any:
        return self._trace_cmd("cas", *args, **kwargs)

    def incr(self, *args: Any, **kwargs: Any) -> Any:
        return self._trace_cmd("incr", *args, **kwargs)

    def decr(self, *args: Any, **kwargs: Any) -> Any:
        return self._trace_cmd("decr", *args, **kwargs)

    def append(self, *args: Any, **kwargs: Any) -> Any:
        return self._trace_cmd("append", *args, **kwargs)

    def prepend(self, *args: Any, **kwargs: Any) -> Any:
        return self._trace_cmd("prepend", *args, **kwargs)

    def get_multi(self, *args: Any, **kwargs: Any) -> Any:
        return self._trace_multi_cmd("get_multi", *args, **kwargs)

    def set_multi(self, *args: Any, **kwargs: Any) -> Any:
        return self._trace_multi_cmd("set_multi", *args, **kwargs)

    def delete_multi(self, *args: Any, **kwargs: Any) -> Any:
        return self._trace_multi_cmd("delete_multi", *args, **kwargs)

    def _trace_cmd(self, method_name: str, *args: Any, **kwargs: Any) -> Any:
        """trace the execution of the method with the given name and will
        patch the first arg.
        """
        method = getattr(self.__wrapped__, method_name)
        with self._span(method_name) as span:
            result = method(*args, **kwargs)
            if span is None:
                return result

            if args:
                span._set_attribute(memcached.QUERY, "%s %s" % (method_name, args[0]))
            if method_name == "get":
                span._set_attribute(db.ROWCOUNT, 1 if result else 0)
            elif method_name == "gets":
                # returns a tuple object that may be (None, None)
                get_result = cast(tuple[Any, Any], result)
                span._set_attribute(
                    db.ROWCOUNT, 1 if isinstance(result, Iterable) and len(get_result) > 0 and get_result[0] else 0
                )
            return result

    def _trace_multi_cmd(self, method_name: str, *args: Any, **kwargs: Any) -> Any:
        """trace the execution of the multi command with the given name."""
        method = getattr(self.__wrapped__, method_name)
        with self._span(method_name) as span:
            result = method(*args, **kwargs)
            if span is None:
                return result

            pre = kwargs.get("key_prefix")
            if pre:
                span._set_attribute(memcached.QUERY, "%s %s" % (method_name, pre))

            if method_name == "get_multi":
                # returns mapping of key -> value if key exists, but does not include a missing key. Empty result = {}
                span._set_attribute(
                    db.ROWCOUNT, sum(1 for doc in result if doc) if result and isinstance(result, Iterable) else 0
                )
            return result

    @contextmanager
    def _no_span(self) -> Generator[None, None, None]:
        yield None

    def _span(self, cmd_name: str) -> AbstractContextManager[Optional[Span]]:
        """Return a span timing the given command."""
        # TODO: remove when moving to core API
        if not is_tracing_enabled():
            return self._no_span()

        span = tracer.trace(
            schematize_cache_operation("memcached.cmd", cache_provider="memcached"),
            resource=cmd_name,
            span_type=SpanTypes.CACHE,
        )
        set_service_and_source(span, self._service, config.pylibmc)

        span._set_attribute(COMPONENT, config.pylibmc.integration_name)
        span._set_attribute(db.SYSTEM, memcached.DBMS_NAME)

        # set span.kind to the type of operation being performed
        span._set_attribute(SPAN_KIND, SpanKind.CLIENT)

        span._set_attribute(_SPAN_MEASURED_KEY, 1)

        try:
            self._tag_span(span)
        except Exception:
            log.debug("error tagging span", exc_info=True)
        return span

    def _tag_span(self, span: Span) -> None:
        # FIXME[matt] the host selection is buried in c code. we can't tell what it's actually
        # using, so fallback to randomly choosing one. can we do better?
        if self._addresses:
            _, host, port, _ = random.choice(self._addresses)  # nosec
            span._set_attribute(net.TARGET_HOST, host)
            # set_tag accepts numeric port values at runtime.
            span.set_tag(net.TARGET_PORT, cast(Any, port))
            span._set_attribute(net.SERVER_ADDRESS, host)
