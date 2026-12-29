import json

import urllib3

from ddtrace.contrib.internal.urllib3.patch import patch
from ddtrace.contrib.internal.urllib3.patch import unpatch
from ddtrace.internal.constants import OTLP_HTTP_EXPORT_HEADER
from ddtrace.internal.constants import OTLP_HTTP_EXPORT_HEADER_VALUE
from tests.contrib.config import HTTPBIN_CONFIG
from tests.datastreams.utils import record_http_checkpoints
from tests.utils import override_config


URL = "http://{host}:{port}/headers".format(**HTTPBIN_CONFIG)
HEADER = "Dd-Pathway-Ctx-Base64"


def get(pool, headers=None):
    return json.loads(pool.request("GET", URL, headers=headers).data)["headers"]


def test_calls_are_recorded_except_otlp_exports():
    patch()
    try:
        shared = {"x-app": "1"}
        pool = urllib3.PoolManager(headers=shared)
        with override_config("urllib3", {"distributed_tracing": True}), record_http_checkpoints() as dsm:
            assert HEADER in get(pool)
            assert HEADER in get(pool, {"x-app": "2"})
            assert len(dsm.http("out")) == 2
            assert HEADER not in get(pool, {OTLP_HTTP_EXPORT_HEADER: OTLP_HTTP_EXPORT_HEADER_VALUE})
            assert len(dsm.http("out")) == 2
        assert shared == {"x-app": "1"}
    finally:
        unpatch()
