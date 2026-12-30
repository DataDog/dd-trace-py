"""HTTP proxy mock for snowflake-connector-python 5.x, whose native core bypasses `responses`."""

import atexit
import functools
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import json
import threading


class SnowflakeHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body, status, content_type = self.server.mock.next_response(self.path)
        payload = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST

    def log_message(self, *args):
        pass


class SnowflakeProxyMock:
    """Serve mocked Snowflake responses as an HTTP proxy.

    snowflake-connector-python 5.x sends HTTP from its native core, so responses cannot intercept it. The
    connection is pointed at this proxy over plain HTTP, keeping the mock account host and port in span tags.
    """

    DEFAULT_RESPONSE = (json.dumps({"success": True, "data": {}}), 200, "application/json")

    def __init__(self):
        self._responses = {}
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), SnowflakeHandler)
        self._server.mock = self
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        atexit.register(self._server.shutdown)

    def next_response(self, path):
        url = path.split("?", 1)[0].replace("http://", "https://", 1)
        queued = self._responses.get(url)
        if not queued:
            return self.DEFAULT_RESPONSE
        # The last queued response repeats.
        return queued.pop(0) if len(queued) > 1 else queued[0]

    def connect_kwargs(self):
        return dict(
            protocol="http",
            port=443,
            proxy_host="127.0.0.1",
            proxy_port=self._server.server_address[1],
            enable_server_session_keep_alive_auto_detection=False,
        )

    def add(self, method, url, body, status, content_type):
        self._responses.setdefault(url, []).append((body, status, content_type))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._responses.clear()

    def activate(self, func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            with self:
                return func(*args, **kwargs)

        return wrapper
