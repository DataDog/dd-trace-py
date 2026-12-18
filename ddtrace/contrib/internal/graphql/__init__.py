"""
This integration instruments ``graphql-core`` queries.

Enabling
~~~~~~~~

The graphql integration is enabled automatically when using
:ref:`ddtrace-run<ddtracerun>` or :ref:`import ddtrace.auto<ddtraceauto>`.

Or use :func:`patch() <ddtrace.patch>` to manually enable the integration::

    from ddtrace import patch
    patch(graphql=True)
    import graphql
    ...

Configuration
~~~~~~~~~~~~~

.. py:data:: ddtrace.config.graphql["service"]

   The service name reported by default for graphql instances.

   This option can also be set with the ``DD_SERVICE`` environment
   variable.

   Default: ``"graphql"``

.. py:data:: ddtrace.config.graphql["resolvers_enabled"]

   To enable ``graphql.resolve`` spans set ``DD_TRACE_GRAPHQL_RESOLVERS_ENABLED`` to True

   Default: ``False``

   Enabling instrumentation for resolvers will produce a ``graphql.resolve`` span for every graphql field.
   For complex graphql queries this could produce large traces.

.. py:data:: ddtrace.config.graphql["_error_extensions"]

   Enable setting user-provided error extensions on span events for graphql errors.

   Default: ``None``

.. py:data:: ddtrace.config.graphql["source_enabled"]

   Whether to record the query text in the ``graphql.source`` tag and use it as the
   resource name of ``graphql.execute`` and ``graphql.request`` spans. The query text
   holds any value written inline in the query.

   When set to ``False`` with ``DD_TRACE_GRAPHQL_SOURCE_ENABLED``, no span gets the
   ``graphql.source`` tag, and the ``graphql.execute`` resource is the operation type and
   name (for example ``query GetUser``). A ``graphql.request`` span takes the same
   resource once its operation is executed, and otherwise keeps its span name. GraphQL
   error messages and stack traces still quote the lines of the query around an error;
   set ``DD_TRACE_GRAPHQL_ERROR_MESSAGES_ENABLED`` to ``False`` as well to keep all query
   text off spans.

   Default: ``True``

.. py:data:: ddtrace.config.graphql["error_messages_enabled"]

   Whether to record the messages and stack traces of GraphQL errors and resolver
   exceptions. graphql-core writes a rejected input value into some of its parse,
   validation and variable coercion messages, and quotes the lines of the query around
   the error.

   When set to ``False`` with ``DD_TRACE_GRAPHQL_ERROR_MESSAGES_ENABLED``, errored spans
   keep the error type, and each ``dd.graphql.query.error`` span event keeps its type,
   locations, path and configured extensions, but no span records an error message or
   stack trace. This includes ``graphql.resolve`` spans when resolvers are traced, and
   exceptions that propagate out of a span, such as those that derive only from
   ``BaseException``. The integration then sends none of these errors to Exception Replay
   or Error Tracking, which receive the exception with its message.

   Handled-error reporting (``DD_ERROR_TRACKING_HANDLED_ERRORS``) does not follow this
   option: when it covers third-party packages, it reports the exceptions graphql-core
   handles, such as syntax and variable coercion errors, with their messages.

   Default: ``True``
"""
