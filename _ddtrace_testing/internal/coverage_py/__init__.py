"""The coverage.py side of Test Optimization.

Test Optimization reuses a coverage.py session to report the code coverage percentage and to upload LCOV reports.
This package holds the logic and the state of that: the coverage instance, report generation, LCOV report
conversion and the helpers that tell whether pytest-cov or `coverage run` owns the session. It is unrelated to
the line coverage collector in `ddtrace.internal.coverage`.

The coverage.py integration (`ddtrace.contrib.internal.coverage`) only patches `Coverage.report` on top of this
package. Nothing here imports `ddtrace.contrib`, so loading it does not load the tracer.


Extracted from dd-trace-py (``ddtrace/testing/internal/coverage_py/__init__.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""
