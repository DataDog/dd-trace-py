Manual tracing registration
===========================

Measure process startup through ``import ddtrace.contrib`` with normal global
tracer initialization and with ``_DD_GLOBAL_TRACER_INIT=false``. Both cases
activate manual tracing subscribers. The deferred case does not start products.

Run both configurations against an explicit source baseline::

    scripts/run-benchmarks --scenario manual_tracing_registration \
        --baseline DataDog/dd-trace-py@<baseline-sha>

The measurements include interpreter startup and process shutdown. They do not
isolate listener registration or measure request and exception dispatch. This
scenario is manual until measured SLOs and ownership are registered for CI.
