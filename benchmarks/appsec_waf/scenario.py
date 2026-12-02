"""One AppSec request through the WAF boundary: context creation, evaluations, result decoding.

Timings measure end-to-end WAF boundary latency with the default ruleset, including input
conversion, native rule matching, and output decoding. Only APIs present in every compared wheel
are used.
"""

from collections.abc import Callable
from collections.abc import Generator
import os
from typing import Any


# Disable instrumentation telemetry so background worker I/O does not add noise to the timed region.
os.environ["DD_INSTRUMENTATION_TELEMETRY_ENABLED"] = "false"

import bm  # noqa: E402

from ddtrace.appsec._constants import DEFAULT  # noqa: E402
from ddtrace.appsec._ddwaf.waf import DDWaf  # noqa: E402


_HEADERS = {
    "host": "example.test",
    "user-agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "accept-language": "en-US,en;q=0.5",
    "accept-encoding": "gzip, deflate, br",
    "x-request-id": "0123456789abcdef0123456789abcdef",
    "x-forwarded-for": "192.0.2.1",
    "content-type": "application/json",
}
_REQUEST = {
    "server.request.method": "POST",
    "server.request.uri.raw": "/api/v2/products?page=2&sort=price",
    "server.request.headers.no_cookies": _HEADERS,
    "server.request.query": {"page": ["2"], "sort": ["price"]},
    "server.request.cookies": {"session": "a3f5c0e1d2b4", "theme": "dark"},
    "server.request.path_params": {"product_id": "12345"},
    "http.client_ip": "192.0.2.1",
}
_BODY = {
    "items": [{"id": i, "name": f"product-{i}", "enabled": True, "price": 12.5, "tags": ["a", "b"]} for i in range(24)],
    "metadata": {"cursor": None, "comment": "Livraison prévue à Paris, merci 🙂"},
}
_RESPONSE = {
    "server.response.status": "200",
    "server.response.headers.no_cookies": {"content-type": "application/json", "content-length": "2048"},
}

_WORKLOADS: dict[str, list[dict[str, Any]]] = {
    # request headers/query, then body, then response: the usual three persistent evaluations
    "request": [_REQUEST, {"server.request.body": _BODY}, _RESPONSE],
    "request_metadata": [_REQUEST],
    "wide_body": [{"server.request.body": {f"field_{i}": f"value number {i} " * 4 for i in range(200)}}],
    "unicode_body": [
        {"server.request.body": {"城市": "東京" * 50, "emoji": "🦆" * 200, "names": ["café", "élève"] * 50}}
    ],
    "attack": [dict(_REQUEST, **{"server.request.query": {"q": ["1' OR '1'='1' --"]}})],
}


class AppSecWaf(bm.Scenario):  # type: ignore[misc]
    workload: str
    rasp_calls: int

    def run(self) -> Generator[Callable[[int], None], None, None]:
        with open(DEFAULT.RULES, "rb") as f:
            waf = DDWaf(f.read(), b"", b"")
        steps = _WORKLOADS[self.workload]
        statement = {"server.db.statement": "SELECT * FROM products WHERE id = 12345", "server.db.system": "postgresql"}

        # Warm up and verify the workload succeeds before entering the timed loop.
        warmup_ctx = waf._at_request_start()
        if not warmup_ctx:
            raise RuntimeError("Failed to create WAF context for benchmark warmup")
        matched = False
        for data in steps:
            res = waf.run(warmup_ctx, data, timeout_ms=1000)
            if res.return_code < 0 or res.timeout:
                raise RuntimeError(f"WAF evaluation failed during warmup: {res}")
            if res.data:
                matched = True
        if self.workload == "attack" and not matched:
            raise RuntimeError("Attack workload did not produce a WAF event during warmup")
        if self.rasp_calls:
            warmup_sub = waf.new_subcontext(warmup_ctx)
            if not warmup_sub:
                raise RuntimeError("Failed to create WAF subcontext for benchmark warmup")
            res = waf.run(warmup_sub, statement, timeout_ms=1000)
            if res.return_code < 0 or res.timeout:
                raise RuntimeError(f"RASP evaluation failed during warmup: {res}")

        def _(loops: int) -> None:
            for _ in range(loops):
                ctx = waf._at_request_start()
                for data in steps:
                    waf.run(ctx, data, timeout_ms=1000)  # type: ignore[arg-type]
                for _ in range(self.rasp_calls):
                    waf.run(waf.new_subcontext(ctx), statement, timeout_ms=1000)  # type: ignore[arg-type]

        yield _
