"""
The pika integration traces RabbitMQ messaging performed with ``pika``, for
``BlockingConnection``, the thread-safe ``Connection`` (pika 1.5.0 and later), and the
asynchronous connection adapters.

The integration is enabled automatically when using
:ref:`ddtrace-run <ddtracerun>` or :ref:`import ddtrace.auto <ddtraceauto>`.

It can also be enabled manually::

    from ddtrace import patch

    patch(pika=True)

Configuration
~~~~~~~~~~~~~

Use the following environment variables to configure the integration:

``DD_TRACE_PIKA_ENABLED``
   Whether to automatically patch ``pika``. Defaults to ``True``.

``DD_PIKA_SERVICE``
   The service name for ``pika`` spans. By default, spans inherit the
   service name of the application.

``DD_PIKA_DISTRIBUTED_TRACING``
   Whether to inject and extract trace context in message headers. Defaults
   to ``False``. Enable it to connect producer and consumer traces. The
   ``kombu`` integration propagates RabbitMQ trace context by default; the
   ``aio_pika`` integration needs ``DD_AIO_PIKA_DISTRIBUTED_TRACING=true``.

Data Streams Monitoring checkpoints are recorded when ``DD_DATA_STREAMS_ENABLED``
is ``true``, independently of ``DD_PIKA_DISTRIBUTED_TRACING``.
"""
