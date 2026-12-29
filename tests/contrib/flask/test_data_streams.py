from ddtrace.contrib.internal.flask.patch import unpatch
from tests.contrib.flask import BaseFlaskTestCase
from tests.datastreams.utils import record_http_checkpoints


class FlaskDataStreamsTestCase(BaseFlaskTestCase):
    def setUp(self):
        super().setUp()

        @self.app.route("/ok")
        def ok():
            return "ok"

        @self.app.route("/error")
        def error():
            raise ValueError

        @self.app.route("/forward")
        def forward():
            return self.app.test_client().get("/ok").data

    def test_every_request_is_recorded_once(self):
        for path, status in (("/ok", 200), ("/missing", 404), ("/error", 500), ("/forward", 200)):
            with self.subTest(path), record_http_checkpoints() as dsm:
                assert self.client.get(path).status_code == status
                assert len(dsm.http("in")) == 1
                assert dsm.http("out") == []
                assert dsm.processor.active_pathway() is None

    def test_nothing_is_recorded_without_the_integration(self):
        unpatch()
        with record_http_checkpoints() as dsm:
            assert self.client.get("/ok").status_code == 200
        assert dsm.checkpoints == []
