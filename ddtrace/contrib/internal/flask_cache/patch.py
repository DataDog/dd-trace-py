"""
Datadog trace code for flask_cache
"""

from __future__ import annotations

import logging
import typing

from ddtrace import config
from ddtrace.constants import _SPAN_MEASURED_KEY
from ddtrace.contrib.internal.trace_utils import set_service_and_source
from ddtrace.ext import SpanTypes
from ddtrace.ext import db
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.schema import schematize_cache_operation
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.utils.deprecations import DDTraceDeprecationWarning
from ddtrace.internal.utils.deprecations import deprecate
from ddtrace.trace import tracer as ddtracer

from .utils import _extract_client
from .utils import _extract_conn_tags
from .utils import _resource_from_cache_prefix


if typing.TYPE_CHECKING:  # pragma: no cover
    from ddtrace.trace import Span


log = logging.Logger(__name__)

DEFAULT_SERVICE = config.service or schematize_service_name("flask-cache")

# standard tags
COMMAND_KEY = "flask_cache.key"
CACHE_BACKEND = "flask_cache.backend"
CONTACT_POINTS = "flask_cache.contact_points"


def get_version() -> str:
    try:
        import flask_caching

        return getattr(flask_caching, "__version__", "")
    except ImportError:
        return ""


def _supported_versions() -> dict[str, str]:
    return {"flask_cache": ">=0.13"}


def get_traced_cache(
    tracer: object | None = None,
    service: str | None = DEFAULT_SERVICE,
    meta: dict[str, str] | None = None,
    cache_cls: typing.Any = None,
) -> type[typing.Any]:
    """
    Return a traced Cache object that behaves exactly as ``cache_cls``.

    ``cache_cls`` defaults to ``flask.ext.cache.Cache`` if Flask-Cache is installed
    or ``flask_caching.Cache`` if flask-caching is installed.
    """
    if tracer is not None:
        deprecate(
            "The tracer parameter is deprecated",
            message="The global tracer will be used instead.",
            category=DDTraceDeprecationWarning,
            removal_version="5.0.0",
        )

    if cache_cls is None:
        # for compatibility reason, first check if flask_cache is present
        try:
            from flask.ext.cache import Cache

            cache_cls = Cache
        except ImportError:
            # use flask_caching if flask_cache is not present
            from flask_caching import Cache

            cache_cls = Cache

    # The caller selects the base class dynamically (Flask-Cache or Flask-Caching).
    class TracedCache(cache_cls):  # type: ignore[misc]
        """
        Traced cache backend that monitors any operations done by flask_cache. Observed actions are:
        * get, set, add, delete, clear
        * all ``many_`` operations
        """

        _datadog_service = service
        _datadog_meta = meta

        def __trace(self, cmd: str) -> Span:
            """
            Start a tracing with default attributes and tags
            """
            # create a new span
            # ddtracer references `ddtrace.trace.tracer`, tracer parameter will be removed in a future release.
            s = ddtracer.trace(
                schematize_cache_operation(cmd, cache_provider="flask_cache"),
                span_type=SpanTypes.CACHE,
            )
            # The helper also accepts None for service inheritance; its annotation is narrower.
            set_service_and_source(s, typing.cast(str, self._datadog_service), config.flask_cache)

            s._set_attribute(COMPONENT, config.flask_cache.integration_name)

            s._set_attribute(_SPAN_MEASURED_KEY, 1)
            # set span tags
            cache_type = self.config.get("CACHE_TYPE")
            if cache_type is not None:
                s._set_attribute(CACHE_BACKEND, cache_type)
            if self._datadog_meta is not None:
                s.set_tags(self._datadog_meta)
            # add connection meta if there is one
            client = _extract_client(self.cache)
            if client is not None:
                try:
                    s.set_tags(_extract_conn_tags(client))
                except Exception:
                    log.debug("error parsing connection tags", exc_info=True)

            return s

        def get(self, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:
            """
            Track ``get`` operation
            """
            with self.__trace("flask_cache.cmd") as span:
                span.resource = _resource_from_cache_prefix("GET", self.config)
                if len(args) > 0:
                    span._set_attribute(COMMAND_KEY, args[0])
                result = super().get(*args, **kwargs)
                span._set_attribute(db.ROWCOUNT, 1 if result else 0)
                return result

        def set(self, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:
            """
            Track ``set`` operation
            """
            with self.__trace("flask_cache.cmd") as span:
                span.resource = _resource_from_cache_prefix("SET", self.config)
                if len(args) > 0:
                    span._set_attribute(COMMAND_KEY, args[0])
                return super().set(*args, **kwargs)

        def add(self, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:
            """
            Track ``add`` operation
            """
            with self.__trace("flask_cache.cmd") as span:
                span.resource = _resource_from_cache_prefix("ADD", self.config)
                if len(args) > 0:
                    span._set_attribute(COMMAND_KEY, args[0])
                return super().add(*args, **kwargs)

        def delete(self, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:
            """
            Track ``delete`` operation
            """
            with self.__trace("flask_cache.cmd") as span:
                span.resource = _resource_from_cache_prefix("DELETE", self.config)
                if len(args) > 0:
                    span._set_attribute(COMMAND_KEY, args[0])
                return super().delete(*args, **kwargs)

        def delete_many(self, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:
            """
            Track ``delete_many`` operation
            """
            with self.__trace("flask_cache.cmd") as span:
                span.resource = _resource_from_cache_prefix("DELETE_MANY", self.config)
                span.set_tag(COMMAND_KEY, list(args))  # type: ignore[arg-type]  # set_tag accepts stringable values.
                return super().delete_many(*args, **kwargs)

        def clear(self, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:
            """
            Track ``clear`` operation
            """
            with self.__trace("flask_cache.cmd") as span:
                span.resource = _resource_from_cache_prefix("CLEAR", self.config)
                return super().clear(*args, **kwargs)

        def get_many(self, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:
            """
            Track ``get_many`` operation
            """
            with self.__trace("flask_cache.cmd") as span:
                span.resource = _resource_from_cache_prefix("GET_MANY", self.config)
                span.set_tag(COMMAND_KEY, list(args))  # type: ignore[arg-type]  # set_tag accepts stringable values.
                result = super().get_many(*args, **kwargs)
                # get many returns a list, with either the key value or None if it doesn't exist
                span._set_attribute(db.ROWCOUNT, sum(1 for val in result if val))
                return result

        def set_many(self, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:
            """
            Track ``set_many`` operation
            """
            with self.__trace("flask_cache.cmd") as span:
                span.resource = _resource_from_cache_prefix("SET_MANY", self.config)
                if len(args) > 0:
                    span.set_tag(COMMAND_KEY, list(args[0].keys()))  # type: ignore[arg-type]  # Stringable keys.
                return super().set_many(*args, **kwargs)

    return TracedCache
