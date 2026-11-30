Feature Flag building blocks
===========================

Portable configuration
----------------------

``configuration_from_string()`` parses a versioned portable configuration wire
containing base64 protobuf rules. It returns an immutable ``FlagsConfiguration``
without registering a provider, changing process-global flags, or starting a
configuration source or tracking writer. It does not accept raw UFC JSON.

.. code-block:: python

    from ddtrace.openfeature import configuration_from_string, configuration_to_string

    configuration = configuration_from_string(wire)
    if configuration.rules is None:
        raise ValueError(configuration.configuration_error or configuration.rules_error)
    portable_wire = configuration_to_string(configuration)

Rules retain their original protobuf bytes, optional ``fetchedAt`` timestamp,
and ETag. Invalid input returns fixed ``configuration_error`` or ``rules_error``
diagnostics, without including input values. Unknown sibling capabilities are
not decoded or serialized. Only rules configurations are supported here.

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
