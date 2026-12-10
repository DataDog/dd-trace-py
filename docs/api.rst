***
API
***

Tracing
=======

.. py:module:: ddtrace

.. automodule:: ddtrace.auto

.. autofunction:: ddtrace.patch

.. autoclass:: ddtrace.trace.Tracer
    :members:
    :exclude-members: context_provider

.. autoclass:: ddtrace.trace.Span
    :members:

    .. autoattribute:: context

.. autoclass:: ddtrace.trace.Context
    :members:
    :undoc-members:
    :inherited-members:

.. autoclass:: ddtrace.propagation.http.HTTPPropagator
    :members:

.. automodule:: ddtrace.opentelemetry
    :members:


Runtime Metrics
===============

.. autoclass:: ddtrace.runtime.RuntimeMetrics
    :members:


Dynamic Instrumentation
=======================

.. automodule:: ddtrace.debugging
    :members:


Source Code Integration
=======================

.. automodule:: ddtrace.sourcecode
    :members:
