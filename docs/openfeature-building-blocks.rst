Feature Flag building blocks
===========================

Portable configuration
----------------------

``configuration_from_string()`` parses a versioned portable configuration wire
containing base64 protobuf rules, JSON precomputed assignments, or both.
It returns an immutable ``FlagsConfiguration``
without registering a provider, changing process-global flags, or starting a
configuration source or tracking writer. It does not accept raw UFC JSON.

.. code-block:: python

    from ddtrace.openfeature import configuration_from_string, configuration_to_string

    configuration = configuration_from_string(wire)
    if configuration.rules is None and configuration.precomputed is None:
        raise ValueError("No usable configuration")
    portable_wire = configuration_to_string(configuration)

Rules retain their original protobuf bytes, optional ``fetchedAt`` timestamp,
and ETag. Precomputed assignments retain their original JSON response, optional
context binding, and retrieval metadata. Plaintext and salted SHA-256 flag-map
keys are supported. Invalid input returns fixed ``configuration_error``,
``rules_error``, or ``precomputed_error`` diagnostics without including input
values. A malformed capability does not discard a valid sibling. Malformed
individual assignments remain flag-scoped errors. Unknown capabilities are
not decoded or serialized. Dependent-flag traces are preserved, but flagged as
unsupported rather than silently omitted from evaluation or tracking.

``get_precomputed_context(configuration)`` returns a detached OpenFeature
``EvaluationContext`` when the assignments have a context binding, or ``None``
otherwise. An explicit empty binding is distinct from an absent binding.

An unsupported flag is a flag-scoped evaluation error, not a missing flag or a
reason to discard valid siblings. The initial shared Rust decoder supports the
existing evaluator's operators; it does not yet support hashed comparisons,
prefix/suffix comparisons, nested attribute paths, explicit targeting-key
conditions, the reserved ``id`` attribute, or attribute-based sharding.

Standalone rules fetch
---------------------

``fetch_rules_configuration()`` makes one bounded request and returns the same
immutable configuration. It does not register a provider or start polling.

.. code-block:: python

    from ddtrace.openfeature import fetch_rules_configuration

    configuration = fetch_rules_configuration(env="production", api_key=api_key)

Server distribution is the default and requires ``api_key``. To fetch rules
that can be forwarded to clients, set ``distribution_channel="client"`` and
provide ``client_token`` instead. Never forward server-distributed rules to a
browser or mobile client. Credentials from the other channel are rejected.

``site`` defaults to ``datadoghq.com``; ``timeout_ms`` defaults to 5000 and covers
the request and response body. Redirects are not followed and there are no
automatic retries or conditional-cache requests. HTTP failures include a
``status`` on ``ConfigurationFetchError``. Its fixed ``code`` distinguishes
invalid options, timeout, transport, HTTP, invalid response, and decode failures.

``flag_selection={"tags": ["team:checkout"], "key_patterns": ["checkout-*"]}``
selects matching flags. Values are trimmed, deduplicated, UTF-8 sorted, and
limited to 31 entries per list and 200 bytes per value. Malformed, over-limit,
or URL-overflow selections are not sent; the SDK logger reports the drop.
A backend-ignored selection also produces a fixed diagnostic. Filtering is
not an access-control boundary. Unselected flags are absent, so select every
flag the consumer needs.

Standalone precomputed fetch
----------------------------

``fetch_precomputed_configuration()`` sends one bounded request for assignments
for an OpenFeature ``EvaluationContext``. It does not start a provider, polling,
or tracking. Client distribution must be explicit; API keys are not accepted.

.. code-block:: python

    from ddtrace.openfeature import fetch_precomputed_configuration

    configuration = fetch_precomputed_configuration(
        distribution_channel="client",
        client_token=client_token,
        env="production",
        context=context,
        client_fingerprint=browser_fingerprint,
    )

Pass the target client's fingerprint unchanged from its SDK getter. The helper
uses it locally to validate response compatibility; it does not forward a
capability header. Unknown capabilities are ignored. A capable client can still
receive plaintext. Fingerprints and flag filtering are not authorization controls.

The returned snapshot binds a detached copy of the context, without the reserved
assignment token. Attributes must be plain JSON values; convert dates to strings.
Context integers must be exactly representable by JavaScript numbers. Use
``targeting_key``, not an attribute named ``targetingKey``, for the subject key.
``site``, ``application_id``, ``flag_selection``, ``timeout_ms``, and ``logger``
control the request. Selection diagnostics follow the rules-fetch helper.
Retrieval time is captured before the request, and an ETag is retained when present.

``experimentation_opt_out_mode`` accepts ``disabled`` (default), ``immediate``,
or ``future_experiments_only``. An effective opt-out requires a valid timestamp
and a matching acknowledgement in the response. The receiving provider must
use the same policy; the Python core provider currently uses disabled mode.

Local precomputation
--------------------

``precompute_configuration()`` resolves rules once for a context and returns a
precomputed-only configuration. It uses the same native evaluator as local
provider reads and performs no requests, provider registration, or tracking.

.. code-block:: python

    from ddtrace.openfeature import precompute_configuration, configuration_to_string

    precomputed = precompute_configuration(
        rules_configuration,
        context,
        client_fingerprint=browser_fingerprint,
        flag_selection={"key_patterns": ["checkout-*"]},
    )
    wire = configuration_to_string(precomputed)

Omit ``client_fingerprint`` for plaintext keys. A fingerprint that advertises
supported salted SHA-256 keys enables that encoding with a fresh random salt.
Use client-distributed source rules before forwarding results to clients.
Applications control which flags and context they expose; encoding and filtering
are not authorization.

Selection supports whole-key matching with ``*`` only. Tags, malformed patterns,
and over-limit lists raise ``ConfigurationPrecomputeError`` with
``code="invalid_options"``. Omitted or empty patterns select all flags.
Disabled flags, no-assignment results, and failed flags remain absent: no code
defaults are invented. ``on_evaluation_error`` receives each failed flag's
``flag_key`` and ``error_code`` after the batch completes. Callback exceptions
propagate. Invalid inputs produce fixed, sanitized top-level errors.

The output binds a detached context without the reserved assignment token,
retains successful assignment metadata, and does not copy the source ETag.
Recompute when the context or rules change. The current native evaluator supports
only ``experimentation_opt_out_mode="disabled"`` for local precomputation;
other modes are rejected rather than ignored.

Local evaluation
----------------

``DatadogCoreProvider`` owns one immutable configuration and evaluates using
each call's context. It starts no sources, polling, or event writers and has
no hooks unless supplied explicitly.

Rules and precomputed configurations are supported. For mixed configurations,
matching precomputed assignments take precedence; rules are used when the
precomputed context or experimentation opt-out policy does not match. Once a
precomputed snapshot is selected, a missing or invalid flag does not fall back
to rules. Context matching is exact, including nested values, except for the
reserved assignment token. Object results are detached for each evaluation.

The provider currently uses the disabled experimentation opt-out policy. A
precomputed response that acknowledges immediate or future-experiment opt-out
cannot be evaluated with that policy: it returns ``INVALID_CONTEXT`` or uses
rules when they are present. Missing flags return ``FLAG_NOT_FOUND``; malformed
assignments return ``PARSE_ERROR``; incompatible typed reads and numeric overflow
return ``TYPE_MISMATCH``. Floating-point reads also reject nonzero underflow and
inexact integral conversions; integer reads preserve exact integer assignments.
Unmatched snapshots do not grant full-data telemetry
consent.

.. code-block:: python

    from openfeature import api
    from openfeature.evaluation_context import EvaluationContext
    from ddtrace.openfeature import DatadogCoreProvider, configuration_from_string

    provider = DatadogCoreProvider(configuration_from_string(wire))
    api.set_provider(provider)
    enabled = api.get_client().get_boolean_value(
        "checkout-enabled", False, EvaluationContext(targeting_key="user-42")
    )

Use ``api.set_provider_and_wait()`` on OpenFeature versions where registration
is asynchronous. Provider initialization performs no configuration request.
The SDK's asynchronous evaluation methods delegate to the same local resolver.

Fetch refreshes separately, then call ``provider.set_configuration(next_config)``.
An invalid replacement raises without changing the active configuration. A
successful replacement emits the configuration-changed event after publication.
``get_configuration()`` returns the active immutable value. Provider shutdown
releases that reference but does not shut down caller-supplied hooks or writers.

Optional tracking
-----------------

``create_datadog_tracking_hooks()`` creates a caller-owned group. It starts no
writers and registers no hooks until the application takes those steps.

.. code-block:: python

    from ddtrace.openfeature import create_datadog_tracking_hooks

    tracking = create_datadog_tracking_hooks()
    tracking.initialize()
    provider = DatadogCoreProvider(configuration, hooks=tracking.hooks)
    api.set_provider(provider)
    try:
        enabled = api.get_client().get_boolean_value("checkout-enabled", False, context)
    finally:
        api.shutdown()
        tracking.shutdown()

Set ``exposure_logging=False`` or ``evaluation_logging=False`` to omit either
hook. Register the group once on its core provider, not globally or again on
the client. Use a separate group for an independent provider/domain.

The group owns separate instances of the existing exposure and evaluation
writers and sends through the configured Datadog Agent's EVP proxy. It does
not start a configuration source or use direct-intake credentials. Exposure
deduplication commits only after a successful evaluation; later hook errors
do not consume the exposure. Evaluation aggregation, bounded queueing, and
full-data/protected-mode policy reuse the existing writer and hook.
Exposure buffer overflow drops the new event instead of flushing synchronously
on the evaluation thread.

Changed rules permit another exposure even when assignment identifiers stay the
same. Changes only to retrieval metadata or the build timestamp preserve deduplication.

Initialize tracking after a worker fork. An initialized group cannot be reused
in a child process; create a new group there. Shutdown is idempotent and final
for that group, performs bounded joins, and does not stop another provider's
writers. Provider shutdown alone does not shut down tracking.
