# Standalone native profiler builds

`ddtrace-native` builds the native profiler and libdatadog FFI. Run standalone builds and native tests
from the producer source tree, using the same revision as the wheel under test. There is no standalone
FFI build in dd-trace-py. See [Testing](Testing.md) for how to run the Python integration tests against
an installed wheel. The optional native heap-gotter remains a separate Cargo crate in `src/native_heap_gotter`.
