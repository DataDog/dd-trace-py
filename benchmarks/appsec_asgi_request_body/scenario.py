import asyncio
import json

import bm

from ddtrace.appsec._contrib.fastapi import _on_asgi_request_parse_body
from ddtrace.internal.settings.asm import config as asm_config


class AppsecAsgiRequestBody(bm.Scenario):
    content_type: str
    body_size: int
    chunk_size: int

    def run(self):
        asm_config._asm_enabled = True
        headers = {"content-type": self.content_type}
        body = json.dumps(["x" * 62] * (self.body_size // 66)).encode()
        chunks = [body[i : i + self.chunk_size] for i in range(0, len(body), self.chunk_size)]
        messages = [{"type": "http.request", "body": chunk, "more_body": True} for chunk in chunks]
        messages[-1]["more_body"] = False

        async def read_requests(loops):
            for _ in range(loops):
                remaining = iter(messages)

                async def receive():
                    return next(remaining)

                application_receive, _ = await _on_asgi_request_parse_body(receive, headers)
                while (await application_receive())["more_body"]:
                    pass

        def _(loops):
            asyncio.run(read_requests(loops))

        yield _
