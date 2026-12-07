Vendored OpenTelemetry exporters
===============================

The metrics and logs exporters in ddtrace/vendor/otel_exporters copy
opentelemetry-exporter-otlp-proto-http and opentelemetry-exporter-otlp-proto-grpc
1.41.1, commit 760e0248edbd01ae817941c1dfa61c07241b0727. The original Apache-2.0
license and package version modules are retained. This baseline supports Python 3.9;
the upstream 1.42 and later packages require Python 3.10.

Installation does not require requests, grpcio, or either upstream transport exporter
package. The OpenTelemetry SDK, proto-common encoders, protobuf messages, and
Google common protos remain dependencies. grpclib provides HTTP/2 for gRPC.
The activation policy and Datadog telemetry wrapper live outside the copied code.
Discovery selects an available vendored or installed upstream exporter before one
cached subclass adds telemetry, validated compression settings, and HTTP markers.
Activation uses the upstream SDK requirement (~=1.41.1); the 1.46.1 tests exercise
exporter compatibility only, since later SDKs also changed logging setup.

Reproducing and upgrading
------------------------

upstream.manifest.json records the repository, package versions, tag, full commit,
source paths, original and adapted SHA-256 hashes, dependencies, and local patches.
upstream.delta.patch records every change to the copied source. vendor_sync.py
reads immutable Git blobs, rewrites imports, applies the explicit manifest patches,
and rejects additional non-import changes or unadapted exporter dependencies.

With a local upstream checkout at the recorded commit, run from this repository::

    python ddtrace/internal/opentelemetry/exporters/vendor_sync.py --source /path/to/upstream --refresh
    python ddtrace/internal/opentelemetry/exporters/vendor_sync.py --source /path/to/upstream --check

To upgrade, update the version, tag, commit, and dependency requirements together.
Review the source inventory and upstream release changes, refresh the copy, inspect
the complete delta, and run the dedicated opentelemetry_exporters test suite against
the baseline SDK and the newest supported SDK. Do not format the copied files;
the canonical vendor directory is excluded from repository formatting.

Documented delta
----------------

* Imports of requests and grpcio (including generated gRPC stubs) point to the narrow
  transport adapters in _adapters. threading uses ddtrace's cached original module
  so exporter shutdown also works while modules are being unloaded.
* The only functional source patch forwards the existing gRPC exporter shutdown
  timeout to the synchronous grpclib channel adapter. Upstream otherwise owns
  serialization, temporality, batching, compression, retry policy, and shutdown state.
* HTTP uses the shared native HTTPClient with connection pooling and transport retries
  disabled. Explicit custom CA or client certificate options use Python's SSL/urllib
  transport, which does not pool connections. Trust comes from the system CA store,
  rather than requests' certifi bundle. Both transports honor standard proxy settings.
* gRPC uses grpclib channels and locally constructed unary-unary stubs. Its errors and
  RetryInfo details are translated into the surface expected by the upstream exporter.
  The adapter owns synchronous execution, fork reset, and transport cleanup.
* grpclib does not support gRPC compression or proxies. Unsupported channel options
  raise NotImplementedError. The standard primary_user_agent option is accepted,
  but the wire User-Agent identifies grpclib. These limits must be considered by
  the activation policy; they must never introduce mandatory grpcio dependencies.
* A requests-specific session provider or grpcio-specific credential provider cannot
  be used with these adapters. Activation can use the original exporter only when
  the application already installed it; ordinary installation does not pull it in.

Parity is measured against 1.41.1, not the newest release. In particular, this copy
retains 1.41.1's HTTP retry policy (408 and 5xx); newer upstream releases changed the
retry statuses and added Retry-After handling. Keep behavioral backports explicit
in the manifest and full delta rather than hiding them in import substitutions.

Validation
----------

The dedicated suite tests real loopback exports for metrics and logs over both
protocols, retries/reconnection, metric batch splitting, gzip, TLS/client certificates,
active asyncio loops, bounded channel shutdown, connection reuse, and provenance.
Its locked environments cover SDK/proto-common 1.41.1 and 1.46.1 and exclude requests,
grpcio, and the upstream transport exporter distributions. It asserts their absence.

References
----------

* `Pinned upstream source <https://github.com/open-telemetry/opentelemetry-python/tree/760e0248edbd01ae817941c1dfa61c07241b0727/exporter>`_
* `HTTP retry policy <https://github.com/open-telemetry/opentelemetry-python/blob/760e0248edbd01ae817941c1dfa61c07241b0727/exporter/opentelemetry-exporter-otlp-proto-http/src/opentelemetry/exporter/otlp/proto/http/_common/__init__.py>`_
* `Later upstream HTTP transport boundary <https://github.com/open-telemetry/opentelemetry-python/blob/3838fe8af0d5e4a557df9db8f07f489b2f143926/exporter/opentelemetry-exporter-http-transport/src/opentelemetry/exporter/http/transport/_base.py>`_
