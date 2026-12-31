import asyncio

import pytest


STALL = object()


def chunk(body, more_body=False):
    return {"type": "http.request", "body": body, "more_body": more_body}


class Response:
    def __init__(self):
        self.status_code = None
        self.headers = {}
        self.content = b""
        self.completed = False

    @property
    def text(self):
        return self.content.decode()


class AsgiClient:
    """Send requests directly to an ASGI application, to control when each part of the body is received.

    A STALL step never completes: only the timeout of the AppSec body reader lets the request continue.
    A step that is an exception is raised by receive.
    Without an event loop, the application runs as it would with another async library, and must not be suspended.
    """

    def __init__(self, application):
        self.application = application
        self.received = 0

    def post(self, path, steps, content_type="application/json", headers=(), event_loop=True):
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": b"",
            "headers": [
                (b"host", b"localhost"),
                *([(b"content-type", content_type.encode())] if content_type else []),
                *headers,
            ],
            "client": ("127.0.0.1", 50000),
            "server": ("localhost", 80),
        }
        pending = list(steps)
        response = Response()

        async def receive():
            if not pending or pending[0] is STALL:
                del pending[:1]
                await asyncio.Event().wait()
            self.received += 1
            step = pending.pop(0)
            if isinstance(step, Exception):
                raise step
            return step

        async def send(message):
            if message["type"] == "http.response.start":
                assert response.status_code is None, "response started twice"
                response.status_code = message["status"]
                response.headers = {k.decode(): v.decode() for k, v in message["headers"]}
            else:
                response.content += message.get("body", b"")
                response.completed = not message.get("more_body", False)

        async def run():
            await asyncio.wait_for(self.application(scope, receive, send), 30)

        if event_loop:
            asyncio.run(run())
        else:
            with pytest.raises(StopIteration):
                self.application(scope, receive, send).send(None)
        return response
