import flask

from ddtrace.contrib.internal.flask.patch import unpatch

from . import BaseFlaskTestCase


class FlaskTemplateTestCase(BaseFlaskTestCase):
    def test_patch(self):
        """
        When we patch Flask
            Then ``flask.render_template`` is patched
            Then ``flask.render_template_string`` is patched
            Then ``flask.templating._render`` is patched
        """
        # DEV: We call `patch` in `setUp`
        self.assert_is_wrapped(flask.render_template)
        self.assert_is_wrapped(flask.render_template_string)
        self.assert_is_wrapped(flask.templating._render)

    def test_unpatch(self):
        """
        When we unpatch Flask
            Then ``flask.render_template`` is unpatched
            Then ``flask.render_template_string`` is unpatched
            Then ``flask.templating._render`` is unpatched
        """
        unpatch()
        self.assert_is_not_wrapped(flask.render_template)
        self.assert_is_not_wrapped(flask.render_template_string)
        self.assert_is_not_wrapped(flask.templating._render)

    def test_render_template(self):
        """
        When we call a patched ``flask.render_template``
            We create the expected spans
        """
        with self.app.app_context():
            with self.app.test_request_context("/"):
                response = flask.render_template("test.html", world="world")
                self.assertEqual(response, "hello world")

        # 1 for calling `flask.render_template`
        # 1 for tearing down the request
        # 1 for tearing down the app context we created
        spans = self.get_spans()
        self.assertEqual(len(spans), 3)

        self.assertEqual(spans[0].service, "tests.contrib.flask")
        self.assertEqual(spans[0].name, "flask.render_template")
        resource = "test.html"
        self.assertEqual(spans[0].resource, resource)
        self.assertEqual(
            set(spans[0].get_tags().keys()),
            set(
                [
                    "flask.template_name",
                    "runtime-id",
                    "_dd.p.tid",
                    "_dd.p.dm",
                    "_dd.svc_src",
                    "component",
                    "span.kind",
                    "language",
                    "_dd.tags.process",
                ]
            ),
        )
        self.assertEqual(spans[0].get_tag("flask.template_name"), resource)
        self.assertEqual(spans[1].name, "flask.do_teardown_request")
        self.assertEqual(spans[2].name, "flask.do_teardown_appcontext")

    def test_render_template_tracing_disabled(self):
        """
        When we call a patched ``flask.render_template``
            When tracing is disabled
                We do not create any spans
        """
        self.tracer.enabled = False

        with self.app.app_context():
            with self.app.test_request_context("/"):
                response = flask.render_template("test.html", world="world")
                self.assertEqual(response, "hello world")

        self.assertEqual(len(self.get_spans()), 0)

    def test_render_template_string(self):
        """
        When we call a patched ``flask.render_template_string``
            We create the expected spans
        """
        with self.app.app_context():
            with self.app.test_request_context("/"):
                response = flask.render_template_string("hello {{world}}", world="world")
                self.assertEqual(response, "hello world")

        # 1 for calling `flask.render_template`
        # 1 for tearing down the request
        # 1 for tearing down the app context we created
        spans = self.get_spans()
        self.assertEqual(len(spans), 3)

        self.assertEqual(spans[0].service, "tests.contrib.flask")
        self.assertEqual(spans[0].name, "flask.render_template_string")
        resource = "<memory>"
        self.assertEqual(spans[0].resource, resource)
        self.assertEqual(
            set(spans[0].get_tags().keys()),
            set(
                [
                    "flask.template_name",
                    "runtime-id",
                    "_dd.p.tid",
                    "_dd.p.dm",
                    "_dd.svc_src",
                    "component",
                    "span.kind",
                    "language",
                    "_dd.tags.process",
                ]
            ),
        )
        self.assertEqual(spans[0].get_tag("flask.template_name"), resource)
        self.assertEqual(spans[1].name, "flask.do_teardown_request")
        self.assertEqual(spans[2].name, "flask.do_teardown_appcontext")

    def test_render_template_string_tracing_disabled(self):
        """
        When we call a patched ``flask.render_template_string``
            When tracing is disabled
                We do not create any spans
        """
        self.tracer.enabled = False

        with self.app.app_context():
            with self.app.test_request_context("/"):
                response = flask.render_template_string("hello {{world}}", world="world")
                self.assertEqual(response, "hello world")

        self.assertEqual(len(self.get_spans()), 0)

    def test_untraced_render_in_an_application_span(self):
        """
        When a template is rendered with a function that is not traced
            Then the span of the view is tagged, and not the span that the application opened
        """

        @self.app.route("/")
        def index():
            with self.tracer.trace("app.span", resource="mine"):
                return flask.templating.render_template_string("hello")

        self.assertEqual(self.client.get("/").data, b"hello")

        spans = {span.name: span for span in self.get_spans()}
        app_span = spans["app.span"]
        self.assertEqual((app_span.resource, app_span.get_tag("flask.template_name")), ("mine", None))
        view_span = app_span._parent
        self.assertEqual((view_span.resource, view_span.get_tag("flask.template_name")), ("<memory>", "<memory>"))

    def test_untraced_render_outside_of_a_request(self):
        with self.tracer.trace("app.job", resource="job") as span:
            with self.app.app_context():
                self.assertEqual(flask.templating.render_template_string("hello"), "hello")

        self.assertEqual((span.resource, span.get_tag("flask.template_name")), ("job", None))
