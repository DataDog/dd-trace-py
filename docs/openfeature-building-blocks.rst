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
