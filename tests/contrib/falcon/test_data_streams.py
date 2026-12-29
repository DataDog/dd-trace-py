import falcon
from falcon import testing
import pytest

from ddtrace.contrib.internal.falcon.middleware import TraceMiddleware
from tests.datastreams.utils import record_http_checkpoints


@pytest.mark.parametrize("middlewares", [1, 2])
def test_every_request_is_recorded_once(middlewares):
    class Resource:
        def on_get(self, req, resp):
            dsm.produce()
            resp.text = "ok"

    app = falcon.App(middleware=[TraceMiddleware() for _ in range(middlewares)])
    app.add_route("/ok", Resource())
    client = testing.TestClient(app)
    for path, status in (("/ok", 200), ("/missing", 404)):
        with record_http_checkpoints() as dsm:
            assert client.simulate_get(path).status_code == status
            assert len(dsm.http("in")) == 1
            assert [c.parent for c in dsm.queue] == [dsm.http("in")[0].hash] * len(dsm.queue)
            assert dsm.processor.active_pathway() is None
