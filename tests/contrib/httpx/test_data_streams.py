import asyncio

import httpx

from ddtrace.contrib.internal.httpx.patch import patch
from ddtrace.contrib.internal.httpx.patch import unpatch
from tests.contrib.config import HTTPBIN_CONFIG
from tests.datastreams.utils import record_http_checkpoints


URL = "http://{host}:{port}/headers".format(**HTTPBIN_CONFIG)
HEADER = "Dd-Pathway-Ctx-Base64"


def test_calls_are_recorded_once():
    async def get():
        async with httpx.AsyncClient() as client:
            return await client.get(URL)

    patch()
    try:
        with record_http_checkpoints() as dsm:
            responses = [httpx.get(URL), asyncio.run(get())]
        assert len(dsm.http("out")) == 2
        assert all(HEADER in response.json()["headers"] for response in responses)
    finally:
        unpatch()
