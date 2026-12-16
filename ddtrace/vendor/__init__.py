"""
ddtrace.vendor
==============
Install vendored dependencies under a different top level package to avoid importing `ddtrace/__init__.py`
whenever a dependency is imported. Doing this allows us to have a little more control over import order.


Dependencies
============

dogstatsd
---------

Website: https://datadogpy.readthedocs.io/en/latest/
Source: https://github.com/DataDog/datadogpy
Version: 8e11af2 (0.39.1)
License: Copyright (c) 2020, Datadog <info@datadoghq.com>

Notes:
  `dogstatsd/__init__.py` includes a copy of the datadogpy license.
  Only `datadog.dogstatsd` module was vendored to avoid unnecessary dependencies.
  `datadog/util/compat.py` was copied to `dogstatsd/compat.py`
  `datadog/util/format.py` was copied to `dogstatsd/format.py`
  `dogstatsd/__init__.py` initializes `base.log` with our rate limited logger: this used to be a
  module hook registered from here, which installed the module watchdog process-wide whenever
  any vendored package was imported.
  removed type imports
  removed unnecessary compat utils
  container.py local patches vs upstream 0.52.1:
    - class renamed Cgroup → ContainerID (base.py compat)
    - _read_cgroup_path: returns raw container ID without ci- prefix, for
      backward compatibility with Agents older than 7.51; upstream returns
      ci-<id>. Upstream PR pending to land this fix in datadogpy.
    - _get_cgroup_from_inode: lstrip("/") instead of != "/" check, to prevent
      os.path.join from discarding the mount prefix for absolute node paths.
      Upstream PR pending to land this fix in datadogpy.
    - _get_cgroup_from_inode: wrapped in try/except for safety.
    - __init__: tries _read_cgroup_path first, uses inode only as fallback
      when path returns None and not in host namespace. Upstream checks
      namespace first and skips _read_cgroup_path entirely when not host.


sqlcommenter
------------

Source: https://github.com/open-telemetry/opentelemetry-sqlcommenter/blob/2f8841add68358069ebf1c0ee560ab3e98a59aa9/python/sqlcommenter-python/opentelemetry/sqlcommenter/__init__.py
License: Apache License 2.0


packaging
---------

Source: https://github.com/pypa/packaging
Version: 17.1
License: Apache License 2.0

Notes:
  - We only vendor the packaging.version sub-module as this is all we currently
    need.
  - [06/2025] Added specifiers.py code to the already vendored packaging module


python-jsonpath
---------

Source: https://github.com/jg-rp/python-jsonpath
Version: 2.2.1
License: MIT

Notes:
  - Used by botocore payload tagging. Replaced jsonpath-ng, which required ply
    (end-of-life 12/2025, CVE-2025-56005); both were removed.
  - Copied from the python_jsonpath-2.2.1-py3-none-any.whl wheel. No runtime
    dependencies; the optional regex/iregexp_check imports are guarded upstream.
  - Didn't copy: cli.py, __main__.py. Rewrote "from jsonpath.x" imports as relative.


otel_exporters
--------------

Source: https://github.com/open-telemetry/opentelemetry-python/tree/3838fe8af0d5e4a557df9db8f07f489b2f143926/exporter
Version: 1.46.1
License: Apache License 2.0 (see otel_exporters/LICENSE)

Notes:
  - HTTP/gRPC metrics and logs exporters, shared exporter helpers and the HTTP
    transport interface are vendored. SDK and proto-common encoders remain external
    dependencies. This copy requires Python 3.10+ and matched SDK/proto-common 1.46.1.
  - HTTP uses ddtrace's HTTPClient with stdlib SSL for custom certificates. gRPC
    uses grpclib with synchronous, fork-safe lifecycle handling.
  - Custom-certificate HTTP requests reject redirects. gRPC bounds outstanding DNS
    workers and resets capacity after fork; OS DNS calls cannot be cancelled or joined.
  - DNS workers intentionally bypass ddtrace's join-before-fork thread lifecycle so
    a stalled resolver cannot block fork; queued resolution work is never created.
  - Direct synchronous gRPC export inside an active asyncio loop returns failure.
    Use SDK background exporting; offload explicit force_flush/collect with asyncio.to_thread.
  - Keep exporter traffic outside application tracing and context propagation,
    including custom TLS connections and tasks on the private gRPC loop.
  - Transport changes live in HTTP _transport/_common and the grpc package. Upstream owns
    encoding, batching, compression, and retry policy; keep upgrades close to it.
    Keep lifecycle signatures compatible with the supported external SDK versions.
  - Exporter selection and Datadog telemetry stay outside the vendored package.
    Do not introduce mandatory requests or grpcio dependencies.
  - Preserve upstream credential-provider contracts through the optional installed
    upstream exporters; their Session/ChannelCredentials objects are transport-specific.
  - When upgrading, copy both protocols from the same release and retain the
    license, version modules, and upstream formatting. Review Python support,
    SDK/proto-common requirements, and optional transport fallbacks together.
  - Discover exporter tests with scripts/run-tests --list
    tests/opentelemetry/test_upstream_exporters.py, then run the selected hashes.
    Cover configuration, retries, TLS, forks, and shutdown without requests/grpcio.
  - Upstream credential-provider hooks use os.environ and stay outside ddtrace's
    configuration registry.


xmltodict
---------

Source: https://github.com/martinblech/xmltodict
Version: 0.14.2
License: MIT

Notes:
  - The source were largely modified to keep only the parse function with default parameters.

"""
