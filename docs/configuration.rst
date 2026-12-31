.. _Configuration:

===============
 Configuration
===============

`ddtrace` can be configured using environment variables.
Many :ref:`integrations` can also be configured using environment variables,
see specific integration documentation for more details.

The following environment variables for the tracer are supported:

Common Configurations
---------------------

For common configuration variables (not language specific), see `Configure the Datadog Tracing Library`_.


Unified Service Tagging
-----------------------

.. ddtrace-configuration-options::

   DD_ENV:
     description: |
         Set an application's environment e.g. ``prod``, ``pre-prod``, ``staging``. Added in ``v0.36.0``. See `Unified Service Tagging`_ for more information.

   DD_SERVICE:
     default: (autodetected)

     description: |
         Set the service name to be used for this application. A default is
         provided for these integrations: :ref:`bottle`, :ref:`flask`, :ref:`grpc`,
         :ref:`pyramid`, :ref:`tornado`, :ref:`celery`, :ref:`django` and
         :ref:`falcon`. Added in ``v0.36.0``. See `Unified Service Tagging`_ for more information.

   DD_VERSION:
     description: |
         Set an application's version in traces and logs e.g. ``1.2.3``,
         ``6c44da20``, ``2020.02.13``. Generally set along with ``DD_SERVICE``.

         See `Unified Service Tagging`_ for more information.

     version_added:
       v0.36.0:

Traces
------

.. ddtrace-configuration-options::
   DD_<INTEGRATION>_DISTRIBUTED_TRACING:
     default: True

     description: |
         Enables distributed tracing for the specified <INTEGRATION>.

     version_added:
       v2.7.0:

   DD_<INTEGRATION>_SERVICE:
      type: String
      default: <INTEGRATION>

      description: |
         Set the service name, allowing default service name overrides for traces for the specific <INTEGRATION>.

      version_added:
         v2.11.0:

   DD_ASGI_TRACE_WEBSOCKET:
     default: False

     description: |
         Enables tracing ASGI websockets. Please note that the websocket span duration will last until the
         connection is closed, which can result in long running spans.

     version_added:
       v2.7.0:

   DD_BOTOCORE_BEDROCK_RESOLVE_INFERENCE_PROFILE:
      type: Boolean
      default: False

      description: |
         Enables resolving the underlying foundation model of an AWS Bedrock application inference profile. When a
         Bedrock request uses an application-inference-profile ARN as its ``modelId``, the model name is otherwise an
         opaque identifier and LLM Observability cannot compute cost. When enabled, the integration makes an extra
         ``bedrock:GetInferenceProfile`` call (once per profile, cached) to report the underlying model. The caller's
         credentials must be allowed to call ``bedrock:GetInferenceProfile``.

      version_added:
         v4.13.0:

   DD_OPENAI_REALTIME_ENABLED:
      type: Boolean
      default: True

      description: |
         Enables Realtime instrumentation for OpenAI SDK and OpenAI Agents SDK connections.
         LLM Observability must also be enabled to capture conversation turns.

   DD_OPENAI_REALTIME_SIDEBAND_AUDIO_RETRIEVAL_ENABLED:
      type: Boolean
      default: True

      description: |
         Allows the OpenAI Agents integration to request stored audio for SIP and WebRTC call
         attachments when the SDK or application has not already requested it and a known byte
         bound fits the connection and inline audio limits. Otherwise, transcripts and timing
         are retained without the additional request. Set to ``False`` to prevent additional
         requests. Existing retrieval replies remain observable and can retain audio in SDK history.

   DD_BOTOCORE_EMPTY_POLL_ENABLED:
      type: Boolean
      default: True

      description: |
         Enables creation of consumer span when AWS SQS and AWS Kinesis ``poll()`` operations return no records. When disabled, no consumer span is created
         if no records are returned.

      version_added:
         v2.6.0:

   DD_BOTOCORE_PROPAGATION_ENABLED:
      type: Boolean
      default: False

      description: |
         Enables trace context propagation connecting producer and consumer spans within a single trace for AWS SQS, SNS, and Kinesis messaging services.

      version_added:
         v2.6.0:

   DD_TRACE_GRAPHQL_ERROR_MESSAGES_ENABLED:
      type: Boolean
      default: True

      description: |
         Records the messages and stack traces of GraphQL errors and resolver exceptions on spans. graphql-core writes
         a rejected input value into some of its error messages. When set to ``False``, errored spans keep the error
         type, locations, path and configured extensions, but no message or stack trace, and these errors are not
         reported to Exception Replay or Error Tracking. Handled-error reporting (``DD_ERROR_TRACKING_HANDLED_ERRORS``)
         does not follow this option: when it covers third-party packages, it reports the exceptions graphql-core
         handles with their messages.

   DD_TRACE_GRAPHQL_SOURCE_ENABLED:
      type: Boolean
      default: True

      description: |
         Records the GraphQL query text in the ``graphql.source`` tag and uses it as the resource name of
         ``graphql.execute`` and ``graphql.request`` spans. When set to ``False``, the resource is the operation type
         and name, such as ``query GetUser``. Error messages still quote the query lines around an error; set
         ``DD_TRACE_GRAPHQL_ERROR_MESSAGES_ENABLED`` to ``False`` as well to keep all query text off spans.

   DD_TRACE_RAY_ARGS_KWARGS:
      type: Boolean
      default: False

      description: |
         Enables tracing of function arguments and keyword arguments in Ray remote functions and actor method.

      version_added:
         v3.16.0:

   DD_TRACE_RAY_CORE_API:
      type: Boolean
      default: False

      description: |
         Enables tracing of Ray core API operations such as ``ray.get()``, ``ray.wait()``, and ``ray.put()``.

      version_added:
         v3.16.0:

   DD_HTTP_SERVER_TAG_QUERY_STRING:
     type: Boolean
     default: True
     description: Send query strings in http.url tag in http server integrations.

   DD_SERVICE_MAPPING:
     description: |
         Define service name mappings to allow renaming services in traces, e.g. ``postgres:postgresql,defaultdb:postgresql``.

   DD_TRACE_<INTEGRATION>_ENABLED:
     type: Boolean
     default: True

     description: |
         Enables <INTEGRATION> to be patched. For example, ``DD_TRACE_DJANGO_ENABLED=false`` will disable the Django
         integration from being installed.

     version_added:
       v0.41.0:

   DD_TRACE_ELEVENLABS_ENABLED:
     type: Boolean
     default: True
     description: |
         Enables automatic instrumentation of ElevenLabs Python Agents WebSocket
         conversations. Set to False to disable this integration.

   DD_ELEVENLABS_SERVICE:
     type: String
     default: None
     description: |
         Overrides the service name for ElevenLabs conversation spans. The
         DD_ELEVENLABS_SERVICE_NAME alias is also supported.

   DD_TRACE_128_BIT_TRACEID_GENERATION_ENABLED:
     type: Boolean
     default: True

     description: |
         This configuration enables the generation of 128 bit trace ids.

     version_added:
       v1.12.0:

   DD_TRACE_API_VERSION:
     default: |
         ``v0.5``

     description: |
         The trace API version to use when sending traces to the Datadog agent.

         Currently, the supported versions are: ``v0.4`` and ``v0.5``.

     version_added:
       v0.56.0:
       v1.7.0: default changed to ``v0.5``.
       v1.19.1: default reverted to ``v0.4``.
       v2.4.0: default changed to ``v0.5``.

   DD_TRACE_OTEL_SEMANTICS_ENABLED:
     type: Boolean
     default: False

     description: |
         Select OpenTelemetry HTTP semantics mode for tracing. When enabled, traces use
         OTLP export and span attribute schema ``v0``, and automatic peer-service names are
         disabled. This setting takes precedence over conflicting trace API, schema, and
         peer-service settings.

   DD_TRACE_CLOUD_PAYLOAD_TAGGING_MAX_DEPTH:
      type: Integer
      default: 10
      description: |
         Sets the depth of expanding the JSON AWS payload after which we stop creating tags.
      version_added:
         v2.17.0:

   DD_TRACE_CLOUD_PAYLOAD_TAGGING_MAX_TAGS:
      type: Integer
      default: 758
      description: |
         Sets the the maximum number of tags that will be added when expanding an AWS payload.
      version_added:
         v2.17.0:

   DD_TRACE_CLOUD_PAYLOAD_TAGGING_SERVICES:
      type: Set
      default: {"s3", "sns", "sqs", "kinesis", "eventbridge"}
      description: |
         Sets the enabled AWS services to be expanded when AWS payload tagging is enabled.
      version_added:
         v2.17.0:

   DD_TRACE_CLOUD_REQUEST_PAYLOAD_TAGGING:
      type: String
      default: None
      description: |
         Enables AWS request payload tagging when set to ``"all"`` or a valid comma-separated list of ``JSONPath``\s.
      version_added:
         v2.17.0:

   DD_TRACE_CLOUD_RESPONSE_PAYLOAD_TAGGING:
      type: String
      default: None
      description: |
         Enables AWS response payload tagging when set to ``"all"`` or a valid comma-separated list of ``JSONPath``\s.
      version_added:
         v2.17.0:

   DD_TRACE_HEADER_TAGS:
     description: |
         A map of case-insensitive http headers to tag names. Automatically applies matching header values as tags on request and response spans. For example if
         ``DD_TRACE_HEADER_TAGS=User-Agent:http.useragent,content-type:http.content_type``. The value of the header will be stored in tags with the name ``http.useragent`` and ``http.content_type``.

         If a tag name is not supplied the header name will be used. For example if
         ``DD_TRACE_HEADER_TAGS=User-Agent,content-type``. The value of http header will be stored in tags with the names ``http.<response/request>.headers.user-agent`` and ``http.<response/request>.headers.content-type``.

   DD_TRACE_HTTP_CLIENT_ERROR_STATUSES:
     type: String
     default: "400-499"

     description: |
        Comma-separated list of HTTP status codes that should be considered errors when returned by an HTTP
        client request. Multiple comma separated error ranges can be set (ex:  ``200,400-404,500-599``).
        This setting is applied when ``DD_TRACE_OTEL_SEMANTICS_ENABLED`` is enabled, where it sets the span
        error status and the ``error.type`` attribute. With ``DD_TRACE_OTEL_SEMANTICS_ENABLED`` enabled and this
        setting not set, status codes from 400 to 499 is an error.

   DD_TRACE_HTTP_CLIENT_TAG_QUERY_STRING:
     type: Boolean
     default: True
     description: Send query strings in http.url tag in http client integrations.

   DD_TRACE_HTTP_SERVER_ERROR_STATUSES:
     type: String
     default: "500-599"

     description: |
        Comma-separated list of HTTP status codes that should be considered errors when returned by an HTTP request.
        Multiple comma separated error ranges can be set (ex:  ``200,400-404,500-599``).
        The status codes are used to set the ``error`` field on the span.

   DD_TRACE_METHODS:
     type: String
     default: ""

     description: |
        Specify methods to trace. For example: ``mod.submod:method1,method2;mod.submod:Class.method1``.
        Note that this setting is only compatible with ``ddtrace-run``, and that it doesn't work for methods implemented
        by libraries for which there's an integration in ``ddtrace/contrib``.

     version_added:
       v2.1.0:

   DD_TRACE_OBFUSCATION_QUERY_STRING_REGEXP:
     default: |
         ``'(?i)(?:(?:"|%22)?)(?:(?:old[-_]?|new[-_]?)?p(?:ass)?w(?:or)?d(?:1|2)?|pass(?:[-_]?phrase)?|secret|(?:api[-_]?|private[-_]?|public[-_]?|access[-_]?|secret[-_]?|app(?:lication)?[-_]?)key(?:[-_]?id)?|token|consumer[-_]?(?:id|key|secret)|sign(?:ed|ature)?|auth(?:entication|orization)?)(?:(?:\\s|%20)*(?:=|%3D)[^&]+|(?:"|%22)(?:\\s|%20)*(?::|%3A)(?:\\s|%20)*(?:"|%22)(?:%2[^2]|%[^2]|[^"%])+(?:"|%22))|(?:bearer(?:\\s|%20)+[a-z0-9._\\-]+|token(?::|%3A)[a-z0-9]{13}|gh[opsu]_[0-9a-zA-Z]{36}|(^|[^\\w%-]|%[0-9a-f]{2})ey[I-L][\\w-]+(?:=|%3D)*\\.ey[I-L][\\w-]+(?:=|%3D)*(?:\\.(?:[\\w.+/=-]|%3D|%2F|%2B)+)?|-{5}BEGIN(?:[a-z\\s]|%20)+PRIVATE(?:\\s|%20)KEY-{5}[^\\-]+-{5}END(?:[a-z\\s]|%20)+PRIVATE(?:\\s|%20)KEY(?:-{5})?(?:\\n|%0A)?|(?:ssh-(?:rsa|dss)|ecdsa-[a-z0-9]+-[a-z0-9]+)(?:\\s|%20|%09)+(?:[a-z0-9/.+]|%2F|%5C|%2B){100,}(?:=|%3D)*(?:(?:\\s|%20|%09)+[a-z0-9._-]+)?)'``

     description: A regexp to redact sensitive query strings. Obfuscation disabled if set to empty string

     version_added:
       v1.19.0: |
           ``DD_TRACE_OBFUSCATION_QUERY_STRING_REGEXP`` replaces ``DD_TRACE_OBFUSCATION_QUERY_STRING_PATTERN`` which is deprecated
           and will be deleted in 2.0.0

   DD_TRACE_OTEL_CTX_ENABLED:
     type: Boolean
     default: True

     description: |
         Enables publication of OpenTelemetry thread context records for external readers such as the OpenTelemetry eBPF Profiler.
         These records describe the active traces running within the sampled process.
         Records are published on Linux when the application is run with ``ddtrace-run`` or imports ``ddtrace.auto``.

   DD_TRACE_OTEL_ENABLED:
     type: Boolean
     default: False

     description: |
         When used with ``ddtrace-run`` this configuration enables OpenTelemetry support. To enable OpenTelemetry without `ddtrace-run` refer
         to the following :mod:`docs <ddtrace.opentelemetry>`.

     version_added:
       v1.12.0:

   DD_TRACE_PARTIAL_FLUSH_ENABLED:
     type: Boolean
     default: True
     description: Prevents large payloads being sent to APM.

   DD_TRACE_PARTIAL_FLUSH_MIN_SPANS:
     type: Integer
     default: 300
     description: Maximum number of spans sent per trace per payload when ``DD_TRACE_PARTIAL_FLUSH_ENABLED=True``.

   DD_TRACE_PROPAGATION_AS_SPAN_LINKS:
     type: String
     default: (empty)
     description: |
         Comma-separated list of integration names for which upstream context is attached to the
         child span as span links instead of being used to parent the span.

         Example: ``DD_TRACE_PROPAGATION_AS_SPAN_LINKS="google_cloud_pubsub,kafka"``.

     version_added:
       v4.15.0:

   DD_TRACE_PROPAGATION_EXTRACT_FIRST:
     type: Boolean
     default: False
     description: Whether the propagator stops after extracting the first header.

     version_added:
       v2.3.0:

   DD_TRACE_PROPAGATION_HTTP_BAGGAGE_ENABLED:
     type: Boolean
     default: False

     description: |
         Enables propagation of baggage items through http headers with prefix ``ot-baggage-``.

     version_added:
       v2.4.0:

   DD_TRACE_PROPAGATION_STYLE:
     default: |
         ``datadog,tracecontext,baggage``

     description: |
         Comma separated list of propagation styles used for extracting trace context from inbound request headers and injecting trace context into outbound request headers.

         Overridden by ``DD_TRACE_PROPAGATION_STYLE_EXTRACT`` for extraction.

         Overridden by ``DD_TRACE_PROPAGATION_STYLE_INJECT`` for injection.

         The supported values are ``datadog``, ``b3multi``, ``tracecontext``, ``baggage``, and ``none``.

         When checking inbound request headers we will take the first valid trace context in the order provided.
         When ``none`` is the only propagator listed, propagation is disabled.

         All provided styles are injected into the headers of outbound requests.

         Example: ``DD_TRACE_PROPAGATION_STYLE="datadog,b3"`` to check for both ``x-datadog-*`` and ``x-b3-*``
         headers when parsing incoming request headers for a trace context. In addition, to inject both ``x-datadog-*`` and ``x-b3-*``
         headers into outbound requests.

     version_added:
       v1.7.0: The ``b3multi`` propagation style was added and ``b3`` was deprecated in favor it.
       v1.7.0: Added support for ``tracecontext`` W3C headers. Changed the default value to ``DD_TRACE_PROPAGATION_STYLE="tracecontext,datadog"``.
       v2.6.0: Updated default value to ``datadog,tracecontext``.
       v2.16.0: Updated default value to ``datadog,tracecontex,baggage``.

   DD_TRACE_SPAN_TRACEBACK_MAX_SIZE:
      type: Integer
      default: 30

      description: |
         The maximum length of a traceback included in a span.

      version_added:
         v2.3.0:

   DD_TRACE_WRITER_BUFFER_SIZE_BYTES:
     type: Int
     default: 8388608
     description: The max size in bytes of traces to buffer between flushes to the agent.

   DD_TRACE_WRITER_INTERVAL_SECONDS:
     type: Float
     default: 1.0
     description: The time between each flush of traces to the trace agent.

   DD_TRACE_WRITER_MAX_PAYLOAD_SIZE_BYTES:
     type: Int
     default: 8388608

     description: |
         The max size in bytes of each payload item sent to the trace agent. If the max payload size is greater than buffer size,
         then max size of each payload item will be the buffer size.

   DD_TRACE_X_DATADOG_TAGS_MAX_LENGTH:
     type: Integer
     default: 512

     description: |
         The maximum length of ``x-datadog-tags`` header allowed in the Datadog propagation style.
         Must be a value between 0 to 512. If 0, propagation of ``x-datadog-tags`` is disabled.

   DD_UNLOAD_MODULES_FROM_SITECUSTOMIZE:
     type: String
     default: "auto"

     description: |
        Controls whether module cloning logic is executed by ``ddtrace-run``. Module cloning involves saving copies of dependency modules for internal use by ``ddtrace``
        that will be unaffected by future imports of and changes to those modules by application code. Valid values for this variable are ``1``, ``0``, and ``auto``. ``1`` tells
        ``ddtrace`` to run its module cloning logic unconditionally, ``0`` tells it not to run that logic, and ``auto`` tells it to run module cloning logic only if ``gevent``
        is accessible from the application's runtime.

     version_added:
        v1.9.0:

   DD_TRACE_SAFE_INSTRUMENTATION_ENABLED:
     type: Boolean
     default: False

     description: |
        Whether to enable safe instrumentation.

        When enabled, ``ddtrace`` will check if the version of an installed package is compatible with the respective ``ddtrace`` integration
        patching the package. If the version is not compatible, ``ddtrace`` will not patch the respective package.

        This is useful to avoid application crashes from patching packages that are incompatible with the ``ddtrace`` supported integration
        version ranges.

     version_added:
        v3.11.0:

   DD_TRACE_AWS_SDK_BEDROCK_RUNTIME_ENABLED:
     type: Boolean
     default: True
     description: |
       Enables automatic instrumentation of the asynchronous AWS SDK for Bedrock Runtime.
       Nova 2 Sonic conversation spans also require LLM Observability to be enabled.

   DD_AWS_SDK_BEDROCK_RUNTIME_SERVICE:
     type: String
     default: None
     description: |
       Overrides the service name for AWS SDK Bedrock Runtime spans.
       ``DD_AWS_SDK_BEDROCK_RUNTIME_SERVICE_NAME`` is an alias.
       When unset, spans use the application's configured service.

   DD_LLMOBS_PAYLOAD_SIZE_BYTES:
     type: Int
     default: 5242880

     description: |
         The max size in bytes of an LLMObs payload submitted to Datadog. When the buffer reaches this
         limit it is flushed immediately before the next event is enqueued. Defaults to 5 MiB.

         This controls the size of LLMObs payloads sent directly to Datadog when agentless mode is
         enabled (``DD_LLMOBS_AGENTLESS_ENABLED=true``). In agent mode, this value should not exceed
         the EVP proxy max payload size configured in the Datadog Agent.

   DD_LLMOBS_EVENT_SIZE_BYTES:
     type: Int
     default: 5000000

     description: |
         The max size in bytes of a single LLMObs event submitted to Datadog. Events that exceed this
         limit have their input/output fields truncated before submission. Defaults to 5 MB.

         This controls the size of individual LLMObs events sent directly to Datadog when agentless
         mode is enabled (``DD_LLMOBS_AGENTLESS_ENABLED=true``). In agent mode, this value should not
         exceed the EVP proxy max event size configured in the Datadog Agent.

   DD_LLMOBS_MODEL_AB_ENABLED:
     type: Boolean
     default: True

     description: |
         Enables model A/B Online Experiments for OpenAI chat completion, completion and responses
         calls. When an experiment runs on an ML app's model, eligible calls are sent with the
         assigned model, falling back to the original model if the call with the assigned one fails.
         Requires ``DD_ENV`` and the ``openfeature-sdk`` package (``pip install "ddtrace[openfeature]"``),
         and is not available in agentless mode (``DD_LLMOBS_AGENTLESS_ENABLED=true``). Set to
         ``False`` to turn it off.

         Model flags share the process's Feature Flags ``flag_selection``: model flags outside it
         are not loaded, and if model evaluation starts first, which it does under ``ddtrace-run``,
         the application's selection is not sent.

   DD_LLMOBS_SAMPLE_RATE:
     type: Float
     default: 1.0

     description: |
         The proportion of LLM Observability spans (between ``0.0`` and ``1.0``) that Datadog retains
         after intake. 100% of LLM Observability spans are always submitted; this rate controls how
         many are retained in full. For example, ``0.1`` keeps roughly 10% of your LLM Observability
         spans with their complete input/output data.

         This only affects LLM Observability span retention. It does **not** affect APM span
         retention, and it does **not** affect metrics: token usage, cost, and other LLM Observability
         metrics are always computed from 100% of traffic regardless of the configured rate.

     version_added:
        v4.11.0:

   DD_LLMOBS_SAMPLING_RULES:
     type: JSON array

     description: |
         A JSON array of tag-based sampling rules for LLM Observability traces, mirroring the format of
         ``DD_TRACE_SAMPLING_RULES``. Each rule requires a ``sample_rate`` and may declare a ``tags``
         object mapping tag names to glob patterns, matched case-insensitively against the root span of
         the trace (``*`` matches any number of characters, ``?`` exactly one). Every declared tag must
         match, so a rule with no ``tags`` matches every trace.

         Rules are evaluated in order and the first match wins, with its rate replacing
         ``DD_LLMOBS_SAMPLE_RATE``. Traces matching no rule fall back to that global rate. One decision
         applies to the whole trace and is propagated across distributed boundaries.

         **Note** that the decision is made as late as possible and then frozen, so that every span of a
         trace carries the same one. Because rules match against the root span's tags as they stand at
         that moment, a tag set after the freeze does not affect sampling. The freeze happens at
         whichever of these comes first:

         * the first outbound request from an instrumented integration, which propagates the decision;
         * handing the trace off to another thread or to an ``asyncio`` task;
         * a partial flush (see ``DD_TRACE_PARTIAL_FLUSH_MIN_SPANS``, 300 spans by default);
         * the root span finishing.

         **Example:** ``DD_LLMOBS_SAMPLING_RULES='[{"tags": {"env": "prod"}, "sample_rate": 0.5}, {"tags": {"env": "staging"}, "sample_rate": 0.1}]'`` keeps 50% of production traces and 10% of staging traces.

     version_added:
        v4.16.0:

Trace Context propagation
-------------------------

.. ddtrace-configuration-options::

   DD_TRACE_PROPAGATION_STYLE_EXTRACT:
     default: |
         ``datadog,tracecontext``

     description: |
         Comma separated list of propagation styles used for extracting trace context from inbound request headers.

         Overrides ``DD_TRACE_PROPAGATION_STYLE`` for extraction propagation style.

         The supported values are ``datadog``, ``b3multi``, ``b3``, ``tracecontext``, and ``none``.

         When checking inbound request headers we will take the first valid trace context in the order provided.
         When ``none`` is the only propagator listed, extraction is disabled.

         Example: ``DD_TRACE_PROPAGATION_STYLE_EXTRACT="datadog,b3multi"`` to check for both ``x-datadog-*`` and ``x-b3-*``
         headers when parsing incoming request headers for a trace context.

     version_added:
       v1.7.0: The ``b3multi`` propagation style was added and ``b3`` was deprecated in favor it.

   DD_TRACE_PROPAGATION_BEHAVIOR_EXTRACT:
     default: |
         ``continue``

     description: |
         String for how to handle incoming request headers that are extracted for propagation of trace info.

         The supported values are ``continue``, ``restart``, and ``ignore``.

         After extracting the headers for propagation, this configuration determines what is done with them.

         The default value is ``continue`` which always propagates valid headers.
         ``ignore`` ignores all incoming headers and ``restart`` turns the first extracted valid propagation header
         into a span link and propagates baggage if present.

         Example: ``DD_TRACE_PROPAGATION_STYLE_EXTRACT="ignore"`` to ignore all incoming headers and to start a root span without a parent.

     version_added:
       v2.20.0:

   DD_TRACE_PROPAGATION_STYLE_INJECT:
     default: |
         ``tracecontext,datadog``

     description: |
         Comma separated list of propagation styles used for injecting trace context into outbound request headers.

         Overrides ``DD_TRACE_PROPAGATION_STYLE`` for injection propagation style.

         The supported values are ``datadog``, ``b3multi``,``b3``, ``tracecontext``, and ``none``.

         All provided styles are injected into the headers of outbound requests.
         When ``none`` is the only propagator listed, injection is disabled.

         Example: ``DD_TRACE_PROPAGATION_STYLE_INJECT="datadog,b3multi"`` to inject both ``x-datadog-*`` and ``x-b3-*``
         headers into outbound requests.

     version_added:
       v1.7.0: The ``b3multi`` propagation style was added and ``b3`` was deprecated in favor it.

Metrics
-------

When exporting traces over OTLP, the tracing library delegates APM RED metrics
computation to the OpenTelemetry Collector or Datadog intake by default.

.. ddtrace-configuration-options::

   DD_RUNTIME_METRICS_ENABLED:
     type: Boolean
     default: False

     description: |
         When used with ``ddtrace-run`` this configuration enables sending runtime metrics to Datadog.
         These metrics track the memory management and concurrency of the python runtime.
         When ``DD_METRICS_OTEL_ENABLED`` is also true, they are exported over OTLP instead of DogStatsD, under their
         OpenTelemetry semantic convention names, once the application imports ``opentelemetry``. This requires
         ``ddtrace-run`` or ``ddtrace.auto``, and ``opentelemetry-exporter-otlp`` 1.16.0 or higher.
         Refer to the following `docs <https://docs.datadoghq.com/tracing/metrics/runtime_metrics/python/>` _ for more information.

   DD_RUNTIME_METRICS_RUNTIME_ID_ENABLED:
     type: Boolean
     default: False
     version_added:
       v3.10.0: Renamed from ``DD_TRACE_EXPERIMENTAL_RUNTIME_ID_ENABLED``
       v3.2.0: Adds initial support

     description: |
         Adds support for tagging runtime metrics with the current runtime ID. This is useful for tracking runtime metrics across multiple processes.
         Refer to the following `docs <https://docs.datadoghq.com/tracing/metrics/runtime_metrics/python/>` _ for more information.

   DD_METRICS_OTEL_ENABLED:
     type: Boolean
     default: False

     description: |
        When used with ``ddtrace-run`` this configuration enables support for exporting OTLP metrics generated
        by the OpenTelemetry Metrics API. The application must also include its own OTLP metrics exporter.

     version_added:
       v3.11.0:

   DD_TRACE_STATS_CARDINALITY_LIMIT:
     type: Integer
     default: 7000
     version_added:
       v4.16.0:

     description: |
         Maximum number of distinct trace metrics aggregation keys tracked during a single flush period when
         client-side stats computation is enabled. Once the limit is reached, further keys are
         aggregated together under a sentinel key. Lower it to bound memory usage for applications
         with very high cardinality.

   DD_TRACE_STATS_RESOURCE_CARDINALITY_LIMIT:
     type: Integer
     default: 1024
     version_added:
       v4.16.0:

     description: |
         Maximum number of distinct resource names tracked during a single flush period when client-side stats
         computation is enabled. Resource names beyond the limit are replaced by a sentinel value.

   DD_TRACE_STATS_HTTP_ENDPOINT_CARDINALITY_LIMIT:
     type: Integer
     default: 512
     version_added:
       v4.16.0:

     description: |
         Maximum number of distinct HTTP endpoints tracked during a single flush period when client-side stats
         computation is enabled. Endpoints beyond the limit are replaced by a sentinel value.

   DD_TRACE_STATS_PEER_TAGS_CARDINALITY_LIMIT:
     type: Integer
     default: 512
     version_added:
       v4.16.0:

     description: |
         Maximum number of distinct peer tag combinations tracked during a single flush period when client-side
         stats computation is enabled. Combinations beyond the limit are replaced by a sentinel value.

   DD_TRACE_STATS_ADDITIONAL_TAGS_CARDINALITY_LIMIT:
     type: Integer
     default: 100
     version_added:
       v4.16.0:

     description: |
         Maximum number of distinct combinations of the tags configured with
         ``DD_TRACE_STATS_ADDITIONAL_TAGS`` tracked during a single flush period when client-side stats
         computation is enabled. Combinations beyond the limit are replaced by a sentinel value.

Application & API Security
--------------------------

.. ddtrace-configuration-options::

   DD_APPSEC_AGENTIC_ONBOARDING:
     type: String
     description: |
       A legitimate Datadog variable set automatically by Datadog's agentic onboarding
       solution when it configures App & API Protection. Its value is reported verbatim via
       `instrumentation telemetry <https://docs.datadoghq.com/tracing/configure_data_security/#telemetry-collection>`_,
       so that Datadog can record that the service was onboarded through the agentic flow.

     version_added:
       v4.13.0:

   DD_APPSEC_AUTOMATED_USER_EVENTS_TRACKING:
      type: String
      default: "safe"

      description: |
         Sets the mode for the automated user login events tracking feature which sets some traces on each user login event. The
         supported modes are ``safe`` which will only store the user id or primary key, ``extended`` which will also store
         the username, email and full name and ``disabled``. Note that this feature requires ``DD_APPSEC_ENABLED`` to be
         set to ``true`` to work.

      version_added:
         v1.17.0: Added support to the Django integration. No other integrations support this configuration.

   DD_APPSEC_BODY_PARSING_SIZE_LIMIT:
     type: Integer
     default: 10485760
     description: |
       Maximum size, in bytes, of the request bodies analyzed by App and API Protection in ASGI applications,
       including FastAPI, Starlette, and Django 3.1+. The content of larger bodies is not analyzed. Rules on the size
       of the body can still block these requests, but only for JSON, XML, URL-encoded form and multipart bodies, and
       only if the complete size is known before the response starts.
       ``0`` or a negative value disables request body analysis for these applications.

   DD_APPSEC_ENABLED:
     type: Boolean
     default: False
     description: Whether to enable AppSec monitoring.

   DD_APPSEC_OBFUSCATION_PARAMETER_KEY_REGEXP:
     default: |
       ``(?i)(?:p(?:ass)?w(?:or)?d|pass(?:_?phrase)?|secret|(?:api_?|private_?|public_?)key)|token|consumer_?(?:id|key|secret)|sign(?:ed|ature)|bearer|authorization``

     description: Sensitive parameter key regexp for obfuscation.

   DD_APPSEC_OBFUSCATION_PARAMETER_VALUE_REGEXP:
     default: |
         ``(?i)(?:p(?:ass)?w(?:or)?d|pass(?:_?phrase)?|secret|(?:api_?|private_?|public_?|access_?|secret_?)key(?:_?id)?|token|consumer_?(?:id|key|secret)|sign(?:ed|ature)?|auth(?:entication|orization)?)(?:\s*=[^;]|"\s*:\s*"[^"]+")|bearer\s+[a-z0-9\._\-]+|token:[a-z0-9]{13}|gh[opsu]_[0-9a-zA-Z]{36}|ey[I-L][\w=-]+\.ey[I-L][\w=-]+(?:\.[\w.+\/=-]+)?|[\-]{5}BEGIN[a-z\s]+PRIVATE\sKEY[\-]{5}[^\-]+[\-]{5}END[a-z\s]+PRIVATE\sKEY|ssh-rsa\s*[a-z0-9\/\.+]{100,}``

     description: Sensitive parameter value regexp for obfuscation.

   DD_APPSEC_RULES:
     type: String
     description: Path to a json file containing AppSec rules.

   DD_APPSEC_SCA_ENABLED:
     type: Boolean
     default: None
     description: Whether to enable/disable SCA (Software Composition Analysis).

   _DD_APPSEC_SCA_CVE_FILE:
     type: String
     default: None
     description: |
       Internal override for the local JSON file containing SCA vulnerability targets.
       When set, this file replaces the bundled CVE data at startup without merging.
       It must use the same schema as the bundled data. When unset, the bundled file is used.
       If the file cannot be read or contains invalid JSON, no targets are loaded and
       the tracer does not fall back to the bundled file. This option does not enable SCA.

   DD_APPSEC_MAX_STACK_TRACES:
     type: Integer
     default: 2
     description: Maximum number of stack traces reported for each trace.

   DD_APPSEC_MAX_STACK_TRACE_DEPTH:
     type: Integer
     default: 32
     description: Maximum number of frames in a stack trace report. 0 means no limit.

   DD_APPSEC_MAX_STACK_TRACE_DEPTH_TOP_PERCENT:
     type: Integer
     default: 75
     description: |
       Percentage of reported stack trace frames to be taken from the top of the stack in case of a stack trace truncation.
       For example, if DD_APPSEC_MAX_STACK_TRACE_DEPTH is set to 25 and DD_APPSEC_MAX_STACK_TRACE_DEPTH_TOP_PERCENT is set to 60,
       if a stack trace has more than 25 frames, the top 15 (25*0.6=15)frames and the bottom 10 frames will be reported.

   DD_APPSEC_STACK_TRACE_ENABLED:
     type: Boolean
     default: True
     description: Whether to enable stack traces in reports for ASM. Currently used for exploit prevention reports.

   DD_APPSEC_WAF_TIMEOUT:
     type: Float
     default: 5.0 (unit:milliseconds)
     description: |
       Each time the WAF is run to analyze a possible threat, this timeout duration is used to limit the WAF analysis.
       You can increase this value if you're expecting large request payloads to be analyzed.
       Please note that the WAF can be queried multiple times in a single trace.

   DD_API_SECURITY_MAX_DOWNSTREAM_REQUEST_BODY_ANALYSIS:
     type: Integer
     default: 1
     description: Maximum number of downstream requests per request whose (request and response) bodies will be analyzed by the WAF

   DD_API_SECURITY_DOWNSTREAM_BODY_ANALYSIS_SAMPLE_RATE:
     type: Float
     default: 0.5 (between 0. and 1.)
     description: sampling rate for body analysis of downstream requests. Default value is 50%.

AI Guard
--------

.. ddtrace-configuration-options::

   DD_AI_GUARD_ENABLED:
     type: Boolean
     default: False
     description: |
       Master switch for AI Guard. When set to ``True``, the tracer evaluates LLM prompts, tool calls
       and tool results of the instrumented integrations with the Datadog AI Guard service. When set
       to ``False`` (default), AI Guard is not loaded and every other ``DD_AI_GUARD_*`` option is
       ignored. With both ``DD_API_KEY`` and ``DD_APP_KEY`` set, evaluations go directly to
       AI Guard. Otherwise, evaluations use the local Datadog Agent if it advertises the
       AI Guard proxy and is configured with an application key. If neither transport is
       available, client initialization succeeds but evaluations fail until a route becomes available.

   DD_AI_GUARD_ENDPOINT:
     type: String
     default: (derived from ``DD_SITE``)
     description: |
       Overrides the AI Guard service endpoint. When unset, the endpoint is
       ``https://app.<DD_SITE>/api/v2/ai-guard``, for example
       ``https://app.datadoghq.com/api/v2/ai-guard``. Applies only when both ``DD_API_KEY`` and
       ``DD_APP_KEY`` are set; it does not override the Agent transport.

   DD_AI_GUARD_TIMEOUT:
     type: Integer
     default: 10000 (unit:milliseconds)
     description: |
       Timeout of each request to the AI Guard service. The value is currently applied with
       whole-second granularity: it is rounded down to the nearest second, so set it to at least
       ``1000``. A value below ``1000`` logs a warning at startup and the default is used instead.

   DD_AI_GUARD_MAX_CONTENT_SIZE:
     type: Integer
     default: 524288 (unit:characters)
     description: |
       Maximum length of each message content reported on the AI Guard span. Longer content is
       truncated in the span only; the AI Guard service always evaluates the full content.

   DD_AI_GUARD_MAX_MESSAGES_LENGTH:
     type: Integer
     default: 16
     description: |
       Maximum number of messages reported on the AI Guard span. Only the most recent messages are
       kept; the AI Guard service always evaluates the full conversation.

   DD_AI_GUARD_ANALYZE_STREAM_RESPONSES_ENABLED:
     type: Boolean
     default: False
     description: |
       When set to ``True`` and AI Guard is enabled, streamed responses from Anthropic and
       OpenAI (Chat Completions and Responses, including the streams returned by ``.parse()`` of the
       ``with_raw_response`` and ``with_streaming_response`` helpers) are fully buffered before any chunk
       is returned to the caller. Reading the raw body of those helpers (``read()``, ``iter_lines()``,
       ``iter_text()``, ``iter_bytes()``, or ``aread()`` and the ``aiter_*`` methods for async clients)
       bypasses this buffering. LangChain chat model and LLM
       streams (``stream()`` and ``astream()``) from any provider are buffered too, and the tokens
       LangChain reports to callbacks (for example ``astream_events()`` or LangGraph
       ``stream_mode="messages"``) are held until the response is evaluated. The complete response is
       evaluated; if the evaluation results in a block (DENY or ABORT), no chunks are delivered
       and ``AIGuardAbortError`` is raised. The SDK stream helpers never receive a blocked response:
       after the block, or after a provider error during the stream, ``get_final_message()`` and
       similar helpers have no message to return. When set to ``False`` (default), only request inputs
       are evaluated and streamed chunks are forwarded live.

       **Trade-offs**: enabling this flag increases time-to-first-token (all chunks must be
       received before the first one is delivered) and increases peak memory usage proportional
       to the response size.

       In the LiteLLM proxy's post_call mode, this option applies to streamed chat and text answers
       and to streamed ``/v1/messages`` answers for requests with an Anthropic MCP connector. When
       the option is True, the guardrail holds the answer until AI Guard evaluates it and can block it.
       When the option is False, the guardrail sends chunks as they arrive and evaluates the full
       answer after the last chunk in monitor mode.
       When the option is False, the end of the stream waits for the AI Guard evaluation.

   DD_AI_GUARD_BLOCK:
     type: Boolean
     default: True
     description: |
       Controls whether AI Guard blocking is enabled. When set to ``True`` (default), the blocking
       behavior configured in the Datadog AI Guard UI (in-app) will be honored. Set to ``False`` to
       force monitor-only mode locally: evaluations are still performed but ``AIGuardAbortError`` is
       never raised, regardless of the in-app blocking setting.

   DD_AI_GUARD_REDACTION_ENABLED:
     type: Boolean
     default: True
     description: |
       Global switch for AI Guard sensitive data redaction. When set to ``True`` (default) and the
       AI Guard service asks for redaction, the tracer replaces the affected message content with the
       redacted values returned by the AI Guard, and reports the redacted messages instead of the
       originals. Set to ``False`` to disable the transformation without a tracer rollback: evaluations
       still run and sensitive data findings are still reported, but no message is modified.

   DD_AI_GUARD_OPENAI_ENABLED:
     type: Boolean
     default: True
     description: |
       Per-provider kill switch for AI Guard auto-instrumentation of the OpenAI SDK. When set to
       ``True`` (default) and AI Guard is enabled, OpenAI calls are evaluated. Set to ``False`` to
       disable AI Guard instrumentation for OpenAI only, without affecting other providers or
       requiring a tracer version rollback.

   DD_AI_GUARD_ANTHROPIC_ENABLED:
     type: Boolean
     default: True
     description: |
       Per-provider kill switch for AI Guard auto-instrumentation of the Anthropic SDK. Behaves like
       ``DD_AI_GUARD_OPENAI_ENABLED`` but scoped to Anthropic: set to ``False`` to disable AI Guard
       instrumentation for Anthropic only, without affecting other providers or requiring a rollback.

   DD_AI_GUARD_LANGCHAIN_ENABLED:
     type: Boolean
     default: True
     description: |
       Per-framework kill switch for AI Guard auto-instrumentation of LangChain. Set to ``False`` to
       disable AI Guard instrumentation for LangChain only, without affecting other integrations or
       requiring a tracer version rollback.

       Note: this disables only the LangChain framework-level integration; other integrations remain
       active. If your LangChain models run on an instrumented provider SDK, its integration will
       still evaluate those calls — so you must disable that provider's switch too. For example, with
       ``ChatOpenAI`` also set ``DD_AI_GUARD_OPENAI_ENABLED=false``, and with ``ChatAnthropic`` also
       set ``DD_AI_GUARD_ANTHROPIC_ENABLED=false``. To stop AI Guard for a LangChain app regardless of
       provider, set ``DD_AI_GUARD_ENABLED=false``.

   DD_AI_GUARD_LITELLM_ENABLED:
     type: Boolean
     default: True
     description: |
       Per-integration kill switch for AI Guard auto-instrumentation of the LiteLLM SDK. When set to
       ``True`` (default) and AI Guard is enabled, the calls of ``litellm.completion``,
       ``litellm.acompletion``, ``litellm.text_completion`` and ``litellm.atext_completion`` are
       covered across model providers, including calls made by a LiteLLM ``Router``. Before the provider
       request, the SDK hook evaluates a chat prompt only if its last converted message has the ``user``
       or ``tool`` role. For text completions, it evaluates only string prompts. For non-streamed calls,
       the hook evaluates the answer together with any prompt messages it can convert. The hook skips
       streamed answers and ``litellm.responses``. With the ``fallbacks`` argument, each attempt is
       evaluated with its own request, so a prompt can be evaluated once per attempt. With
       the global ``litellm.model_fallbacks`` instead, the attempts run under the evaluation of the
       first call, so the messages that a dict fallback replaces are not evaluated. A call with the
       ``model_list`` argument is still evaluated more than once per direction: LiteLLM makes its inner
       calls in other threads, and each inner call is evaluated too. Before LiteLLM 1.110.0, a
       synchronous ``Router.completion`` call made while an event loop runs in the same thread also
       makes its LiteLLM calls in another thread, so if another AI Guard integration, for example
       LangChain, makes the call, both that integration and this one can evaluate it. The LiteLLM
       integration must be enabled, as ``ddtrace-run`` does by default.

       A block raises ``ddtrace.aiguard.AIGuardAbortError``. It derives from ``BaseException``, so an
       ``except Exception`` clause does not catch it, and LiteLLM does not retry or wrap it. When an
       asynchronous chat or text completion passes the Datadog AI Guard guardrail in the ``guardrails``
       argument, the guardrail checks what it covers with its own settings, and this integration checks
       the rest with the guardrail's ``block`` settings: the prompt of a text completion, a cached chat
       answer, and an answer that another guardrail before it keeps from it. LiteLLM does not run the
       guardrail for synchronous calls, so those follow ``DD_AI_GUARD_BLOCK``. Requests of the LiteLLM
       proxy are left to the Datadog AI Guard guardrail. The OpenAI integration does not evaluate a call
       that LiteLLM checks, except a streamed answer when ``DD_AI_GUARD_ANALYZE_STREAM_RESPONSES_ENABLED``
       is true. With only the ``during_call`` mode, the proxy guardrail evaluates the prompt in parallel
       with the model call, so a blocked prompt has already reached the provider. Use the ``pre_call``
       mode to block a prompt before the model call.

       Set to ``False`` to disable this evaluation without a tracer version rollback. The Datadog AI
       Guard guardrail of the LiteLLM proxy still evaluates, but when only its ``post_call``,
       ``pre_call`` or ``during_call`` mode applies, the OpenAI integration can also evaluate the model
       call of a proxy request. The OpenAI integration can still evaluate
       prompts for chat requests that LiteLLM sends through the OpenAI SDK's ``create`` method. This
       includes OpenAI and Azure OpenAI chat before LiteLLM 1.108.1, and Azure OpenAI chat except for
       o-series models starting with 1.108.1. With ``DD_AI_GUARD_ANALYZE_STREAM_RESPONSES_ENABLED=true``,
       the OpenAI integration can also buffer streamed chat answers and evaluate them with the prompt,
       whether LiteLLM sent the request with ``create`` or ``post``. It can block these answers when
       blocking is enabled. Set ``DD_AI_GUARD_OPENAI_ENABLED=false`` to disable both OpenAI evaluation
       paths. The Datadog AI Guard guardrail keeps checking the asynchronous calls that pass it in
       ``guardrails``.

   DD_AI_GUARD_MCP_ENABLED:
     type: Boolean
     default: True
     description: |
       Enabled by default; set to False to stop sending MCP server details, evaluating MCP approval
       requests and checking the calls of Anthropic SDK and LangChain MCP tools and of the LiteLLM proxy MCP
       gateway. When AI Guard is enabled,
       evaluations of remote MCP tools run by the OpenAI Responses API (tools of type ``mcp``)
       identify the MCP server each call goes to: its configured name, its URL, and the tools called
       through it. Server URLs are sent with their scheme, host, port and path, normalized by the WHATWG
       URL Standard, so a token in the URL path is sent with the path. The tool ``authorization`` value
       and headers, and the user information, query string and fragment of the URL, are never sent. This
       setting does not change blocking, which still follows the evaluation verdict and DD_AI_GUARD_BLOCK.

       Evaluations of tool calls run by the Anthropic MCP connector (``mcp_servers`` on
       ``client.beta.messages.create`` or the LiteLLM proxy's ``/v1/messages`` route) identify the
       referenced MCP servers by name and URL and omit ``authorization_token``. Anthropic runs
       the tool calls before the response arrives, so a blocking verdict can withhold the response
       only.

       Tools of MCP servers configured in the OpenAI Agents SDK (MCPServerStdio, MCPServerSse,
       MCPServerStreamableHttp) are evaluated before each call reaches the server, whether the
       agent runs the tool or the application calls ``server.call_tool`` directly; a blocking
       verdict raises ``AIGuardAbortError`` and the call is not sent. When the agent runs on an
       OpenAI model, the check is the evaluation of the model response that requests the call, with
       the conversation and the call's MCP server; calls that evaluation does not cover, for example
       those of a streamed response that AI Guard does not evaluate, are checked on their own. For
       stdio servers only the command and the package, module or script file name it launches are sent,
       never other arguments or the environment.

       The Datadog AI Guard guardrail of the LiteLLM proxy evaluates each tool call of the LiteLLM MCP
       gateway, including the tools the gateway makes from an OpenAPI spec, before it runs, when the
       guardrail mode includes ``pre_mcp_call``. The evaluation identifies the call's MCP server the same
       way; a blocking verdict returns a guardrail error and the tool does not run.

       MCP approval requests are evaluated before your application can approve them. Streamed
       responses of requests whose MCP tools can ask for approval are buffered until that
       evaluation completes, even when DD_AI_GUARD_ANALYZE_STREAM_RESPONSES_ENABLED is off. So
       are streamed responses of requests that use a reusable prompt, unless DD_AI_GUARD_BLOCK
       is false.
       Responses read through ``with_raw_response`` or ``with_streaming_response`` are not evaluated when
       they are not streamed, or when their raw body is read without ``.parse()``.

       MCP tools converted with the Anthropic SDK ``mcp_tool`` and ``async_mcp_tool`` helpers are evaluated
       before each call is sent to the MCP server, without the conversation that requested the call. The
       model response is evaluated as for any other tool, except in the non-streaming
       ``beta.messages.tool_runner`` of Anthropic SDK versions before 2.2.0: it calls
       ``beta.messages.parse``, which is not instrumented, so only its MCP tool calls are checked. The
       server is identified from the MCP SDK client transport of its session: the URL of a streamable HTTP
       or SSE server, or the command and package, module or script file name of a stdio server. Headers,
       environment variables and other command arguments are never sent. Calls of sessions on in-memory or
       unrecognized transports, or on a transport opened before AI Guard wrapped the MCP SDK transports
       (when the Anthropic or LangChain integration is enabled), are checked as ordinary tool calls,
       without MCP server details.

       LangChain tool calls to MCP tools loaded with ``langchain-mcp-adapters`` (0.2.0 or later) are
       evaluated with their MCP server: its configured name, transport, its URL or, for stdio servers,
       the command and package, module or script file name, and the tools called through it. Tools loaded
       from a session take these details from the MCP SDK client transport of that session, as for Anthropic;
       on an in-memory or unrecognized transport they have the server name alone, or are checked as
       ordinary tool calls without one. Calls made outside an agent are evaluated before the MCP request
       is sent. Headers, environment variables and other command arguments are never sent.

       LangChain tools converted by the beta ``langchain.mcp`` namespace (``MCPAdapter`` and
       ``as_langchain_tool``, langchain 1.4.0 or later with ``fastmcp`` 4.x) are evaluated the same way,
       including calls made outside an agent. For a call made outside an agent, the MCP server receives a
       copy of the evaluated arguments, so changes that the application makes to its own argument objects
       do not reach the server. The server is identified from the ``fastmcp`` client transport: the URL of
       a streamable HTTP or SSE server, or the command and package, module or script file name of a stdio
       server. Tools of a ``ClientGroup`` report the group key of their server as its name, and tools of a
       client built from an MCP configuration with one server report its configuration key. A group member
       or configured server that runs in the application process reports the ``in_process`` transport. This includes a
       server entry with ``tools``, ``include_tags`` or ``exclude_tags``: ``fastmcp`` runs it through an
       in-process proxy, so it reports the proxy's tool names and URL or command policies do not match it.
       The client name and the name and version that the server reports are never sent. Tools of a single
       in-process client, of a client built from an MCP configuration with several servers, and tools
       converted before AI Guard started carry no MCP server details: agents evaluate
       their calls as ordinary tool calls, and calls made outside an agent are not checked.

       A script run by ``node`` or ``python`` is identified by its file name alone, never its folder, so a
       policy for ``node server.js`` applies to every ``server.js``. MCP checks are not applied to stdio
       servers that run neither a package with ``npx`` or ``uvx``, a module with ``python -m``, nor a script
       as the first argument of ``node`` or ``python``, for example ``docker``, ``uv run`` or
       ``python -u server.py``. This includes a ``fastmcp`` ``NpxStdioTransport`` with ``use_package_lock``
       on, its default, which passes ``--prefer-offline`` before the package.

       MCP calls that OpenAI (remote MCP tools of the Responses API) or the Anthropic MCP connector run for
       a LangChain chat model, and OpenAI MCP approval requests, are evaluated with the model response and
       identified by the name of their MCP server. A blocking verdict withholds the response: the provider
       has already run its calls, but an approval request does not reach the application. For streamed
       responses, and for what LangChain reports to callbacks (tokens and the end of the run), this
       requires DD_AI_GUARD_ANALYZE_STREAM_RESPONSES_ENABLED. Chat models that use the v1 output version of
       LangChain are not covered.

Code Security
-------------

.. ddtrace-configuration-options::

   DD_IAST_ENABLED:
     type: Boolean
     default: False
     description: Whether to enable IAST.

   DD_IAST_MAX_CONCURRENT_REQUESTS:
     type: Integer
     default: 2
     description: Number of requests analyzed at the same time.

   DD_IAST_DEDUPLICATION_ENABLED:
     type: Integer
     default: True
     description: Avoid sending vulnerabilities in the span if they have already been reported in the last hour.

   DD_IAST_REDACTION_ENABLED:
     type: Boolean
     default: True

     description: |
        Replace potentially sensitive information in the vulnerability report, like passwords with ``*`` for non tainted strings and ``abcde...``
        for tainted ones. This will use the regular expressions of the two next settings to decide what to scrub.

     version_added:
        v1.17.0:

   DD_IAST_REDACTION_NAME_PATTERN:
     type: String

     default: |
       ``(?i)^.*(?:p(?:ass)?w(?:or)?d|pass(?:_?phrase)?|secret|(?:api_?|private_?|public_?|access_?|secret_?)key(?:_?id)?|token|consumer_?(?:id|key|secret)|sign(?:ed|ature)?|auth(?:entication|orization)?)``

     description: |
        Regular expression containing key or name style strings matched against vulnerability origin and evidence texts.
        If it matches, the scrubbing of the report will be enabled.

     version_added:
        v1.17.0:

   DD_IAST_REDACTION_VALUE_PATTERN:
     type: String

     default: |
       ``(?i)bearer\s+[a-z0-9\._\-]+|token:[a-z0-9]{13}|password|gh[opsu]_[0-9a-zA-Z]{36}|ey[I-L](?:(?!ey[I-L][\w=-])[\w=-])+\.ey[I-L][\w=-]+(\.[\w.+\/=-]+)?|[\-]{5}BEGIN[a-z\s]+PRIVATE\sKEY[\-]{5}[^\-]+[\-]{5}END[a-z\s]+PRIVATE\sKEY|ssh-rsa\s*[a-z0-9\/\.+]{100,}``

     description: |
        Regular expression containing value style strings matched against vulnerability origin and evidence texts.
        If it matches, the scrubbing of the report will be enabled.

     version_added:
        v1.17.0:

   DD_IAST_STACK_TRACE_ENABLED:
     type: Boolean
     default: True
     description: Whether to enable stack traces in reports for Code Security/IAST.

   DD_IAST_VULNERABILITIES_PER_REQUEST:
     type: Integer
     default: 2
     description: Number of vulnerabilities reported in each request.

   DD_IAST_WEAK_HASH_ALGORITHMS:
     type: String
     default: "MD5,SHA1"
     description: Weak hashing algorithms that should be reported, comma separated.

   DD_IAST_WEAK_CIPHER_ALGORITHMS:
     type: String
     default: "DES,Blowfish,RC2,RC4,IDEA"
     description: Weak cipher algorithms that should be reported, comma separated.

   DD_IAST_SECURITY_CONTROLS_CONFIGURATION:
     type: String
     default: ""
     description: |
        Allows you to specify custom sanitizers and validators that IAST should recognize when
        analyzing your application for security vulnerabilities.
        See the `Security Controls <https://docs.datadoghq.com/security/code_security/iast/security_controls>`_
        documentation for more information about this feature.

Test Visibility
---------------

.. ddtrace-configuration-options::

   DD_CODE_COVERAGE_FLAGS:
     type: String (comma-separated list)

     description: |
        Adds flags to uploaded code coverage reports for grouping and filtering. Separate flags with commas, for example
        ``DD_CODE_COVERAGE_FLAGS="type:unit-tests,jvm-21"``. Surrounding whitespace and empty entries are ignored;
        order and duplicate flags are preserved. Up to 32 flags are supported. If more are provided, the flags are
        omitted without canceling the report upload.

   DD_CIVISIBILITY_AGENTLESS_ENABLED:
     type: Boolean
     default: False

     description: |
        Configures the ``CIVisibility`` service to use a test-reporting ``CIVisibilityWriter``.
        This writer sends payloads for traces on which it's used to the intake endpoint for
        Datadog CI Visibility. If there is a reachable Datadog agent that supports proxying
        these requests, the writer will send its payloads to that agent instead.

     version_added:
        v1.12.0:

   DD_CIVISIBILITY_AGENTLESS_URL:
     type: String
     default: ""

     description: |
        Configures the ``CIVisibility`` service to send event payloads to the specified host. If unspecified, the host "https://citestcycle-intake.<DD_SITE>"
        is used, where ``<DD_SITE>`` is replaced by that environment variable's value, or "datadoghq.com" if unspecified.

     version_added:
        v1.13.0:

   DD_CIVISIBILITY_DYNAMIC_ATR_ENABLED:
     type: Boolean
     default: False

     description: |
        Enables dynamic, duration-based Auto Test Retries budgets. When enabled, the number of retries
        allowed for a test is determined by the duration of its initial attempt, using the same duration
        buckets as Early Flake Detection, instead of the flat per-test retry limit. Requires Auto Test
        Retries to be enabled by the backend.

     version_added:
        v4.15.0:

   DD_CIVISIBILITY_DYNAMIC_ATR_BUCKETS:
     type: String
     default: ""

     description: |
        Comma-separated list of five positive integers in ``[1, 20]`` overriding the five duration-based
        Auto Test Retries budgets (for the 5s, 10s, 30s, 5m, and >5m buckets respectively). When unset or
        empty, the Early Flake Detection retry settings from the backend are used. Only takes effect when
        ``DD_CIVISIBILITY_DYNAMIC_ATR_ENABLED`` is enabled.

     version_added:
        v4.15.0:

   DD_CIVISIBILITY_GIT_UNSHALLOW_ENABLED:
     type: Boolean
     default: True

     description: |
        When enabled, the pytest plugin may deepen shallow clones to fetch missing git history
        (for example running ``git fetch --deepen=1`` or ``git fetch --shallow-since="1 month ago"``).
        When disabled, no fetch is ever issued: the git metadata upload and any head-commit
        metadata use only the locally available history.

     version_added:
        v4.17.0:

   DD_CIVISIBILITY_GIT_UPLOAD_ENABLED:
     type: Boolean
     default: True

     description: |
        When enabled, the pytest plugin uploads git metadata (commit packfiles) to Datadog.
        When disabled, the upload is skipped entirely — useful to upload git metadata once per
        pipeline instead (for example with ``datadog-ci git-metadata upload`` in a single setup
        job, using the same repository URL and commit). The pull request merge-base is still
        computed from local history when possible.

     version_added:
        v4.17.0:

   DD_CIVISIBILITY_CODE_COVERAGE_ENABLED:
     type: Boolean
     default: None

     description: |
        Overrides per-test coverage collection for a pytest run. Set to ``true`` to collect coverage or
        ``false`` to disable it. When unset, this option does not override Test Impact Analysis settings.
        It does not change test skipping, Test Visibility, or separate coverage report uploads.

   DD_CIVISIBILITY_ITR_ENABLED:
     type: Boolean
     default: True

     description: |
        Controls Datadog `Test Impact Analysis <https://docs.datadoghq.com/tests/test_impact_analysis>`_
        (formerly Intelligent Test Runner). For pytest, setting this to ``false`` disables test skipping and,
        by default, per-test coverage collection without disabling Test Visibility. The plugin still fetches
        settings for other Test Optimization features.

     version_added:
        v1.13.0:

   DD_CIVISIBILITY_LOG_LEVEL:
      type: String
      default: "info"

      description: |
         Configures the ``CIVisibility`` service to replace the default Datadog logger's stream handler with one that
         only displays messages related to the ``CIVisibility`` service, at a level of or higher than the given log
         level. The Datadog logger's file handler is unaffected. Valid, case-insensitive, values are ``critical``,
         ``error``, ``warning``, ``info``, or ``debug``. A value of ``none`` silently disables the logger. Note:
         enabling debug logging with the ``DD_TRACE_DEBUG`` environment variable overrides this behavior.

      version_added:
         v2.5.0:

   DD_TEST_SESSION_NAME:
     type: String
     default: (autodetected)

     description: |
        Configures the ``CIVisibility`` service to use the given string as the value of the ``test_session.name`` tag in
        test events. If not specified, this string will be constructed from the CI job id (if available) and the test
        command used to start the test session.

     version_added:
        v2.16.0:

   DD_TEST_OPTIMIZATION_RUNTIME_TAGS:
     type: String
     default: ""

     description: |
        JSON object that overrides the detected operating system and Python runtime tags of test events and of the
        configurations sent to Datadog, for example ``{"os.version": "6.12.0"}``. Supported keys are
        ``os.platform``, ``os.architecture``, ``os.version``, ``runtime.name``, and ``runtime.version``. Pinning a
        value that changes between runs, such as the kernel version, keeps Test Impact Analysis able to use earlier
        coverage.

     version_added:
        v4.18.0:

   DD_CIVISIBILITY_RUM_FLUSH_WAIT_MILLIS:
     type: Integer
     default: 500

     description: |
        Configures how long, in milliseconds, the Selenium integration will wait after invoking the RUM flush function
        during calls to the driver's ``quit()`` or ``close()`` methods. This helps ensure that the call to the
        asynchronous function finishes before the driver is closed.

     version_added:
        v2.18.0:

   DD_CIVISIBILITY_USE_BETA_WRITER:
     type: Boolean
     default: False

     description: |
        Configures the ``CIVisibility`` service to use an alternative method for collecting and sending test spans.
        In this mode, the ``CIVisibility`` tracer is kept separate from the global ``ddtrace`` tracer, which helps avoid
        interference between test and non-test tracer configurations. This mode is currently experimental.

     version_added:
        v3.12.0:

   DD_PYTEST_USE_NEW_PLUGIN:
     type: Boolean
     default: True

     description: |
        Deprecated: this option no longer has any effect. The legacy ``pytest`` plugin
        (``ddtrace/contrib/internal/pytest``) has been removed, and the ``pytest`` plugin at
        ``ddtrace/testing/internal/pytest`` is always used. Setting this option emits a ``DDTraceDeprecationWarning``;
        remove the environment variable from your configuration.

     version_added:
        v4.3.0:

   DD_CIVISIBILITY_ENABLED:
     type: Boolean
     default: True

     description: |
        Allows the ``CIVisibility`` service to run and send traces to the Test Visibility product.

     version_added:
        v3.15.0:

   DD_AGENTLESS_LOG_SUBMISSION_ENABLED:
     type: Boolean
     default: False

     description: |
        When used with ``DD_CIVISIBILITY_AGENTLESS_ENABLED=true``, enables log submission from the
        ``ddtrace.testing`` pytest plugin directly to the Datadog logs intake. Log records emitted
        during tests are enriched with the active test span's ``dd.trace_id`` and ``dd.span_id``
        and forwarded as structured JSON. When using the Datadog Agent instead of agentless mode,
        set ``DD_LOGS_INJECTION=true`` to achieve the same result via the agent's intake.

     version_added:
        v4.8.0:

   DD_TEST_OPTIMIZATION_MANIFEST_FILE:
     type: String
     default: ""

     description: |
        Enables manifest mode for Bazel offline execution. When set to the path of a manifest
        file (or a Bazel rlocation), the ``CIVisibility`` service reads settings, known tests,
        and test management data from pre-fetched cache files inside ``.testoptimization/``
        instead of making HTTP requests to the Datadog backend. Test skipping is disabled
        unconditionally in this mode.

     version_added:
        v4.9.0:

   DD_TEST_OPTIMIZATION_PAYLOADS_IN_FILES:
     type: Boolean
     default: False

     description: |
        Enables payload-files mode for Bazel offline execution. When set to ``true``, test
        event, coverage, and telemetry payloads are written as JSON files to
        ``TEST_UNDECLARED_OUTPUTS_DIR/payloads/{tests,coverage,telemetry}/`` instead of
        being sent over HTTP. CI and Git tags can be provided via
        ``DD_TEST_OPTIMIZATION_ENV_DATA_FILE`` to avoid invoking the git CLI.

     version_added:
        v4.9.0:

   DD_TEST_OPTIMIZATION_ENV_DATA_FILE:
     type: String
     default: ""

     description: |
        Path to a JSON file containing CI and Git environment tags. Used in payload-files
        mode (``DD_TEST_OPTIMIZATION_PAYLOADS_IN_FILES=true``) to supply CI/Git metadata
        without invoking the git CLI. When no other CI provider is detected and this variable
        is unset, the provider name falls back to ``bazel``.

     version_added:
        v4.9.0:

Agent
-----

.. ddtrace-configuration-options::

   DD_AGENT_HOST:
     type: String

     default: |
        ``localhost``

     description: |
         The host name to use to connect the Datadog agent for traces. The host name
         can be IPv4, IPv6, or a domain name. If ``DD_TRACE_AGENT_URL`` is specified, the
         value of ``DD_AGENT_HOST`` is ignored.

         Example for IPv4: ``DD_AGENT_HOST=192.168.10.1``

         Example for IPv6: ``DD_AGENT_HOST=2001:db8:3333:4444:CCCC:DDDD:EEEE:FFFF``

         Example for domain name: ``DD_AGENT_HOST=host``

     version_added:
        v0.17.0:
        v1.7.0:

   DD_AGENTLESS_ENABLED:
     type: Boolean
     default: False

     description: |
         Submit data directly to the Datadog intake instead of through a Datadog Agent. This
         covers instrumentation telemetry, traces, Remote Configuration, Dynamic Instrumentation,
         OpenTelemetry metrics and logs, crash reports, Test Optimization and LLM Observability.

         ``DD_API_KEY`` must be set; enabling agentless submission without one raises an error at
         startup. ``DD_SITE`` selects the intake to submit to.

         The per-product settings ``DD_CIVISIBILITY_AGENTLESS_ENABLED`` and
         ``DD_LLMOBS_AGENTLESS_ENABLED`` default to this value and can each be set explicitly to
         override it for that product. An explicit ``OTEL_EXPORTER_OTLP_ENDPOINT``, or its signal-
         specific variants, likewise keeps OpenTelemetry data going to your own collector.

         Health metrics, profiling and tracer flares require an agent and thus have no effect
         in agentless mode.

     version_added:
        v4.15.0:

   DD_DOGSTATSD_URL:
     type: URL

     default: |
         ``unix:///var/run/datadog/dsd.socket`` if available
         otherwise ``udp://localhost:8125``

     description: |
         The URL to use to connect the Datadog agent for Dogstatsd metrics. The url can start with
         ``udp://`` to connect using UDP or with ``unix://`` to use a Unix
         Domain Socket.

         Example for UDP url: ``DD_DOGSTATSD_URL=udp://localhost:8125``

         Example for UDS: ``DD_DOGSTATSD_URL=unix:///var/run/datadog/dsd.socket``

   DD_PATCH_MODULES:
     description: |
         Override the modules patched for this execution of the program. Must be
         a list in the ``module1:boolean,module2:boolean`` format. For example,
         ``boto:true,redis:false``.

     version_added:
       v0.55.0: |
           Formerly named ``DATADOG_PATCH_MODULES``

   DD_SITE:
     default: datadoghq.com

     description: |
         Specify which site to use for uploading profiles and logs. Set to
         ``datadoghq.eu`` to use EU site.

   DD_TAGS:
     description: |
         Set global tags to be attached to every span. Value must be either comma and/or
         space separated. e.g. ``key1:value1,key2:value2,key3``, ``key1:value key2:value2 key3``
         or ``key1:value1, key2:value2, key3``. If a tag value is not supplied the value will
         be an empty string.

         OTLP export sends shared tags as resource attributes to reduce payload size.

     version_added:
       v0.38.0: Comma separated support added
       v0.48.0: Space separated support added

   DD_TRACE_AGENT_TIMEOUT_SECONDS:
     type: Float
     default: 2.0
     description: The timeout in float to use to connect to the Datadog agent.

   DD_TRACE_AGENT_URL:
     type: URL

     default: |
         ``unix:///var/run/datadog/apm.socket`` if available
         otherwise ``http://localhost:8126``

     description: |
           The URL to use to connect the Datadog agent for traces. The url can start with
           ``http://`` to connect using HTTP or with ``unix://`` to use a Unix
           Domain Socket.

           Example for http url: ``DD_TRACE_AGENT_URL=http://localhost:8126``

           Example for UDS: ``DD_TRACE_AGENT_URL=unix:///var/run/datadog/apm.socket``

Logs
----

.. ddtrace-configuration-options::

   DD_LOGS_INJECTION:
     type: Boolean
     default: True
     description: Enables :ref:`Logs Injection`. Supported values are ``false``, and ``true``.
     version_added:
       v0.51.0: |
         Added support for correlating traces to log using the builtin logger. This feature was disabled by default.
       v3.10.0: |
         The default value was changed to ``true``. This means that the tracer will inject trace context into logs when ``ddtrace-run`` or ``import ddtrace.auto`` is used.
         To disable this behavior, set ``DD_LOGS_INJECTION=false``.

   DD_LOGS_OTEL_ENABLED:
     type: Boolean
     default: False

     description: |
         When used with ``ddtrace-run`` this configuration enables support for exporting OTLP logs generated
         by the OpenTelemetry Logging API. Setting ``OTEL_LOGS_EXPORTER=otlp`` also enables this support, while
         ``OTEL_LOGS_EXPORTER=none`` disables it. If both environment variables are set,
         ``DD_LOGS_OTEL_ENABLED`` takes precedence. Install ``ddtrace[opentelemetry]`` to include the OTLP
         exporters and logging instrumentation. With OpenTelemetry 1.46 or newer, applications installing the
         exporters separately must also install ``opentelemetry-instrumentation-logging>=0.61b0``.

     version_added:
       v3.12.0: Adds support for submitting logs via an OTLP Exporter.

   DD_TRACE_DEBUG:
     type: Boolean
     default: False

     description: |
         Enables debug logging in the tracer.

         Can be used with `DD_TRACE_LOG_FILE` to route logs to a file.

         Takes precedence over ``DD_TRACE_LOG_LEVEL``.

     version_added:
       v0.41.0: |
           Formerly named ``DATADOG_TRACE_DEBUG``

   DD_TRACE_LOG_LEVEL:
     type: String
     default: None

     description: |
         Sets the log level for the ddtrace logger, overriding inheritance from the root logger.
         Valid values are ``NOTSET``, ``DEBUG``, ``INFO``, ``WARNING``, ``ERROR``, and ``CRITICAL``
         (case-insensitive). Setting NOTSET will cause the ddtrace logger to inherit from the root logger.
         ``DD_TRACE_DEBUG=true`` takes precedence over ``DD_TRACE_LOG_LEVEL``.

   DD_TRACE_LOG_FILE:
     description: |
         Directs `ddtrace` logs to a specific file. Note: The default backup count is 1. For larger logs, use with ``DD_TRACE_LOG_FILE_SIZE_BYTES``.
         To fine tune the logging level, use with ``DD_TRACE_LOG_FILE_LEVEL``.

   DD_TRACE_LOG_FILE_LEVEL:
     default: DEBUG

     description: |
         Configures the ``RotatingFileHandler`` used by the `ddtrace` logger to write logs to a file based on the level specified.
         Defaults to `DEBUG`, but will accept the values found in the standard **logging** library, such as WARNING, ERROR, and INFO,
         if further customization is needed. Files are not written to unless ``DD_TRACE_LOG_FILE`` has been defined.

   DD_TRACE_LOG_FILE_SIZE_BYTES:
     type: Int
     default: 15728640

     description: |
         Max size for a file when used with `DD_TRACE_LOG_FILE`. When a log has exceeded this size, there will be one backup log file created.
         In total, the files will store ``2 * DD_TRACE_LOG_FILE_SIZE_BYTES`` worth of logs.

   DD_TRACE_STARTUP_LOGS:
     type: Boolean
     default: True
     description: |
         Enable or disable start up diagnostic logging. When enabled, the tracer logs its configuration as a
         ``DATADOG TRACER CONFIGURATION`` JSON object at the ``INFO`` level, even when the `ddtrace` logger level is
         higher. The object includes the effective OpenTelemetry settings, keyed by the environment variables that
         set them, with OTLP header values redacted. The diagnostics check that the agent is reachable, which takes
         up to ``DD_TRACE_AGENT_TIMEOUT_SECONDS`` when the agent host does not answer.
     version_added:
       v4.18.0: The default changed from ``False`` to ``True``.

Sampling
--------

.. ddtrace-configuration-options::

   DD_SPAN_SAMPLING_RULES:
     type: string

     description: |
         A JSON array of objects. Each object must have a "name" and/or "service" field, while the "max_per_second" and "sample_rate" fields are optional.
         The "sample_rate" value must be between 0.0 and 1.0 (inclusive), and will default to 1.0 (100% sampled).
         The "max_per_second" value must be >= 0 and will default to no limit.
         The "service" and "name" fields can be glob patterns:
         "*" matches any substring, including the empty string,
         "?" matches exactly one of any character, and any other character matches exactly one of itself.

         **Example:** ``DD_SPAN_SAMPLING_RULES='[{"sample_rate":0.5,"service":"my-serv*","name":"flask.reque?t"}]'``

     version_added:
        v1.4.0:

   DD_SPAN_SAMPLING_RULES_FILE:
     type: string

     description: |
         A path to a JSON file containing span sampling rules organized as JSON array of objects.
         For the rules each object must have a "name" and/or "service" field, and the "sample_rate" field is optional.
         The "sample_rate" value must be between 0.0 and 1.0 (inclusive), and will default to 1.0 (100% sampled).
         The "max_per_second" value must be >= 0 and will default to no limit.
         The "service" and "name" fields are glob patterns, where "glob" means:
         "*" matches any substring, including the empty string,
         "?" matches exactly one of any character, and any other character matches exactly one of itself.

         **Example:** ``DD_SPAN_SAMPLING_RULES_FILE="data/span_sampling_rules.json"'``
         **Example File Contents:** ``[{"sample_rate":0.5,"service":"*-service","name":"my-name-????", "max_per_second":"20"}, {"service":"xy?","name":"a*c"}]``

     version_added:
        v1.4.0:

   DD_TRACE_RATE_LIMIT:
     type: int
     default: 100

     description: |
        Maximum number of traces per second to sample. Set a rate limit to avoid the ingestion volume overages in the case of traffic spikes. This configuration
        is only applied when client based sampling is configured, otherwise agent based rate limits are used.

     version_added:
        v0.33.0:
        v2.15.0: Only applied when DD_TRACE_SAMPLE_RATE, DD_TRACE_SAMPLING_RULES, or DD_SPAN_SAMPLING_RULE are set.
        v3.0.0: Only applied when DD_TRACE_SAMPLING_RULES or DD_SPAN_SAMPLING_RULE are set.

   DD_TRACE_SAMPLING_RULES:
     type: JSON array

     description: |
         A JSON array of objects. Each object must have a “sample_rate”, and the “name”, “service”, "resource", "tags", and "discard" fields are optional. The “sample_rate” value must be between 0.0 and 1.0 (inclusive).

         Setting "discard" to ``true`` on a rule fully drops a trace chunk the rule rejects, excluding it from client-side stats and the Agent.

         **Note** that with partial flushing enabled (the default), a chunk is matched against the trace's local root span as it stood when that chunk was flushed, so a rule keyed on data only available later in the request (e.g. a resolved HTTP route) may miss chunks flushed earlier in the same trace.

         **Example:** ``DD_TRACE_SAMPLING_RULES='[{"sample_rate":0.5,"service":"my-service","resource":"my-url","tags":{"my-tag":"example"}}]'``

         **Example (fully drop a noisy, unsampled endpoint):** ``DD_TRACE_SAMPLING_RULES='[{"sample_rate":0.0,"resource":"/health","discard":true}]'``

         **Note** that the JSON object must be included in single quotes (') to avoid problems with escaping of the double quote (") character.'

     version_added:
       v1.19.0: added support for "resource"
       v1.20.0: added support for "tags"
       v2.8.0: added lazy sampling support, so that spans are evaluated at the end of the trace, guaranteeing more metadata to evaluate against.
       v4.15.0: added support for "discard"

Feature Flagging
----------------

.. ddtrace-configuration-options::

   DD_FEATURE_FLAGS_ENABLED:
     type: Boolean
     default: True
     description: |
         Stable kill switch for Feature Flagging. When ``False``, the provider is
         disabled regardless of the configured source.

   DD_FEATURE_FLAGS_CONFIGURATION_SOURCE:
     type: String
     default: agentless
     description: |
         Selects where Feature Flagging loads Universal Flag Configuration from.
         Supported values are ``agentless`` (load directly from the Datadog CDN)
         and ``remote_config`` (deliver via the Datadog Agent's Remote
         Configuration). ``offline`` is reserved and currently unsupported; any
         unsupported value disables the provider without contacting either source.
         ``agentless`` requires ``DD_API_KEY`` unless
         ``DD_FEATURE_FLAGS_CONFIGURATION_SOURCE_AGENTLESS_BASE_URL`` is set;
         without either, provider initialization fails at once and evaluations
         return their default values.

   DD_FEATURE_FLAGS_CONFIGURATION_SOURCE_AGENTLESS_BASE_URL:
     type: String
     default: (none)
     description: |
         Overrides the Datadog-managed agentless Universal Flag Configuration
         endpoint, for local development or an operator-managed proxy. The URL must
         use HTTP or HTTPS. An origin or root URL receives the standard rules-based
         server path, so ``http://localhost:8080`` resolves to
         ``http://localhost:8080/api/v2/feature-flagging/config/rules-based/server``;
         a URL with a non-root path, such as
         ``https://ufc-proxy.internal.example.com/ufc``, is used verbatim as the
         exact endpoint. ``DD_API_KEY`` is never sent to a custom endpoint. Only
         applies when ``DD_FEATURE_FLAGS_CONFIGURATION_SOURCE`` is ``agentless``.
         See `Use a custom agentless endpoint <https://docs.datadoghq.com/feature_flags/concepts/configuration_sources/#use-a-custom-agentless-endpoint>`_.

   DD_FEATURE_FLAGS_CONFIGURATION_SOURCE_AGENTLESS_POLL_INTERVAL_SECONDS:
     type: Integer
     default: 30
     description: |
         The agentless Universal Flag Configuration polling interval in seconds,
         capped at one hour.

   DD_FEATURE_FLAGS_CONFIGURATION_SOURCE_AGENTLESS_REQUEST_TIMEOUT_SECONDS:
     type: Integer
     default: 5
     description: |
         The per-request timeout in seconds for agentless Universal Flag
         Configuration polls.

   DD_FEATURE_FLAGS_EXPOSURES_DATADOG_LOGGING_ENABLED:
     type: Boolean
     default: True
     description: |
         Controls whether feature flag exposure events are sent to Datadog. When
         ``False``, the provider sends no exposures to Datadog. It does not stop
         flag evaluation counts, which ``DD_FLAGGING_EVALUATION_COUNTS_ENABLED``
         controls. ``DD_FFE_INTAKE_ENABLED`` is a deprecated alias that will be
         removed in 5.0.0; when both are set, this setting takes precedence.

Other
-----

.. ddtrace-configuration-options::

   DD_INSTRUMENTATION_TELEMETRY_ENABLED:
     type: Boolean
     default: True

     description: |
         Enables sending :ref:`telemetry <Instrumentation Telemetry>` events to the agent.

   DD_TRACE_EXPERIMENTAL_FEATURES_ENABLED:
     type: string
     version_added:
       v3.2.0: Adds initial support and support for enabling experimental runtime metrics.
     default: ""

     description: |
         Enables support for experimental ddtrace configurations. The supported configurations are: ``DD_RUNTIME_METRICS_ENABLED``.

   DD_SUBPROCESS_SENSITIVE_WILDCARDS:
     type: String

     description: |
         Add more possible matches to the internal list of subprocess execution argument scrubbing. Must be a comma-separated list and
         each item can take `fnmatch` style wildcards, for example: ``*ssn*,*personalid*,*idcard*,*creditcard*``.

   DD_USER_MODEL_EMAIL_FIELD:
      type: String
      default: ""

      description: |
         Field to be used to read the user email when using a custom ``User`` model for the automatic login events. This field will take precedence over automatic inference.

      version_added:
         v1.15.0:

   DD_USER_MODEL_LOGIN_FIELD:
      type: String
      default: ""

      description: |
         Field to be used to read the user login when using a custom ``User`` model for the automatic login events. This field will take precedence over automatic inference.
         Please note that, if set, this field will be used to retrieve the user login even if ``DD_APPSEC_AUTOMATED_USER_EVENTS_TRACKING`` is set to ``safe`` and,
         in some cases, the selected field could hold potentially private information.

      version_added:
         v1.15.0:

   DD_USER_MODEL_NAME_FIELD:
      type: String
      default: ""

      description: |
         Field to be used to read the user name when using a custom ``User`` model for the automatic login events. This field will take precedence over automatic inference.

      version_added:
         v1.15.0:

   DD_TRACE_BAGGAGE_TAG_KEYS:
      type: String
      default: "user.id,account.id,session.id"

      description: |
          A comma-separated list of baggage keys, sent via HTTP headers, to automatically tag as baggage.<key> on the local root span.
          Only baggage extracted from incoming headers is supported. Baggage set via ``Context.set_baggage_item(..., ...)`` is not included. Keys must have non-empty values.
          Set to * to tag all baggage keys (use with caution to avoid exposing sensitive data). Set to an empty string to disable the feature.

      version_added:
         v3.6.0:

.. _Unified Service Tagging: https://docs.datadoghq.com/getting_started/tagging/unified_service_tagging/

.. _Configure the Datadog Tracing Library: https://docs.datadoghq.com/tracing/trace_collection/library_config/


Profiling
---------

.. ddtrace-envier-configuration:: ddtrace.internal.settings.profiling:ProfilingConfig
   :recursive: true


Dynamic Instrumentation
-----------------------

.. ddtrace-envier-configuration:: ddtrace.internal.settings.dynamic_instrumentation:DynamicInstrumentationConfig


Exception Replay
----------------

.. ddtrace-envier-configuration:: ddtrace.internal.settings.exception_replay:ExceptionReplayConfig


Code Origin
-----------

.. ddtrace-envier-configuration:: ddtrace.internal.settings.code_origin:CodeOriginConfig
  :recursive: true


Live Debugging
--------------

.. ddtrace-envier-configuration:: ddtrace.internal.settings.live_debugging:LiveDebuggerConfig

Error Tracking
--------------
.. ddtrace-configuration-options::
  DD_ERROR_TRACKING_HANDLED_ERRORS:
      type: String
      default: ""

      description: |
          Report automatically handled errors to Error Tracking.
          Handled errors are also attached to spans through span events.

          Possible values are: ``user|third_party|all``. Report handled exceptions
          of user code, third party packages or both.

  DD_ERROR_TRACKING_HANDLED_ERRORS_INCLUDE:
      type: String
      default: ""

      description: |
          Comma-separated list of Python modules for which we report handled errors.
