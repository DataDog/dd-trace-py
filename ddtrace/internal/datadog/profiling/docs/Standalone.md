# Standalone native profiler builds

`ddtrace-native` builds the native profiler and libdatadog FFI. Run standalone builds and native tests
from the producer source tree, using the same revision as the wheel under test. There is no standalone
FFI build in dd-trace-py. See [Testing](Testing.md) for how to run the Python integration tests against
an installed wheel. The optional native heap-gotter remains a separate Cargo crate in `src/native_heap_gotter`.

The producer is [DataDog/datadog-apm-python](https://github.com/DataDog/datadog-apm-python),
under `packages/ddtrace-native/`. Select the `ddtrace-native/v<version>` tag matching
`python -m pip show ddtrace-native`, or `ddtrace-native-serverless/v<version>` for that flavor.
Follow the package [build instructions](https://github.com/DataDog/datadog-apm-python/blob/main/packages/ddtrace-native/README.md)
from that checked-out revision. Its `scripts/check-native-profiling.sh` accepts `plain`,
`safety`, `thread`, `valgrind`, and `clang-tidy` modes; use the prerequisites documented there.
