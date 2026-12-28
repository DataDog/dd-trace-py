import contextvars
import threading

import flask
import pytest
from werkzeug.test import EnvironBuilder

from ddtrace.appsec._constants import SPAN_DATA_NAMES
from ddtrace.appsec._trace_utils import block_request
from ddtrace.appsec._trace_utils import block_request_if_user_blocked
from ddtrace.contrib.internal.sqlite3.patch import patch
from ddtrace.ext import http
from ddtrace.internal import constants
from ddtrace.internal.blocking import in_blocking_section
from ddtrace.internal.utils.http import _format_template
from tests.appsec.appsec_utils import flask_server
import tests.appsec.rules as rules
from tests.appsec.utils import get_triggers
from tests.contrib.flask import BaseFlaskTestCase
from tests.utils import override_global_config


_BLOCKED_USER = "123456"
_ALLOWED_USER = "111111"


def get_response_body(response):
    if hasattr(response, "text"):
        return response.text
    return response.data.decode("utf-8")


class FlaskAppSecTestCase(BaseFlaskTestCase):
    @pytest.fixture(autouse=True)
    def inject_fixtures(self, caplog):
        self._caplog = caplog

    def setUp(self):
        super().setUp()
        patch()

    def _aux_appsec_prepare_tracer(self, appsec_enabled=True):
        # Hack: need to pass an argument to configure so that the processors are recreated
        self.tracer._recreate()

    def test_flask_ipblock_manually_json(self):
        # Most tests of flask blocking are in the test_flask_snapshot, this just
        # test a manual call to the blocking callable stored in _asm_request_context
        @self.app.route("/block")
        def test_route():
            return block_request()

        with override_global_config(dict(_asm_enabled=True, _asm_static_rule_file=rules.RULES_GOOD_PATH)):
            self._aux_appsec_prepare_tracer()
            resp = self.client.get("/block", headers={"X-REAL-IP": rules._IP.DEFAULT})
            # Should not block by IP but since the route is calling block_request it will be blocked
            assert resp.status_code == 403
            assert get_response_body(resp) == _format_template(constants.BLOCKED_RESPONSE_JSON, "default")
            root_span = self.pop_spans()[0]
            assert root_span.get_tag(http.STATUS_CODE) == "403"
            assert root_span.get_tag(http.URL) == "http://localhost/block"
            assert root_span.get_tag(http.METHOD) == "GET"
            assert root_span.get_tag(http.USER_AGENT).lower().startswith("werkzeug/")
            assert (
                root_span.get_tag(SPAN_DATA_NAMES.RESPONSE_HEADERS_NO_COOKIES + ".content-type") == "application/json"
            )

    def test_flask_userblock_json(self):
        @self.app.route("/checkuser/<user_id>")
        def test_route(user_id):
            block_request_if_user_blocked(user_id)
            return "Ok", 200

        with override_global_config(dict(_asm_enabled=True, _asm_static_rule_file=rules.RULES_GOOD_PATH)):
            self._aux_appsec_prepare_tracer()
            resp = self.client.get("/checkuser/%s" % _BLOCKED_USER)
            assert resp.status_code == 403
            root_span = self.pop_spans()[0]
            triggers = get_triggers(root_span)
            assert triggers is not None
            block_id = triggers[0].get("security_response_id", "default")
            assert get_response_body(resp) == _format_template(constants.BLOCKED_RESPONSE_JSON, block_id)
            assert root_span.get_tag(http.STATUS_CODE) == "403"
            assert root_span.get_tag(http.URL) == "http://localhost/checkuser/%s" % _BLOCKED_USER
            assert root_span.get_tag(http.METHOD) == "GET"
            assert root_span.get_tag(http.USER_AGENT).lower().startswith("werkzeug/")
            assert (
                root_span.get_tag(SPAN_DATA_NAMES.RESPONSE_HEADERS_NO_COOKIES + ".content-type") == "application/json"
            )

            resp = self.client.get("/checkuser/%s" % _BLOCKED_USER, headers={"Accept": "text/html"})
            assert resp.status_code == 403
            root_span = self.pop_spans()[0]
            triggers = get_triggers(root_span)
            assert triggers is not None
            block_id = triggers[0].get("security_response_id", "default")
            assert get_response_body(resp) == _format_template(constants.BLOCKED_RESPONSE_HTML, block_id)

            resp = self.client.get("/checkuser/%s" % _ALLOWED_USER, headers={"Accept": "text/html"})
            assert resp.status_code == 200

    def test_block_request_in_after_request(self):
        @self.app.route("/items/<int:item_id>")
        def item(item_id):
            return "Ok", 200

        @self.app.after_request
        def block(response):
            block_request()
            return response

        with override_global_config(dict(_asm_enabled=True)):
            self._aux_appsec_prepare_tracer()
            assert self.client.get("/items/3").status_code == 403
        root_span = self.pop_spans()[0]
        assert root_span.get_tag(http.STATUS_CODE) == "403"
        assert root_span.get_tag(http.ROUTE) == "/items/<int:item_id>"
        assert (
            root_span.get_metric("flask.view_args.item_id") == 3 or root_span.get_tag("flask.view_args.item_id") == "3"
        )

    def test_response_blocked_by_its_status(self):
        """The block is served out of the section, and the response it replaces is closed."""
        closed = []
        in_section = []

        @self.app.route("/missing")
        def missing():
            response = flask.make_response("Not found", 404)
            response.call_on_close(lambda: closed.append(True))
            return response

        def start_response(status, headers, exc_info=None):
            in_section.append((status, in_blocking_section()))

        with override_global_config(dict(_asm_enabled=True, _asm_static_rule_file=rules.RULES_SRB_RESPONSE)):
            self._aux_appsec_prepare_tracer()
            response = self.app(EnvironBuilder("/missing").get_environ(), start_response)
            assert b"You've been blocked" in b"".join(response)
            response.close()
        assert in_section == [("403 Forbidden", False)]
        assert closed == [True]

    def test_blocked_response_belongs_to_the_blocked_request(self):
        """A request served by another thread in the meantime must not receive the tags of this block."""

        @self.app.route("/concurrent")
        def concurrent():
            return "Ok", 200

        @self.app.route("/blocked")
        def blocked():
            thread = threading.Thread(target=contextvars.Context().run, args=(self.client.get, "/concurrent"))
            thread.start()
            thread.join()
            return "Not found", 404

        with override_global_config(dict(_asm_enabled=True, _asm_static_rule_file=rules.RULES_SRB_RESPONSE)):
            self._aux_appsec_prepare_tracer()
            assert self.client.get("/blocked").status_code == 403

        requests = [span for span in self.pop_spans() if span.name == "flask.request"]
        assert {span.get_tag(http.URL): span.get_tag(http.STATUS_CODE) for span in requests} == {
            "http://localhost/blocked": "403",
            "http://localhost/concurrent": "200",
        }


@pytest.mark.parametrize(
    "function",
    ["open", "os_system"],
)
@pytest.mark.parametrize(
    "iast_enabled",
    ["true", "false"],
)
@pytest.mark.parametrize("appsec_enabled", ["true", "false"])
def test_flask_common_modules_patch(function, iast_enabled, appsec_enabled, free_port):
    with flask_server(
        appsec_enabled=appsec_enabled, iast_enabled=iast_enabled, token=None, port=free_port, assert_debug=False
    ) as context:
        _, flask_client, pid = context

        response = flask_client.get(f"/common-modules-patch?function={function}")

        assert response.status_code == 200
        if appsec_enabled == "false":
            assert response.content == b"OK: False"
        else:
            assert response.content == b"OK: True"
