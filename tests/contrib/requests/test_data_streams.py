import requests

from ddtrace.contrib.internal.requests.patch import patch
from ddtrace.contrib.internal.requests.patch import unpatch
from ddtrace.contrib.internal.urllib3.patch import patch as patch_urllib3
from ddtrace.contrib.internal.urllib3.patch import unpatch as unpatch_urllib3
from tests.contrib.config import HTTPBIN_CONFIG
from tests.datastreams.utils import record_http_checkpoints


URL = "http://{host}:{port}/headers".format(**HTTPBIN_CONFIG)
HEADER = "Dd-Pathway-Ctx-Base64"


def test_call_is_recorded_once_with_urllib3():
    patch()
    patch_urllib3()
    try:
        with record_http_checkpoints() as dsm:
            headers = {"x-app": "1", HEADER.lower(): "forwarded"}
            sent = requests.get(URL, headers=headers).json()["headers"]
        assert len(dsm.http("out")) == 1
        assert sent[HEADER] not in ("", "forwarded")
        assert "," not in sent[HEADER]
        assert headers == {"x-app": "1", HEADER.lower(): "forwarded"}
    finally:
        unpatch_urllib3()
        unpatch()


def test_nothing_is_recorded_without_the_integration():
    with record_http_checkpoints() as dsm:
        assert HEADER not in requests.get(URL).json()["headers"]
    assert dsm.checkpoints == []
