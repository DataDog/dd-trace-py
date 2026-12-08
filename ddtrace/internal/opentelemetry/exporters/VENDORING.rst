Vendored OpenTelemetry exporters
===============================

The HTTP and gRPC metrics/logs exporters in ddtrace/vendor/otel_exporters come from
OpenTelemetry Python 1.41.1, commit 760e0248edbd01ae817941c1dfa61c07241b0727.
The upstream package version modules and Apache-2.0 LICENSE are retained.

`Upstream source <https://github.com/open-telemetry/opentelemetry-python/tree/760e0248edbd01ae817941c1dfa61c07241b0727/exporter>`_

Keep the upstream exporter logic intact where possible. The adapters in
ddtrace/internal/opentelemetry/exporters/adapters replace requests and grpcio with
ddtrace's HTTP client and grpclib. Keep exporter selection, configuration, and
Datadog telemetry outside the vendored package.
Installing ddtrace[opentelemetry] must not require requests, grpcio, or the upstream
transport exporter packages.

Upgrading
---------

* Copy the HTTP and gRPC metrics/logs exporters from the same upstream release.
  Retain their license and version modules, and update the source version and commit
  above. Keep upstream formatting to make future comparisons straightforward.
* Route transport imports through adapters and keep other changes small. Adapt the
  transport boundary as upstream evolves instead of duplicating exporter behavior.
* Check the supported Python versions and SDK/proto-common requirements together.
  Review transport capabilities and keep any optional upstream fallback in the
  selection layer; never add mandatory requests or grpcio dependencies.
* Use scripts/run-tests --list tests/opentelemetry/test_upstream_exporters.py to find
  the exporter environments, then run them with scripts/run-tests --venv <hash>.
  Cover both protocols and signals, configuration, retries, TLS, fork safety, and
  shutdown. Verify that exports work without requests, grpcio, or upstream transport
  exporters installed, and check compatibility with the supported SDK versions.
