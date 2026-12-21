.. _fuzzing_guidelines:

Native Profiler Fuzzing
=======================

The echion stack unwinding library and its libFuzzer harnesses are developed
with ``ddtrace-native``. Build and run those harnesses from the producer
repository, using the native source revision that corresponds to the wheel you
are testing.
The dd-trace-py checkout does not build or register the native profiler fuzzers.

For testing the Python profiler with the installed extensions, see the
`profiler testing guide <https://github.com/DataDog/dd-trace-py/tree/main/ddtrace/internal/datadog/profiling/docs/Testing.md>`_.

The producer sources live in
`DataDog/datadog-apm-python <https://github.com/DataDog/datadog-apm-python/tree/main/packages/ddtrace-native>`_,
under ``src/_ddtrace_native/profiling/stack/fuzz/``. The harness CMake files move
with those sources. The producer owns building, uploading, and registering
continuous fuzzers; running its standalone native-test script does not perform
that registration.
