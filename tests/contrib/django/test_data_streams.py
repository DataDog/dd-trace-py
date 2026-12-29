from django.core.wsgi import get_wsgi_application
from django.test import RequestFactory
import pytest

from ddtrace.contrib.wsgi import DDWSGIMiddleware
from tests.datastreams.utils import record_http_checkpoints


@pytest.mark.parametrize("path,status", [("/path/", 200), ("/missing/", 404)])
def test_every_request_is_recorded_once(client, path, status):
    with record_http_checkpoints() as dsm:
        assert client.get(path).status_code == status
        assert len(dsm.http("in")) == 1
        assert dsm.processor.active_pathway() is None


@pytest.mark.django_db
def test_request_through_the_wsgi_middleware_is_recorded_once():
    app = DDWSGIMiddleware(get_wsgi_application())
    with record_http_checkpoints() as dsm:
        response = app(RequestFactory().get("/path/").environ, lambda *args: None)
        list(response)
        response.close()
        assert len(dsm.http("in")) == 1
        assert dsm.processor.active_pathway() is None
