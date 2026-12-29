from tests.contrib.tornado.utils import TornadoTestCase
from tests.datastreams.utils import record_http_checkpoints


HANDSHAKE = {
    "Upgrade": "websocket",
    "Connection": "Upgrade",
    "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
    "Sec-WebSocket-Version": "13",
}


class TestTornadoDataStreams(TornadoTestCase):
    def test_every_request_is_recorded_once(self):
        for path, status in (("/success/", 200), ("/missing/", 404), ("/exception/", 500)):
            with self.subTest(path), record_http_checkpoints() as dsm:
                assert self.fetch(path).code == status
                assert len(dsm.http("in")) == 1

    def test_websocket_handshake_is_not_recorded(self):
        with record_http_checkpoints() as dsm:
            self.fetch("/success/", headers=HANDSHAKE)
        assert dsm.checkpoints == []
