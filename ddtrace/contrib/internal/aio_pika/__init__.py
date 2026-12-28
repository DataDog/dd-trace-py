"""
The aio-pika integration traces RabbitMQ messaging performed with ``aio_pika``.

The integration is enabled automatically when using
:ref:`ddtrace-run <ddtracerun>` or :ref:`import ddtrace.auto <ddtraceauto>`.

It can also be enabled manually::

    from ddtrace import patch

    patch(aio_pika=True)

Configuration
~~~~~~~~~~~~~

Use the following environment variables to configure the integration:

``DD_TRACE_AIO_PIKA_ENABLED``
   Whether to automatically patch ``aio_pika``. Defaults to ``True``.

``DD_AIO_PIKA_SERVICE``
   The service name for ``aio-pika`` spans. By default, spans inherit the
   service name of the application.

``DD_AIO_PIKA_DISTRIBUTED_TRACING``
   Whether to inject and extract trace context in message headers. Defaults
   to ``False``.
"""
