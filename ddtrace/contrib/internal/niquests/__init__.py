"""
The niquests__ integration traces HTTP requests made with the ``niquests``
library, from both ``niquests.Session`` and ``niquests.AsyncSession``.

Enabling
~~~~~~~~

The ``niquests`` integration is enabled automatically when using
:ref:`ddtrace-run<ddtracerun>` or :ref:`import ddtrace.auto<ddtraceauto>`.

Alternatively, use :func:`patch()<ddtrace.patch>` to manually enable the integration::

    from ddtrace import patch
    patch(niquests=True)

    # use niquests like usual


Configuration
~~~~~~~~~~~~~

Use the following environment variables to configure the integration:

``DD_NIQUESTS_SERVICE``
   The service name for ``niquests`` requests. By default, requests inherit the
   service name from their parent span.

``DD_NIQUESTS_DISTRIBUTED_TRACING``
   Whether to inject distributed tracing headers into requests. Defaults to
   ``True``.

``DD_NIQUESTS_SPLIT_BY_DOMAIN``
   Whether to use the request domain as the service name. Defaults to
   ``False``.

:ref:`Headers tracing <http-headers-tracing>` is supported for this integration.

:ref:`HTTP Tagging <http-tagging>` is supported for this integration.

Each request, including each redirect hop, produces one span that ends when the
response headers are received. With ``multiplexed=True``, a request whose
response is still pending when ``send`` returns produces a span without an HTTP
status code, because reading the status would wait for the response. OCSP and
CRL revocation checks that ``niquests`` performs while connecting are traced as
child spans of the request that triggered them.

.. __: https://niquests.readthedocs.io/
"""
