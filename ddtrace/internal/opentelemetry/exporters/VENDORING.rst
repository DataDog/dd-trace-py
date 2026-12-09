Vendored OpenTelemetry exporters
===============================

Source, version, license, and local changes are recorded alongside the other
vendored packages in ddtrace/vendor/__init__.py.

When upgrading, copy the HTTP and gRPC metrics/logs exporters from the same upstream
release and retain their license, version modules, and formatting. Keep transport
changes in the HTTP common module and gRPC exporter; preserve upstream encoding,
batching, and retry behavior. Selection and Datadog telemetry stay outside this copy.

Review Python support, SDK/proto-common requirements, and transport capabilities
together. Installing ddtrace[opentelemetry] must not require requests, grpcio, or
upstream transport exporters. Keep optional compatibility fallbacks in selection.

Use scripts/run-tests --list tests/opentelemetry/test_upstream_exporters.py to find
the exporter environments, then scripts/run-tests --venv <hash> to run them. Check
both protocols and signals, configuration, retries, TLS, forks, and shutdown against
the supported SDK versions, with requests and grpcio absent.
