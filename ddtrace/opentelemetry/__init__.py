"""
OpenTelemetry API
=================

The ``dd-trace-py`` library provides an implementation of the
`OpenTelemetry API <https://opentelemetry-python.readthedocs.io/en/latest/api/index.html>`_
for distributed tracing, metrics, and logs.

**Note:** Datadog-specific configurations take precedence over OpenTelemetry settings.
By default, telemetry data is routed to a Datadog Agent.
The minimum supported Datadog Agent version is ``v7.33.0`` (but recommended to use ``>=7.66`` for best performance).

**Note:** OpenTelemetry support is lazily loaded when the ``opentelemetry`` package is first imported. Ensure
``import opentelemetry...`` or ``from opentelemetry....`` is present in your code.


Tracing
-------

``dd-trace-py`` supports OpenTelemetry tracing by mapping OpenTelemetry spans to Datadog spans.
The ``TracerProvider`` sends Datadog-formatted payloads and is compatible only with the Datadog Agent
(it does not emit OTLP).

Enable OpenTelemetry tracing support by setting ``DD_TRACE_OTEL_ENABLED=true`` and using ``ddtrace.auto``
or ``ddtrace-run``. Manual configuration is also supported through ``ddtrace.opentelemetry.TracerProvider``.

For supported configurations, see `OpenTelemetry Tracing Configuration <https://docs.datadoghq.com/tracing/trace_collection/library_config/>`_.

Consistent sampling in mixed environments
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

When W3C Trace Context propagation is enabled, ``dd-trace-py`` preserves OpenTelemetry's
consistent probability sampling fields and emits them when Datadog makes a probability-based
sampling decision. This allows downstream OpenTelemetry services to follow the same decision
and derive the effective sampling probability for accurate count estimates.

An inherited sampling decision remains authoritative. If an application or security product
overrides the decision, or if the Datadog rate limiter drops the trace, ``dd-trace-py`` removes
the probability threshold because the resulting decision no longer represents probability
sampling. Inherited trace randomness is preserved across these overrides.

Usage example::

    import os
    os.environ["DD_TRACE_OTEL_ENABLED"] = "true"

    import ddtrace.auto

    from opentelemetry import trace

    # Use tracing
    tracer = trace.get_tracer(__name__)
    with tracer.start_as_current_span("operation") as span:
        span.set_attribute("key", "value")
        # Your code here

OpenTelemetry HTTP semantics
^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Setting ``DD_TRACE_OTEL_SEMANTICS_ENABLED=true`` makes HTTP spans follow the OpenTelemetry HTTP
semantic conventions:

- Request methods are normalized (for example, ``get`` becomes ``GET`` and unknown methods become
  ``_OTHER``), and the original value is kept in ``http.request.method_original``.
- Client and server spans record URL, address, port, and status attributes. URL credentials are
  redacted, captured query values are obfuscated, and ports and status codes stay numeric.
- Server spans record ``url.scheme``, ``url.path``, and ``url.query`` instead of a full URL. When
  client IP collection is enabled (``DD_TRACE_CLIENT_IP_ENABLED`` or AppSec), the caller is reported
  in ``client.address`` and ``network.peer.address``.
- Client spans treat status codes of 400 and above as errors unless
  ``DD_TRACE_HTTP_CLIENT_ERROR_STATUSES`` is set; server spans treat 500 and above as errors unless
  ``DD_TRACE_HTTP_SERVER_ERROR_STATUSES`` is set.
- Resource names are built from the method and route template, and a resource set by application
  code is never overwritten.
- Traces are exported over OTLP with native span events, span attribute schema ``v0`` is used, and
  automatic peer-service names are disabled. Conflicting schema and peer-service settings are
  overridden and reported through logs and telemetry.


Execution context semantics
^^^^^^^^^^^^^^^^^^^^^^^^^^^

With ``DD_TRACE_OTEL_SEMANTICS_ENABLED=true``, the tracing bridge stores the complete
OpenTelemetry Context. Attaching and detaching a Context restores execution values,
baggage, and the previous active span. An empty Context masks an active span, and
baggage can be carried without a span.

Creating a span does not activate it. Ending an OpenTelemetry span does not leave
its scope: the ended span remains current until detach and can still parent later
work. Native child spans share the active OpenTelemetry trace and restore its scope
when they finish.

This context model uses the default Datadog context provider. Custom providers keep
their own lifecycle behavior. OpenTelemetry baggage updates are scoped snapshots;
direct mutations through native baggage APIs are not reconciled into an already
attached OpenTelemetry Context. Configure the setting before initializing the bridge.
When the setting is unset or false, the existing context behavior is retained.

These rules follow the `OpenTelemetry Context specification
<https://github.com/open-telemetry/opentelemetry-specification/blob/v1.63.0/specification/context/README.md>`_
and the separation of span lifetime and activation in the `OpenTelemetry Trace API
<https://github.com/open-telemetry/opentelemetry-specification/blob/v1.63.0/specification/trace/api.md#end>`_.
They are a starting point for alignment; integration coverage and lifecycle exceptions
must be evaluated separately.

HTTP execution scopes
^^^^^^^^^^^^^^^^^^^^^

With the same setting enabled, ASGI HTTP requests, WSGI requests, and immediately
completed shared web-framework events save the caller before header extraction.
A fresh request uses a valid extracted parent, or starts a new root when headers
are absent, invalid, or extraction is disabled. This ingress precedence rule is a
Datadog instrumentation policy; the OpenTelemetry Context API alone does not
prescribe a universal server-parent selection algorithm.

Nested ASGI middleware and wrappers sharing the same request object retain the
server parent. Request cleanup restores the saved caller on success, exceptions,
and cancellation. For WSGI, returning the response iterable restores the caller;
each iteration or close activates the response span temporarily and restores the
consumer afterward. Response iteration retains the existing span completion owner.

HTTP clients using the shared HTTP subscriber restore the caller after the
instrumented operation. Propagation still injects the client span rather than its
parent. This scope rule does not redefine retries, redirects, or response-body
lifetimes. In HTTPX streaming mode, the existing client span ends when send returns;
reading the body later runs under the caller's context. The
`OpenTelemetry HTTP conventions
<https://github.com/open-telemetry/semantic-conventions/blob/v1.45.0/docs/http/http-spans.md#http-client-span-duration>`_
allow span completion after response headers without including the response body;
each integration must document its choice.

Deferred server events, including aiohttp and Sanic response callbacks, retain
their existing activation and completion behavior. Their callbacks can run in a
different execution context, where an entry token cannot restore the original
caller. Legacy server handlers outside ASGI and WSGI, such as Django, Pyramid, and
Tornado, also retain their existing behavior. Messaging, database operations, and
explicit thread or process handoffs are outside these HTTP scope changes.


Metrics
-------

``dd-trace-py`` supports OpenTelemetry metrics. Metrics are emitted in OTLP format and can be routed
to any OTLP-compatible receiver (Datadog Agent, OpenTelemetry Collector, or directly to the Datadog intake).

Enable metrics support by setting ``DD_METRICS_OTEL_ENABLED=true`` and using ``ddtrace.auto`` or ``ddtrace-run``.
``ddtrace`` automatically configures the appropriate providers and exporters.

You must install an OTLP exporter (minimum supported version: ``v1.15.0``)::

    pip install opentelemetry-exporter-otlp>=1.15.0

For supported configurations, see `OpenTelemetry Metrics Configuration <https://docs.datadoghq.com/tracing/trace_collection/library_config/>`_.

Usage example::

    import os
    os.environ["DD_METRICS_OTEL_ENABLED"] = "true"
    import ddtrace.auto

    from opentelemetry import metrics

    # ddtrace automatically configures the MeterProvider
    meter = metrics.get_meter(__name__)
    counter = meter.create_counter("requests_total")
    counter.add(1, {"method": "GET"})

Runtime metrics
^^^^^^^^^^^^^^^

When runtime metrics are also enabled with ``DD_RUNTIME_METRICS_ENABLED=true``, they are exported over OTLP instead of
DogStatsD, under their OpenTelemetry semantic convention names:

- ``cpython.gc.collections``, ``cpython.gc.collected_objects`` and ``cpython.gc.uncollectable_objects``
- ``process.runtime.cpython.gc_count``
- ``process.cpu.time`` and ``process.cpu.utilization``
- ``process.context_switches``
- ``process.memory.usage`` and ``process.thread.count``

Every runtime metric has the ``datadog.runtime_id`` attribute, so that each process, including forked ones, has its own
series. The ``runtime.python.gc.pause.*`` metrics have no OpenTelemetry equivalent and are not exported over OTLP.

Like the meter provider, the runtime metrics are set up once the application imports ``opentelemetry``: a process
that never imports it does not report runtime metrics. They are still sent to DogStatsD, with a warning, when:

- ``ddtrace-run`` or ``ddtrace.auto`` is not used, as nothing then sets up the meter provider;
- ``opentelemetry-api`` or ``opentelemetry-sdk`` older than 1.16.0, or an OTLP exporter older than 1.15.0, is installed.


Logs
----

``dd-trace-py`` supports OpenTelemetry logs. Logs are emitted in OTLP format and can be routed
to any OTLP-compatible receiver (Datadog Agent, OpenTelemetry Collector, or directly to the Datadog intake).

Enable logs support by setting ``DD_LOGS_OTEL_ENABLED=true`` and using ``ddtrace.auto`` or ``ddtrace-run``.
``ddtrace`` automatically configures the appropriate providers and exporters.

You must install an OTLP exporter (minimum supported version: ``v1.15.0``)::

    pip install opentelemetry-exporter-otlp>=1.15.0

For supported configurations, see `OpenTelemetry Logs Configuration <https://docs.datadoghq.com/tracing/trace_collection/library_config/>`_.

Usage example::

    import os
    import logging
    os.environ["DD_LOGS_OTEL_ENABLED"] = "true"
    os.environ["DD_TRACE_OTEL_ENABLED"] = "true"
    import ddtrace.auto

    from opentelemetry import trace
    tracer = trace.get_tracer(__name__)

    # Logs within a trace context are automatically correlated
    with tracer.start_as_current_span("user_operation") as span:
        span.set_attribute("user.id", "12345")
        logging.info("User operation started", extra={"operation": "login"})
        # Your business logic here
        logging.info("User operation completed", extra={"status": "success"})


Supported Configuration
-----------------------

The Datadog SDK supports many of the configurations available in the OpenTelemetry SDK.
The following environment variables are supported:

- ``DD_{LOGS,TRACE,METRICS}_OTEL_ENABLED``
  Enable OpenTelemetry logs, metrics, or traces (default: ``false``).
  These features are off by default, allowing Datadog to track adoption by customer or service when the configuration is set to ``true``.

- ``OTEL_{METRICS,LOGS}_EXPORTER``
  This value defaults to ``otlp``. We can gauge the prevalence of other exporters by observing other values, such as ``prometheus``, ``console``, or ``none``.

- ``OTEL_TRACES_EXPORTER``
  Set this to ``otlp`` to export traces using OTLP instead of the Datadog Agent protocol.

- Exporter lists in ``OTEL_{TRACES,METRICS,LOGS}_EXPORTER``
  ddtrace does not export a signal to several exporters at once, but a comma-separated list falls
  back gracefully to its supported entry: ``otlp`` anywhere in the list selects OTLP export;
  otherwise ``none`` disables the signal. Unsupported entries are ignored with a warning. An empty
  value, or a list without ``otlp`` or ``none``, behaves like an unset one.

- ``OTEL_SDK_DISABLED``
  Set this to ``true`` to disable tracing, including OTLP trace export, and OpenTelemetry metrics and logs support
  (default: ``false``). ``DD_TRACE_ENABLED`` takes precedence over this setting for tracing, while this setting
  takes precedence over ``DD_METRICS_OTEL_ENABLED`` and ``DD_LOGS_OTEL_ENABLED``.

- ``OTEL_METRIC_EXPORT_INTERVAL``
  Interval (in milliseconds) between metric exports.

- ``OTEL_METRIC_EXPORT_TIMEOUT``
  Timeout (in milliseconds) for metric export requests.

- ``OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE``
  For the best Datadog experience, we encourage customers to use **delta temporality** for monotonic sums, histograms, and exponential histograms.
  The default value in the Datadog SDKs is ``delta``, which differs from the OpenTelemetry specified default of ``cumulative``.
  Tracking this configuration helps understand how many customers prefer Cumulative Temporality and why.

- ``OTEL_EXPORTER_OTLP_{METRICS,LOGS}_ENDPOINT``
  Defines the target endpoint for the corresponding OTLP signal. The default is
  ``http://<agent_hostname>:4318/v1/metrics`` or ``http://<agent_hostname>:4318/v1/logs``
  for HTTP, and ``http://<agent_hostname>:4317`` for gRPC.

- ``OTEL_EXPORTER_OTLP_TRACES_ENDPOINT``
  Defines the target endpoint for OTLP traces. The default is ``http://<agent_hostname>:4317``
  for gRPC and ``http://<agent_hostname>:4318/v1/traces`` for HTTP.
  On Unix, all trace protocols also accept ``unix:///absolute/path/to/socket``. Use a literal absolute
  socket path without a host, query, or fragment. This syntax also applies to the global
  ``OTEL_EXPORTER_OTLP_ENDPOINT``. The socket path is used as-is; HTTP signal routes
  are selected automatically.

- ``OTEL_EXPORTER_OTLP_{METRICS,LOGS,TRACES}_HEADERS``
  Optional comma-separated key-value pairs for OTLP export (default: empty).

- ``OTEL_EXPORTER_OTLP_{METRICS,LOGS,TRACES}_TIMEOUT``
  Request timeout in milliseconds for OTLP export (default: ``10000``).

- ``OTEL_EXPORTER_OTLP_{METRICS,LOGS,TRACES}_PROTOCOL``
  OTLP protocol used for export. All signals default to ``http/protobuf``. Metrics and logs also
  support ``grpc``; traces also support ``grpc`` and ``http/json``. Signal-specific protocol
  configuration takes precedence over the global ``OTEL_EXPORTER_OTLP_PROTOCOL`` setting. Set
  ``OTEL_EXPORTER_OTLP_PROTOCOL=grpc`` to use a gRPC collector. gRPC
  trace export accepts ``http://`` endpoints and Unix socket endpoints on Unix;
  ``https://`` is not supported.
  Protocol values are case-insensitive. Invalid or unsupported values for metrics and logs
  produce a warning and fall back to ``http/protobuf``.

- ``OTEL_EXPORTER_OTLP_{METRICS,LOGS}_COMPRESSION``
  Compression used for OTLP metrics and logs. Signal-specific configuration takes precedence
  over the global ``OTEL_EXPORTER_OTLP_COMPRESSION`` setting. Supported values include ``none``
  (default) and ``gzip``; HTTP exporters also support ``deflate``. Invalid or unsupported values
  produce a warning and disable compression for the corresponding signal. Each setting
  uses fleet configuration first, then environment variables, then local configuration.

OTLP signals can be routed to any compatible receiver. See `Send OpenTelemetry Data to Datadog <https://docs.datadoghq.com/opentelemetry/setup/>`_ for more details.

To check the settings in effect, read the ``DATADOG TRACER CONFIGURATION`` startup log, which
``DD_TRACE_STARTUP_LOGS`` enables by default: it reports the value the SDK resolved for each setting above,
keyed by its environment variable. ``OTEL_EXPORTER_OTLP_{METRICS,LOGS}_TIMEOUT`` are the exceptions, as the
OpenTelemetry SDK exporters read them directly.


Trace Mapping
-------------

OpenTelemetry spans are mapped to Datadog spans. This mapping is described by the following table, using the protocol buffer field names used in `OpenTelemetry <https://github.com/open-telemetry/opentelemetry-proto/blob/724e427879e3d2bae2edc0218fff06e37b9eb46e/opentelemetry/proto/trace/v1/trace.proto#L80>`_ and `Datadog <https://github.com/DataDog/datadog-agent/blob/dc4958d9bf9f0e286a0854569012a3bd3e33e968/pkg/proto/datadog/trace/span.proto#L7>`_.


.. list-table::
    :header-rows: 1
    :widths: 30, 30, 40

    * - OpenTelemetry
      - Datadog
      - Description
    * - ``trace_id``
      - ``traceID``
      -
    * - ``span_id``
      - ``spanID``
      -
    * - ``trace_state``
      - ``meta["tracestate"]``
      - Datadog-specific data is stored in the trace state using the ``dd=`` prefix
    * - ``parent_span_id``
      - ``parentID``
      -
    * - ``name``
      - ``resource``
      -
    * - ``kind``
      - ``meta["span.kind"]``
      -
    * - ``start_time_unix_nano``
      - ``start``
      -
    * - ``end_time_unix_nano``
      - ``duration``
      - Derived from the start and end times
    * - ``attributes[<key>]``
      - ``meta[<key>]``
      - Each OpenTelemetry attribute is stored as a Datadog tag (``meta``)
    * - ``links[]``
      - ``meta["_dd.span_links"]``
      -
    * - ``status``
      - ``error``
      - Derived from span status
    * - ``events[]``
      - ``meta["events"]``
      - If the v0.4 API is used, span events are stored as ``Span.span_events``

"""  # noqa: E501

from ddtrace.internal.opentelemetry.trace import TracerProvider


__all__ = [
    "TracerProvider",
]
