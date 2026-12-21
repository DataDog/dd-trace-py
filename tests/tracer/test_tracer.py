"""
tests for Tracer and utilities.
"""

import contextlib
import gc
import logging
from os import getpid
import sys
import threading
import time
from unittest import mock
from unittest.case import SkipTest

import pytest

import ddtrace
from ddtrace._trace.processor import SpanProcessor
from ddtrace.constants import _HOSTNAME_KEY
from ddtrace.constants import _ORIGIN_KEY
from ddtrace.constants import _SAMPLING_PRIORITY_KEY
from ddtrace.constants import AUTO_KEEP
from ddtrace.constants import AUTO_REJECT
from ddtrace.constants import ENV_KEY
from ddtrace.constants import MANUAL_DROP_KEY
from ddtrace.constants import MANUAL_KEEP_KEY
from ddtrace.constants import PID
from ddtrace.constants import USER_KEEP
from ddtrace.constants import USER_REJECT
from ddtrace.constants import VERSION_KEY
from ddtrace.contrib.internal.trace_utils import set_user
from ddtrace.ext import user
from ddtrace.internal.constants import _SERVICE_SOURCE
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.constants import SPAN_API_DATADOG
from ddtrace.internal.settings._config import Config
from ddtrace.internal.settings._config import config
from ddtrace.internal.settings.appsec_telemetry import config as appsec_telemetry_config
from ddtrace.internal.writer import AgentWriterInterface
from ddtrace.trace import Context
from ddtrace.trace import tracer as global_tracer
from tests.subprocesstest import run_in_subprocess
from tests.utils import TracerTestCase
from tests.utils import override_global_config

from ..utils import override_env


def test_start_span_creation_attributes(tracer):
    attributes = {"customer.tier": "premium", "attempts": 2, "sample.rate": 0.5}
    with tracer.start_span("operation", attributes=attributes) as span:
        assert span.get_tag("customer.tier") == "premium"
        assert span.get_metric("attempts") == 2
        assert span.get_metric("sample.rate") == 0.5
    assert attributes == {"customer.tier": "premium", "attempts": 2, "sample.rate": 0.5}


@pytest.mark.parametrize("key, priority", [(MANUAL_KEEP_KEY, USER_KEEP), (MANUAL_DROP_KEY, USER_REJECT)])
@pytest.mark.parametrize("value", ["", False, True, 0, 1.5])
def test_start_span_creation_attributes_sampling(tracer, key, priority, value):
    with tracer.start_span("operation", attributes={key: value}) as span:
        assert span.context.sampling_priority == priority
        assert span.get_tag(key) is None
        assert span.get_metric(key) is None


@pytest.mark.parametrize("initial_service", [None, "other"])
@pytest.mark.parametrize("service", ["parent", "child"])
def test_start_span_creation_attributes_service_entry(tracer, initial_service, service):
    with tracer.start_span("parent", service="parent") as parent:
        observed = []
        processor = mock.Mock(spec=SpanProcessor)
        processor.on_span_start.side_effect = lambda span: observed.append(span._service_entry_span)
        with mock.patch.object(SpanProcessor, "__processors__", [processor]):
            with tracer.start_span(
                "child", child_of=parent, service=initial_service, attributes={"service.name": service}
            ) as child:
                entry = parent if service == parent.service else child
                assert child._service_entry_span is entry
                assert observed == [entry]
                assert child._parent is parent
                assert child._local_root is parent
                with tracer.start_span("grandchild", child_of=child) as grandchild:
                    assert grandchild._service_entry_span is entry


@pytest.mark.parametrize("shutdown", [False, True])
def test_start_span_creation_attributes_positional(tracer, shutdown):
    if shutdown:
        tracer.shutdown()
    with tracer.start_span("request", None, None, None, None, False, SPAN_API_DATADOG, {"initial": "ready"}) as span:
        assert span.get_tag("initial") == "ready"


class TracerTestCases(TracerTestCase):
    @pytest.fixture(autouse=True)
    def inject_fixtures(self, tracer, caplog):
        self._caplog = caplog

    def test_tracer_vars(self):
        span = self.trace("a", service="s", resource="r", span_type="t")
        span.assert_matches(name="a", service="s", resource="r", span_type="t")
        # DEV: Finish to ensure we don't leak `service` between spans
        span.finish()

        span = self.trace("a")
        span.assert_matches(name="a", resource="a", span_type=None)
        span.finish()

    def test_tracer(self):
        def _mix():
            with self.trace("cake.mix"):
                pass

        def _bake():
            with self.trace("cake.bake"):
                pass

        def _make_cake():
            with self.trace("cake.make") as span:
                span.service = "baker"
                span.resource = "cake"
                _mix()
                _bake()

        # let's run it and make sure all is well.
        self.assert_has_no_spans()
        _make_cake()

        # Capture root's trace id to assert later
        root_trace_id = self.get_root_span().trace_id

        # Assert structure of this trace
        self.assert_structure(
            # Root span with 2 children
            dict(name="cake.make", resource="cake", service="baker", parent_id=None),
            (
                # Span with no children
                dict(name="cake.mix", resource="cake.mix", service="baker"),
                # Span with no children
                dict(name="cake.bake", resource="cake.bake", service="baker"),
            ),
        )

        # do it again and make sure it has new trace ids
        self.reset()
        _make_cake()
        self.assert_span_count(3)
        for s in self.spans:
            assert s.trace_id != root_trace_id

    def test_tracer_wrap(self):
        @self.tracer.wrap("decorated_function", service="s", resource="r", span_type="t")
        def f(tag_name, tag_value):
            # make sure we can still set tags
            span = self.tracer.current_span()
            span.set_tag(tag_name, tag_value)

        f("a", "b")

        self.assert_span_count(1)
        span = self.get_root_span()
        span.assert_matches(
            name="decorated_function",
            service="s",
            resource="r",
            span_type="t",
            meta=dict(a="b"),
        )

    def test_tracer_pid(self):
        with self.trace("root") as root_span:
            with self.trace("child") as child_span:
                pass

        # Root span should contain the pid of the current process
        root_span.assert_metrics({PID: getpid()}, exact=False)

        # Child span should not contain a pid tag
        child_span.assert_metrics(dict(), exact=True)

    def test_tracer_wrap_default_name(self):
        @self.tracer.wrap()
        def f():
            pass

        f()

        self.assert_structure(dict(name="tests.tracer.test_tracer.f"))

    def test_tracer_wrap_exception(self):
        @self.tracer.wrap()
        def f():
            raise Exception("bim")

        with self.assertRaises(Exception) as ex:
            f()

            self.assert_structure(
                dict(
                    name="tests.test_tracer.f",
                    error=1,
                    meta={
                        "error.message": ex.message,
                        "error.type": ex.__class__.__name__,
                    },
                ),
            )

    def test_tracer_wrap_multiple_calls(self):
        @self.tracer.wrap()
        def f():
            pass

        f()
        f()

        self.assert_span_count(2)
        assert self.spans[0].span_id != self.spans[1].span_id

    def test_tracer_wrap_span_nesting_current_root_span(self):
        @self.tracer.wrap("inner")
        def inner():
            root_span = self.tracer.current_root_span()
            self.assertEqual(root_span.name, "outer")

        @self.tracer.wrap("outer")
        def outer():
            root_span = self.tracer.current_root_span()
            self.assertEqual(root_span.name, "outer")

            with self.trace("mid"):
                root_span = self.tracer.current_root_span()
                self.assertEqual(root_span.name, "outer")

                inner()

        outer()

    def test_tracer_wrap_span_nesting(self):
        @self.tracer.wrap("inner")
        def inner():
            pass

        @self.tracer.wrap("outer")
        def outer():
            with self.trace("mid"):
                inner()

        outer()

        self.assert_span_count(3)
        self.assert_structure(
            dict(name="outer"),
            ((dict(name="mid"), (dict(name="inner"),)),),
        )

    def test_tracer_wrap_class(self):
        """By default (DD_TRACE_WRAP_SPAN_NAME_INCLUDE_CLASS=false) class scope is NOT included."""
        import warnings

        from ddtrace.internal.utils.deprecations import DDTraceDeprecationWarning

        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")

            class Foo:
                @staticmethod
                @self.tracer.wrap()
                def s():
                    return 1

                @classmethod
                @self.tracer.wrap()
                def c(cls):
                    return 2

                @self.tracer.wrap()
                def i(cls):
                    return 3

        deprecation_warnings = [x for x in w if issubclass(x.category, DDTraceDeprecationWarning)]
        assert len(deprecation_warnings) == 3, "Expected one deprecation warning per method"

        f = Foo()
        self.assertEqual(f.s(), 1)
        self.assertEqual(f.c(), 2)
        self.assertEqual(f.i(), 3)

        self.assert_span_count(3)
        self.spans[0].assert_matches(name="tests.tracer.test_tracer.s")
        self.spans[1].assert_matches(name="tests.tracer.test_tracer.c")
        self.spans[2].assert_matches(name="tests.tracer.test_tracer.i")

    def test_tracer_wrap_class_include_class_scope(self):
        """With DD_TRACE_WRAP_SPAN_NAME_INCLUDE_CLASS=true the class name is included in the span name."""
        with self.override_global_config({"_trace_wrap_span_name_include_class": True}):

            class Foo:
                @staticmethod
                @self.tracer.wrap()
                def s():
                    return 1

                @classmethod
                @self.tracer.wrap()
                def c(cls):
                    return 2

                @self.tracer.wrap()
                def i(cls):
                    return 3

            f = Foo()
            self.assertEqual(f.s(), 1)
            self.assertEqual(f.c(), 2)
            self.assertEqual(f.i(), 3)

        self.assert_span_count(3)
        self.spans[0].assert_matches(name="tests.tracer.test_tracer.Foo.s")
        self.spans[1].assert_matches(name="tests.tracer.test_tracer.Foo.c")
        self.spans[2].assert_matches(name="tests.tracer.test_tracer.Foo.i")

    def test_tracer_wrap_local_function_no_locals_in_name(self):
        @self.tracer.wrap()
        def local_func():
            pass

        local_func()

        self.assert_span_count(1)
        self.spans[0].assert_matches(name="tests.tracer.test_tracer.local_func")
        assert "<locals>" not in self.spans[0].name

    def test_tracer_wrap_factory(self):
        def wrap_executor(tracer, fn, args, kwargs, span_name=None, service=None, resource=None, span_type=None):
            with tracer.trace("wrap.overwrite") as span:
                span.set_tag("args", args)
                span.set_tag("kwargs", kwargs)
                return fn(*args, **kwargs)

        @self.tracer.wrap()
        def wrapped_function(param, kw_param=None):
            self.assertEqual(42, param)
            self.assertEqual(42, kw_param)

        # set the custom wrap factory after the wrapper has been called
        self.tracer._wrap_executor = wrap_executor

        # call the function expecting that the custom tracing wrapper is used
        wrapped_function(42, kw_param=42)

        self.assert_span_count(1)
        self.spans[0].assert_matches(
            name="wrap.overwrite",
            meta=dict(args="(42,)", kwargs="{'kw_param': 42}"),
        )

    def test_tracer_wrap_factory_nested(self):
        def wrap_executor(tracer, fn, args, kwargs, span_name=None, service=None, resource=None, span_type=None):
            with tracer.trace("wrap.overwrite") as span:
                span.set_tag("args", args)
                span.set_tag("kwargs", kwargs)
                return fn(*args, **kwargs)

        @self.tracer.wrap()
        def wrapped_function(param, kw_param=None):
            self.assertEqual(42, param)
            self.assertEqual(42, kw_param)

        # set the custom wrap factory after the wrapper has been called
        self.tracer._wrap_executor = wrap_executor

        # call the function expecting that the custom tracing wrapper is used
        with self.trace("wrap.parent", service="webserver"):
            wrapped_function(42, kw_param=42)

        self.assert_structure(
            dict(name="wrap.parent", service="webserver"),
            (dict(name="wrap.overwrite", service="webserver", meta=dict(args="(42,)", kwargs="{'kw_param': 42}")),),
        )

    def test_tracer_wrap_generator(self):
        @self.tracer.wrap("decorated_generator", service="s", resource="r", span_type="t")
        def f(tag_name, tag_value):
            # make sure we can still set tags
            span = self.tracer.current_span()
            span.set_tag(tag_name, tag_value)

            for i in range(3):
                time.sleep(0.01)
                yield i

        result = list(f("a", "b"))
        assert result == [0, 1, 2]

        self.assert_span_count(1)
        span = self.get_root_span()
        span.assert_matches(
            name="decorated_generator",
            service="s",
            resource="r",
            span_type="t",
            meta=dict(a="b"),
        )

        # tracer should finish _after_ the generator has been exhausted
        assert span.duration is not None
        assert span.duration > 0.03

    def test_tracer_wrap_nested_generators_preserves_stack_order(self):
        result = {"handled": False}

        def trace_and_call_next(*call_args, **call_kwargs):
            def _outer_wrapper(func):
                @self.tracer.wrap("foobar")
                def _inner_wrapper(*args, **kwargs):
                    wrapped_generator = func(*args, **kwargs)
                    try:
                        yield next(wrapped_generator)
                    except BaseException as e:
                        result["handled"] = True
                        wrapped_generator.throw(e)

                return _inner_wrapper

            return _outer_wrapper(*call_args, **call_kwargs)

        @contextlib.contextmanager
        @trace_and_call_next
        def wrapper():
            try:
                yield
            except NotImplementedError:
                raise ValueError()

        exception_note = (
            "The expected exception should bubble up from a traced generator-based context manager "
            "that yields another generator"
        )
        try:
            with wrapper():
                raise NotImplementedError()
        except Exception as e:
            assert isinstance(e, ValueError), exception_note
        else:
            assert False, exception_note
        assert result["handled"], (
            "Exceptions raised by traced generator-based context managers that yield generators should be "
            "visible to the caller"
        )

    def test_tracer_wrap_generator_with_return_value(self):
        @self.tracer.wrap()
        def iter_signals():
            for i in range(10):
                yield i
            return 10

        with self.trace("root") as span:
            signals = iter_signals()
            while True:
                try:
                    # DEV: We don't need the return value
                    next(signals)
                except StopIteration as e:
                    assert e.value == 10
                    span._set_attribute("num_signals", e.value)
                    break

        self.assert_span_count(2)
        root_span = self.get_root_span()
        root_span.assert_matches(name="root", metrics={"num_signals": 10})

    def test_tracer_disabled(self):
        self.tracer.enabled = True
        with self.trace("foo") as s:
            s.set_tag("a", "b")

        self.assert_has_spans()
        self.reset()

        self.tracer.enabled = False
        with self.trace("foo") as s:
            s.set_tag("a", "b")
        self.assert_has_no_spans()

    def test_unserializable_span_with_finish(self):
        try:
            import numpy as np
        except ImportError:
            raise SkipTest("numpy not installed")

        # a weird case where manually calling finish with an unserializable
        # span was causing an loop of serialization.
        with self.trace("parent") as span:
            span._set_attribute("as", np.int64(1))
            span.finish()

    def test_tracer_disabled_mem_leak(self):
        # ensure that if the tracer is disabled, we still remove things from the
        # span buffer upon finishing.
        self.tracer.enabled = False
        s1 = self.trace("foo")
        s1.finish()

        p1 = self.tracer.current_span()
        s2 = self.trace("bar")

        self.assertIsNone(s2._parent)
        s2.finish()
        self.assertIsNone(p1)

    def test_tracer_global_tags(self):
        s1 = self.trace("brie")
        s1.finish()
        self.assertIsNone(s1.get_tag("env"))
        self.assertIsNone(s1.get_tag("other"))

        self.tracer.set_tags({"env": "prod"})
        s2 = self.trace("camembert")
        s2.finish()
        self.assertEqual(s2.get_tag("env"), "prod")
        self.assertIsNone(s2.get_tag("other"))

        self.tracer.set_tags({"env": "staging", "other": "tag"})
        s3 = self.trace("gruyere")
        s3.finish()
        self.assertEqual(s3.get_tag("env"), "staging")
        self.assertEqual(s3.get_tag("other"), "tag")

    def test_global_context(self):
        # the tracer uses a global thread-local Context
        with self.trace("fake_span") as span:
            ctx = self.tracer.current_trace_context()
            assert ctx.trace_id == span.trace_id
            assert ctx.span_id == span.span_id
            assert ctx._is_remote is False

    def test_tracer_current_span(self):
        # the current span is in the local Context()
        with self.trace("fake_span") as span:
            assert self.tracer.current_span() == span

        with self.trace("fake_span") as span:
            assert self.tracer.current_span() == span

    def test_tracer_current_span_missing_context(self):
        self.assertIsNone(self.tracer.current_span())

    def test_tracer_current_root_span_missing_context(self):
        self.assertIsNone(self.tracer.current_root_span())

    def test_default_provider_get(self):
        ctx = self.tracer.context_provider.active()
        assert ctx is None

    def test_default_provider_set(self):
        # The Context Provider can set the current active Context;
        # this could happen in distributed tracing
        ctx = Context(trace_id=42, span_id=100)
        self.tracer.context_provider.activate(ctx)
        with self.trace("web.request") as span:
            span.assert_matches(name="web.request", trace_id=42, parent_id=100)

    def test_start_span(self):
        # it should create a root Span
        with self.tracer.start_span("web.request") as span:
            assert span.name == "web.request"
            assert span.parent_id is None
            span.finish()
            spans = self.pop_spans()
            assert len(spans) == 1
            assert spans[0] is span

    def test_start_span_optional(self):
        # it should create a root Span with arguments
        with self.start_span("web.request", service="web", resource="/", span_type="http") as span:
            pass
        span.assert_matches(
            name="web.request",
            service="web",
            resource="/",
            span_type="http",
        )

    def test_start_span_service_default(self):
        span = self.start_span("")
        span.assert_matches(service="tests.tracer")
        span.finish()

    def test_start_span_service_from_parent(self):
        with self.start_span("parent", service="mysvc") as parent:
            with self.start_span("child", child_of=parent) as child:
                pass
        child.assert_matches(
            name="child",
            service="mysvc",
        )

    def test_start_span_service_global_config(self):
        # When no service is provided a default
        with self.override_global_config(dict(service="mysvc")):
            with self.start_span("") as span:
                span.assert_matches(service="mysvc")

    def test_start_span_service_global_config_parent(self):
        # Parent should have precedence over global config
        with self.override_global_config(dict(service="mysvc")):
            with self.start_span("parent", service="parentsvc") as parent:
                with self.start_span("child", child_of=parent) as child:
                    pass
        child.assert_matches(
            name="child",
            service="parentsvc",
        )

    def test_start_child_span(self):
        # it should create a child Span for the given parent
        with self.start_span("web.request") as parent:
            assert self.tracer.current_span() is None
            with self.start_span("web.worker", child_of=parent) as child:
                assert self.tracer.current_span() is None

        parent.assert_matches(
            name="web.request",
            parent_id=None,
            _parent=None,
        )
        child.assert_matches(
            name="web.worker",
            parent_id=parent.span_id,
            _parent=parent,
        )

    def test_start_child_span_attributes(self):
        # it should create a child Span with parent's attributes
        with self.start_span("web.request", service="web", resource="/", span_type="http") as parent:
            with self.start_span("web.worker", child_of=parent) as child:
                child.assert_matches(name="web.worker", service="web")

    def test_start_child_from_context(self):
        # it should create a child span with a populated Context
        with self.start_span("web.request") as root:
            with self.start_span("web.worker", child_of=root.context) as child:
                pass
        child.assert_matches(
            name="web.worker",
            parent_id=root.span_id,
            trace_id=root.trace_id,
            _parent=None,
        )

    def test_tracer_set_user(self):
        with self.trace("fake_span") as span:
            set_user(
                self.tracer,
                user_id="usr.id",
                email="usr.email",
                name="usr.name",
                session_id="usr.session_id",
                role="usr.role",
                scope="usr.scope",
            )
            assert span.get_tag(user.ID)
            assert span.get_tag(user.EMAIL)
            assert span.get_tag(user.SESSION_ID)
            assert span.get_tag(user.NAME)
            assert span.get_tag(user.ROLE)
            assert span.get_tag(user.SCOPE)
            assert span.context.dd_user_id is None

    def test_tracer_set_user_in_span(self):
        with self.trace("root_span") as parent_span:
            with self.trace("user_span") as user_span:
                user_span.parent_id = parent_span.span_id
                set_user(
                    self.tracer,
                    user_id="usr.id",
                    email="usr.email",
                    name="usr.name",
                    session_id="usr.session_id",
                    role="usr.role",
                    scope="usr.scope",
                    span=user_span,
                )
                assert user_span.get_tag(user.ID) and parent_span.get_tag(user.ID) is None
                assert user_span.get_tag(user.EMAIL) and parent_span.get_tag(user.EMAIL) is None
                assert user_span.get_tag(user.SESSION_ID) and parent_span.get_tag(user.SESSION_ID) is None
                assert user_span.get_tag(user.NAME) and parent_span.get_tag(user.NAME) is None
                assert user_span.get_tag(user.ROLE) and parent_span.get_tag(user.ROLE) is None
                assert user_span.get_tag(user.SCOPE) and parent_span.get_tag(user.SCOPE) is None
                assert user_span.context.dd_user_id is None

    def test_tracer_set_user_mandatory(self):
        with self.trace("fake_span") as span:
            set_user(
                self.tracer,
                user_id="usr.id",
            )
            span_keys = list(span.get_tags().keys())
            span_keys.sort()
            assert span_keys == ["runtime-id", "usr.id"]
            assert span.get_tag(user.ID)
            assert span.get_tag(user.EMAIL) is None
            assert span.get_tag(user.SESSION_ID) is None
            assert span.get_tag(user.NAME) is None
            assert span.get_tag(user.ROLE) is None
            assert span.get_tag(user.SCOPE) is None
            assert span.context.dd_user_id is None

    def test_tracer_set_user_warning_no_span(self):
        with self._caplog.at_level(logging.WARNING):
            set_user(
                self.tracer,
                user_id="usr.id",
            )
            assert "No root span in the current execution. Skipping set_user tags" in self._caplog.records[0].message

    def test_tracer_set_user_propagation(self):
        with self.trace("fake_span") as span:
            user_id_string = "usr.id"
            set_user(
                self.tracer,
                user_id=user_id_string,
                email="usr.email",
                name="usr.name",
                session_id="usr.session_id",
                role="usr.role",
                scope="usr.scope",
                propagate=True,
            )
            user_id = span.context._meta.get("_dd.p.usr.id")

            assert span.get_tag(user.ID) == user_id_string
            assert span.context.dd_user_id == user_id_string
            assert user_id == "dXNyLmlk"

    def test_tracer_set_user_propagation_empty(self):
        with self.trace("fake_span") as span:
            user_id_string = ""
            set_user(
                self.tracer,
                user_id=user_id_string,
                email="usr.email",
                name="usr.name",
                session_id="usr.session_id",
                role="usr.role",
                scope="usr.scope",
                propagate=True,
            )
            user_id = span.context._meta.get("_dd.p.usr.id")

            assert span.get_tag(user.ID) is None
            assert span.context.dd_user_id is None
            assert not user_id

    def test_tracer_set_user_propagation_string_error(self):
        with self.trace("fake_span") as span:
            user_id_string = "ユーザーID"
            set_user(
                self.tracer,
                user_id=user_id_string,
                email="usr.email",
                name="usr.name",
                session_id="usr.session_id",
                role="usr.role",
                scope="usr.scope",
                propagate=True,
            )
            user_id = span.context._meta.get("_dd.p.usr.id")

            assert span.get_tag(user.ID) == user_id_string
            assert span.context.dd_user_id == user_id_string
            assert user_id == "44Om44O844K244O8SUQ="

    def test_tracer_wrap_executor_shutdown(self):
        assert self.tracer._wrap_executor is None
        self.tracer._wrap_executor = lambda *args, **kwargs: None

        @self.tracer.wrap()
        def f():
            pass

        f()

        spans = self.pop_spans()
        # Wrap executor should override the default tracing function
        assert len(spans) == 0
        self.tracer.shutdown()
        # After shutdown, the wrap executor should be reset
        assert self.tracer._wrap_executor is None

    def test_tracer_recreates_writer_in_child_after_fork(self):
        # The child fork hook rebuilds the writer, so that spans never start the writer thread
        # on an application thread.
        aggregator = self.tracer._span_aggregator
        inherited_writer = aggregator.writer
        with (
            mock.patch.object(self.tracer, "_recreate", wraps=self.tracer._recreate) as recreate,
            mock.patch.object(
                aggregator, "reset_trace_buffer_after_fork", wraps=aggregator.reset_trace_buffer_after_fork
            ) as reset_trace_buffer,
            mock.patch.object(inherited_writer, "flush_queue", wraps=inherited_writer.flush_queue) as flush_queue,
        ):
            self.tracer._child_after_fork()
            recreate.assert_called_once_with(reset_buffer=False, flush_writer=False)
            reset_trace_buffer.assert_called_once_with()
            assert not self.tracer._post_fork_writer_pending

            for _ in range(10):
                with self.trace("child-span"):
                    pass

            recreate.assert_called_once_with(reset_buffer=False, flush_writer=False)
            reset_trace_buffer.assert_called_once_with()
            flush_queue.assert_not_called()

    def test_tracer_flush_recreates_writer_after_fork(self):
        inherited_writer = self.tracer._span_aggregator.writer
        with (
            mock.patch.object(self.tracer, "_recreate", wraps=self.tracer._recreate) as recreate,
            mock.patch.object(inherited_writer, "flush_queue", wraps=inherited_writer.flush_queue) as inherited_flush,
        ):
            self.tracer._child_after_fork()
            self.tracer.flush()

        recreate.assert_called_once_with(reset_buffer=False, flush_writer=False)
        inherited_flush.assert_not_called()
        assert self.tracer._span_aggregator.writer is not inherited_writer
        assert not self.tracer._post_fork_writer_pending
        assert self.tracer._new_process

    def test_tracer_flush_preserves_inherited_context_cleanup_after_fork(self):
        parent = self.tracer.trace("parent")
        self.tracer._child_after_fork()

        self.tracer.flush()
        child = self.tracer.trace("child")

        assert child.parent_id == parent.span_id
        assert child._parent is None
        assert child._local_root is child
        assert not self.tracer._new_process

        child.finish()
        self.tracer.context_provider.activate(None)

    def test_tracer_post_fork_writer_recreation_is_single_flight(self):
        # A pending rebuild, as left by a failed runtime identity refresh.
        self.tracer._post_fork_writer_pending = True
        recreate_entered = threading.Event()
        release_recreate = threading.Event()
        second_thread_started = threading.Event()
        recreate_calls = []
        errors = []
        recreate = self.tracer._recreate

        def blocking_recreate(*args, **kwargs):
            recreate_calls.append(1)
            recreate_entered.set()
            assert release_recreate.wait(timeout=2)
            recreate(*args, **kwargs)

        def start_span(started=None):
            if started is not None:
                started.set()
            try:
                self.tracer.start_span("post-fork-concurrent").finish()
            except Exception as e:
                errors.append(e)

        with mock.patch.object(self.tracer, "_recreate", side_effect=blocking_recreate):
            first = threading.Thread(target=start_span)
            first.start()
            assert recreate_entered.wait(timeout=2)

            second = threading.Thread(target=start_span, args=(second_thread_started,))
            second.start()
            assert second_thread_started.wait(timeout=2)
            time.sleep(0.05)
            release_recreate.set()

            first.join(timeout=2)
            second.join(timeout=2)

        assert not first.is_alive()
        assert not second.is_alive()
        assert errors == []
        assert len(recreate_calls) == 1
        assert not self.tracer._new_process

    def test_tracer_shutdown_with_pending_writer_rebuild_does_not_recreate_writer(self):
        writer = self.tracer._span_aggregator.writer
        with mock.patch.object(self.tracer, "_recreate", wraps=self.tracer._recreate) as recreate:
            # A pending rebuild, as left by a failed runtime identity refresh.
            self.tracer._post_fork_writer_pending = True
            self.tracer._new_process = True
            self.tracer.shutdown()

        recreate.assert_not_called()
        assert self.tracer._span_aggregator.writer is writer
        assert not self.tracer._new_process

    def test_tracer_shutdown_waits_for_in_flight_post_fork_writer_recreation(self):
        # A pending rebuild, as left by a failed runtime identity refresh.
        self.tracer._post_fork_writer_pending = True
        aggregator = self.tracer._span_aggregator
        inherited_writer = aggregator.writer
        recreate_entered = threading.Event()
        release_recreate = threading.Event()
        stopped_writers = []
        recreate = self.tracer._recreate
        stop_aggregator = aggregator.shutdown

        def blocking_recreate(*args, **kwargs):
            recreate_entered.set()
            assert release_recreate.wait(timeout=2)
            recreate(*args, **kwargs)

        def recording_shutdown(timeout):
            stopped_writers.append(aggregator.writer)
            stop_aggregator(timeout)

        with (
            mock.patch.object(self.tracer, "_recreate", side_effect=blocking_recreate),
            mock.patch.object(aggregator, "shutdown", side_effect=recording_shutdown),
        ):
            rebuild = threading.Thread(target=self.tracer._ensure_post_fork_writer)
            rebuild.start()
            assert recreate_entered.wait(timeout=2)

            shutdown = threading.Thread(target=self.tracer.shutdown)
            shutdown.start()
            shutdown.join(timeout=0.2)
            # Stopping the inherited writer now would leave the rebuilt one running.
            assert shutdown.is_alive()

            release_recreate.set()
            rebuild.join(timeout=2)
            shutdown.join(timeout=2)

        assert not rebuild.is_alive()
        assert not shutdown.is_alive()
        assert stopped_writers == [aggregator.writer]
        assert aggregator.writer is not inherited_writer

    def test_tracer_shutdown_timeout_does_not_bound_post_fork_wait_outside_microvm(self):
        # Only MicroVM bounds this wait by the shutdown timeout; elsewhere shutdown still waits out the rebuild.
        # A pending rebuild, as left by a failed runtime identity refresh.
        self.tracer._post_fork_writer_pending = True
        recreate_entered = threading.Event()
        release_recreate = threading.Event()
        recreate = self.tracer._recreate

        def blocking_recreate(*args, **kwargs):
            recreate_entered.set()
            assert release_recreate.wait(timeout=2)
            recreate(*args, **kwargs)

        with (
            mock.patch("ddtrace._trace.tracer.supports_runtime_identity_refresh", return_value=False),
            mock.patch.object(self.tracer, "_recreate", side_effect=blocking_recreate),
        ):
            rebuild = threading.Thread(target=self.tracer._ensure_post_fork_writer)
            rebuild.start()
            assert recreate_entered.wait(timeout=2)

            shutdown = threading.Thread(target=self.tracer.shutdown, kwargs={"timeout": 0.01})
            shutdown.start()
            shutdown.join(timeout=0.2)
            assert shutdown.is_alive()

            release_recreate.set()
            rebuild.join(timeout=2)
            shutdown.join(timeout=2)

        assert not rebuild.is_alive()
        assert not shutdown.is_alive()

    def test_tracer_context_provider_shutdown(self):
        context = Context(trace_id=1, span_id=1)
        self.tracer.context_provider.activate(context)
        assert self.tracer.context_provider.active() == context
        self.tracer.shutdown()
        assert self.tracer.context_provider.active() is None


@pytest.mark.subprocess(env=dict(DD_AGENT_PORT=None, DD_AGENT_HOST=None, DD_TRACE_AGENT_URL=None))
def test_tracer_url_default():
    import ddtrace

    assert ddtrace.trace.tracer._span_aggregator.writer.intake_url == "http://localhost:8126"


@pytest.mark.subprocess()
def test_tracer_shutdown_no_timeout():
    from unittest import mock

    from ddtrace.trace import tracer as t

    with mock.patch.object(t._span_aggregator.writer, "stop") as mock_stop:
        with mock.patch.object(t._span_aggregator.writer, "join") as mock_join:
            t.shutdown()

    mock_stop.assert_called()
    mock_join.assert_not_called()


@pytest.mark.subprocess()
def test_tracer_shutdown_timeout():
    from unittest import mock

    from ddtrace.trace import tracer as t

    with mock.patch.object(t._span_aggregator.writer, "stop") as mock_stop:
        with t.trace("something"):
            pass

        t.shutdown(timeout=2)
    mock_stop.assert_called_once_with(2)


@pytest.mark.subprocess(
    err=b"Spans started after the tracer has been shut down will not be sent to the Datadog Agent: "
    b"<Span(id=2,trace_id=1,parent_id=None,name=span_created_after_shutdown)>.\n",
    parametrize={"USE_START_SPAN": ["true", "false"]},
)
def test_tracer_shutdown():
    import os
    from unittest import mock

    from ddtrace._trace.span import Span
    from ddtrace.trace import tracer as t

    t.shutdown()

    if os.environ.get("USE_START_SPAN") == "true":
        create_span = t.start_span
    else:
        create_span = t.trace

    with (
        mock.patch.object(t._span_aggregator.writer, "write") as mock_write,
        mock.patch.object(Span, "trace_id", new_callable=mock.PropertyMock) as mock_trace_id,
        mock.patch.object(Span, "span_id", new_callable=mock.PropertyMock) as mock_span_id,
    ):
        mock_trace_id.return_value = 1
        mock_span_id.return_value = 2
        create_span("span_created_after_shutdown").finish()

    mock_write.assert_not_called()


@pytest.mark.skip(reason="Fails to Pickle RateLimiter in the Tracer")
@pytest.mark.subprocess(env={"PYTHONWARNINGS": "ignore::DeprecationWarning"})
def test_tracer_fork():
    import contextlib
    import multiprocessing

    from ddtrace.trace import tracer as t

    original_pid = t._pid
    original_writer = t._span_aggregator.writer

    @contextlib.contextmanager
    def capture_failures(errors):
        try:
            yield
        except AssertionError as e:
            errors.put(e)

    def task(t, errors):
        # Start a new span to trigger process checking
        with t.trace("test", service="test"):
            # Assert we recreated the writer and have a new queue
            with capture_failures(errors):
                assert t._pid != original_pid
                assert t.writer is not original_writer
                assert t.writer._encoder is not original_writer._encoder

        # Assert the trace got written into the correct queue
        assert len(original_writer._encoder) == 0
        assert len(t.writer._encoder) == 1

    # Assert tracer in a new process correctly recreates the writer
    errors = multiprocessing.Queue()
    p = multiprocessing.Process(target=task, args=(t, errors))
    try:
        p.start()
    finally:
        p.join(timeout=2)

    assert errors.empty(), errors.get()

    # Ensure writing into the tracer in this process still works as expected
    with t.trace("test", service="test"):
        assert t._pid == original_pid
        assert t._span_aggregator.writer == original_writer
        assert t._span_aggregator.writer._encoder == original_writer._encoder

    # Assert the trace got written into the correct queue
    assert len(original_writer._encoder) == 1
    assert len(t._span_aggregator.writer._encoder) == 1


def test_tracer_with_version(tracer):
    # With global `config.version` defined
    with override_global_config(dict(version="1.2.3")):
        with tracer.trace("test.span") as span:
            assert span.get_tag(VERSION_KEY) == "1.2.3"

            # override manually
            span.set_tag(VERSION_KEY, "4.5.6")
            assert span.get_tag(VERSION_KEY) == "4.5.6"

    # With no `config.version` defined
    with tracer.trace("test.span") as span:
        assert span.get_tag(VERSION_KEY) is None

        # explicitly set in the span
        span.set_tag(VERSION_KEY, "1.2.3")
        assert span.get_tag(VERSION_KEY) == "1.2.3"

    # With global tags set
    tracer.set_tags({VERSION_KEY: "tags.version"})
    with override_global_config(dict(version="config.version")):
        with tracer.trace("test.span") as span:
            assert span.get_tag(VERSION_KEY) == "config.version"


def test_tracer_with_version_otel_semantics_enabled(tracer):
    # When DD_TRACE_OTEL_SEMANTICS_ENABLED=true, the tracer must NOT set the "version" tag
    # even if config.version is set
    with override_global_config(dict(version="1.2.3")):
        with mock.patch.object(ddtrace.config, "_otel_trace_semantics_enabled", True):
            with tracer.trace("test.span") as span:
                assert span.get_tag(VERSION_KEY) is None


def test_tracer_with_env_otel_semantics_enabled(tracer):
    # When DD_TRACE_OTEL_SEMANTICS_ENABLED=true, the tracer must NOT set the "env" tag
    # even if config.env is set
    with override_global_config(dict(env="prod")):
        with mock.patch.object(ddtrace.config, "_otel_trace_semantics_enabled", True):
            with tracer.trace("test.span") as span:
                assert span.get_tag(ENV_KEY) is None


def test_tracer_with_env(tracer):
    # With global `config.env` defined
    with override_global_config(dict(env="prod")):
        with tracer.trace("test.span") as span:
            assert span.get_tag(ENV_KEY) == "prod"

            # override manually
            span.set_tag(ENV_KEY, "prod-staging")
            assert span.get_tag(ENV_KEY) == "prod-staging"

    # With no `config.env` defined
    with tracer.trace("test.span") as span:
        assert span.get_tag(ENV_KEY) is None

        # explicitly set in the span
        span.set_tag(ENV_KEY, "prod-staging")
        assert span.get_tag(ENV_KEY) == "prod-staging"

    # With global tags set
    tracer.set_tags({ENV_KEY: "tags.env"})
    with override_global_config(dict(env="config.env")):
        with tracer.trace("test.span") as span:
            assert span.get_tag(ENV_KEY) == "config.env"


class EnvTracerTestCase(TracerTestCase):
    """Tracer test cases requiring environment variables."""

    @run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc"))
    def test_service_name_env(self):
        with self.start_span("") as span:
            pass
        span.assert_matches(
            service="mysvc",
        )

    @run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc"))
    def test_service_name_env_global_config(self):
        # Global config should have higher precedence than the environment variable
        with self.override_global_config(dict(service="overridesvc")):
            with self.start_span("") as span:
                pass
        span.assert_matches(
            service="overridesvc",
        )

    @run_in_subprocess(env_overrides=dict(DD_VERSION="0.1.2"))
    def test_version_no_global_service(self):
        # Version should be set if no service name is present
        with self.trace("") as span:
            span.assert_matches(
                meta={
                    VERSION_KEY: "0.1.2",
                },
            )

        # The version will not be tagged if the service is not globally
        # configured.
        with self.trace("root", service="rootsvc") as root:
            assert VERSION_KEY not in root.get_tags()
            with self.trace("child") as span:
                assert VERSION_KEY not in span.get_tags()

    @run_in_subprocess(env_overrides=dict(DD_SERVICE="django", DD_VERSION="0.1.2"))
    def test_version_service(self):
        # Fleshed out example of service and version tagging

        # Our app is called django, we provide DD_SERVICE=django and DD_VERSION=0.1.2

        with self.trace("django.request") as root:
            # Root span should be tagged
            assert root.service == "django"
            assert VERSION_KEY in root.get_tags() and root.get_tag(VERSION_KEY) == "0.1.2"

            # Child spans should be tagged
            with self.trace("") as child1:
                assert child1.service == "django"
                assert VERSION_KEY in child1.get_tags() and child1.get_tag(VERSION_KEY) == "0.1.2"

            # Version should not be applied to spans of a service that isn't user-defined
            with self.trace("mysql.query", service="mysql") as span:
                assert VERSION_KEY not in span.get_tags()
                # Child should also not have a version
                with self.trace("") as child2:
                    assert child2.service == "mysql"
                    assert VERSION_KEY not in child2.get_tags()

    @run_in_subprocess(env_overrides=dict(DD_SERVICE="django", DD_VERSION="0.1.2", DD_SERVICE_MAPPING="mysql:django"))
    def test_version_service_mapping(self):
        """When using DD_SERVICE_MAPPING we properly add version tag to appropriate spans"""

        # Our app is called django, we provide DD_SERVICE=django and DD_VERSION=0.1.2
        # mysql spans will get remapped to django via DD_SERVICE_MAPPING=mysql:django

        with self.trace("django.request") as root:
            # Root span should be tagged
            assert root.service == "django"
            assert VERSION_KEY in root.get_tags() and root.get_tag(VERSION_KEY) == "0.1.2"

            # Child spans should be tagged
            with self.trace("") as child1:
                assert child1.service == "django"
                assert VERSION_KEY in child1.get_tags() and child1.get_tag(VERSION_KEY) == "0.1.2"

            # Service name gets remapped to django and we get version tag applied
            with self.trace("mysql.query", service="mysql") as span:
                assert span.service == "django"
                assert VERSION_KEY in span.get_tags() and span.get_tag(VERSION_KEY) == "0.1.2"
                # Child should also have a version
                with self.trace("") as child2:
                    assert child2.service == "django"
                    assert VERSION_KEY in child2.get_tags() and child2.get_tag(VERSION_KEY) == "0.1.2"

    @run_in_subprocess(env_overrides=dict(AWS_LAMBDA_FUNCTION_NAME="my-func", DD_AGENT_HOST="localhost"))
    def test_detect_agent_config(self):
        assert isinstance(global_tracer._span_aggregator.writer, AgentWriterInterface)

    @run_in_subprocess(env_overrides=dict(DD_TAGS="key1:value1,key2:value2"))
    def test_dd_tags(self):
        assert self.tracer._tags.get("key1") == "value1"
        assert self.tracer._tags.get("key2") == "value2"

    @run_in_subprocess(env_overrides=dict(DD_TAGS="key1:value1,key2:value2, key3"))
    def test_dd_tags_invalid(self):
        assert self.tracer._tags.get("key1")
        assert self.tracer._tags.get("key2")
        assert not self.tracer._tags.get("key3")

    @run_in_subprocess(env_overrides=dict(DD_TAGS="service:mysvc,env:myenv,version:myvers"))
    def test_tags_from_DD_TAGS(self):
        with self.tracer.trace("test") as s:
            assert s.service == "mysvc"
            assert s.get_tag("env") == "myenv"
            assert s.get_tag("version") == "myvers"

    @run_in_subprocess(
        env_overrides=dict(
            DD_TAGS="service:s,env:e,version:v",
            DD_ENV="env",
            DD_SERVICE="svc",
            DD_VERSION="0.123",
        )
    )
    def test_tags_from_DD_TAGS_precedence(self):
        with global_tracer.trace("test") as s:
            assert s.service == "svc"
            assert s.get_tag("env") == "env"
            assert s.get_tag("version") == "0.123"

    @run_in_subprocess(env_overrides=dict(DD_TAGS="service:mysvc,env:myenv,version:myvers"))
    def test_tags_from_DD_TAGS_override(self):
        ddtrace.config.env = "env"
        ddtrace.config.service = "service"
        ddtrace.config.version = "0.123"
        with global_tracer.trace("test") as s:
            assert s.service == "service"
            assert s.get_tag("env") == "env"
            assert s.get_tag("version") == "0.123"


@pytest.mark.subprocess(
    env=dict(
        AWS_LAMBDA_FUNCTION_NAME="my-func", DD_AGENT_HOST="", DD_TRACE_AGENT_URL="", DATADOG_TRACE_AGENT_HOSTNAME=""
    )
)
def test_detect_agentless_env_with_lambda():
    import ddtrace
    from ddtrace.internal.serverless import has_aws_lambda_agent_extension
    from ddtrace.internal.serverless import in_aws_lambda
    from ddtrace.internal.writer import LogWriter

    assert in_aws_lambda()
    assert not has_aws_lambda_agent_extension()
    assert isinstance(ddtrace.tracer._span_aggregator.writer, LogWriter), (
        f"Expected LogWriter, got {ddtrace.tracer._span_aggregator.writer}"
    )


@pytest.mark.subprocess(env=dict(AWS_LAMBDA_FUNCTION_NAME="my-lambda-func"))
def test_service_name_defaults_to_lambda_function_name():
    import ddtrace

    assert ddtrace.config.service == "my-lambda-func"


@pytest.mark.subprocess(env=dict(AWS_LAMBDA_FUNCTION_NAME="my-lambda-func", DD_SERVICE="override-svc"))
def test_dd_service_takes_precedence_over_lambda_function_name():
    import ddtrace

    assert ddtrace.config.service == "override-svc"


def test_tracer_set_runtime_tags():
    with global_tracer.start_span("foobar") as span:
        pass

    assert len(span.get_tag("runtime-id"))

    with global_tracer.start_span("foobaz") as span2:
        pass

    assert span.get_tag("runtime-id") == span2.get_tag("runtime-id")


def _test_tracer_runtime_tags_fork_task(tracer, q):
    span = tracer.start_span("foobaz")
    q.put(span.get_tag("runtime-id"))
    span.finish()


@pytest.mark.skip(reason="Fails to Pickle RateLimiter in the Tracer")
@pytest.mark.subprocess(env={"PYTHONWARNINGS": "ignore::DeprecationWarning"})
def test_tracer_runtime_tags_fork():
    import multiprocessing

    from ddtrace.trace import tracer
    from tests.tracer.test_tracer import _test_tracer_runtime_tags_fork_task

    span = tracer.start_span("foobar")
    span.finish()

    q = multiprocessing.Queue()
    p = multiprocessing.Process(target=_test_tracer_runtime_tags_fork_task, args=(tracer, q))
    p.start()
    p.join(60)

    children_tag = q.get()
    assert children_tag != span.get_tag("runtime-id")


def test_tracer_runtime_tags_cross_execution(tracer):
    ctx = Context(trace_id=12, span_id=21)
    tracer.context_provider.activate(ctx)
    with tracer.trace("span") as span:
        pass
    assert span.get_tag("runtime-id") is not None
    assert span.get_metric(PID) is not None


@pytest.mark.subprocess(parametrize={"DD_TRACE_ENABLED": ["true", "false"]})
def test_enable():
    import os

    from ddtrace.trace import tracer as t2

    if os.environ["DD_TRACE_ENABLED"] == "true":
        assert t2.enabled
    else:
        assert not t2.enabled


@pytest.mark.subprocess(
    err=b"Shutting down tracer with 2 spans. "
    b"These spans will not be sent to Datadog: "
    b"trace_id=123 parent_id=None span_id=456 name=unfinished_span1 "
    b"resource=my_resource1 started=1234567890.0 sampling_priority=2, "
    b"trace_id=123 parent_id=456 span_id=666 name=unfinished_span2 "
    b"resource=my_resource1 started=1987654321.0 sampling_priority=2\n"
)
def test_unfinished_span_warning_log():
    """Test that a warning log is emitted when the tracer is shut down with unfinished spans."""
    from ddtrace.constants import USER_KEEP
    from ddtrace.trace import tracer

    # Create two unfinished spans
    span1 = tracer.trace("unfinished_span1", service="my_service", resource="my_resource1")
    span2 = tracer.trace("unfinished_span2", service="my_service", resource="my_resource1")
    # hardcode the trace_id, parent_id, span_id, sampling decision and start time to make the test deterministic
    span1.trace_id = 123
    span1.parent_id = 0
    span1.span_id = 456
    span1.start = 1234567890  # Fri Feb 13 2009 23:31:30 GMT (realistic Unix timestamp)
    span1._override_sampling_decision(USER_KEEP)
    span2.trace_id = 123
    span2.parent_id = 456
    span2.span_id = 666
    span2.start = 1987654321  # Wed Oct 17 2033 11:32:01 GMT (future but realistic)
    span2._override_sampling_decision(USER_KEEP)


@pytest.mark.subprocess(parametrize={"DD_TRACE_ENABLED": ["true", "false"]})
def test_threaded_import():
    import threading

    def thread_target():
        import ddtrace  # noqa: F401

    t = threading.Thread(target=thread_target)
    t.start()
    t.join(60)


def test_runtime_id_parent_only(tracer):
    # Parent spans should have runtime-id
    with tracer.trace("test") as s:
        rtid = s.get_tag("runtime-id")
        assert isinstance(rtid, str)

        # Child spans should not
        with tracer.trace("test2") as s2:
            assert s2.get_tag("runtime-id") is None

    # Parent spans should have runtime-id
    s = tracer.trace("test")
    s.finish()
    rtid = s.get_tag("runtime-id")
    assert isinstance(rtid, str)


@pytest.mark.subprocess(env={"PYTHONWARNINGS": "ignore::DeprecationWarning"})
def test_runtime_id_fork():
    import os

    from ddtrace.trace import tracer

    s = tracer.trace("test")
    s.finish()

    rtid = s.get_tag("runtime-id")
    assert isinstance(rtid, str)

    pid = os.fork()

    if pid == 0:
        # child
        s = tracer.trace("test")
        s.finish()

        rtid_child = s.get_tag("runtime-id")
        assert isinstance(rtid_child, str)
        assert rtid != rtid_child
        os._exit(12)

    _, status = os.waitpid(pid, 0)
    exit_code = os.WEXITSTATUS(status)
    assert exit_code == 12


def test_filters(tracer, test_spans):
    class FilterAll:
        def process_trace(self, trace):
            return None

    tracer.configure(trace_processors=[FilterAll()])

    with tracer.trace("root"):
        with tracer.trace("child"):
            pass

    spans = test_spans.pop()
    assert len(spans) == 0

    class FilterMutate:
        def __init__(self, key, value):
            self.key = key
            self.value = value

        def process_trace(self, trace):
            for s in trace:
                s.set_tag(self.key, self.value)
            return trace

    tracer.configure(trace_processors=[FilterMutate("boop", "beep")])

    with tracer.trace("root"):
        with tracer.trace("child"):
            pass

    spans = test_spans.pop()
    assert len(spans) == 2
    s1, s2 = spans
    assert s1.get_tag("boop") == "beep"
    assert s2.get_tag("boop") == "beep"

    # Test multiple filters
    tracer.configure(trace_processors=[FilterMutate("boop", "beep"), FilterMutate("mats", "sundin")])

    with tracer.trace("root"):
        with tracer.trace("child"):
            pass

    spans = test_spans.pop()
    assert len(spans) == 2
    for s in spans:
        assert s.get_tag("boop") == "beep"
        assert s.get_tag("mats") == "sundin"

    class FilterBroken:
        def process_trace(self, trace):
            _ = 1 / 0

    tracer.configure(trace_processors=[FilterBroken()])

    with tracer.trace("root"):
        with tracer.trace("child"):
            pass

    spans = test_spans.pop()
    assert len(spans) == 2

    tracer.configure(trace_processors=[FilterMutate("boop", "beep"), FilterBroken()])
    with tracer.trace("root"):
        with tracer.trace("child"):
            pass

    spans = test_spans.pop()
    assert len(spans) == 2
    for s in spans:
        assert s.get_tag("boop") == "beep"


def test_early_exit(tracer, test_spans):
    s1 = tracer.trace("1")
    s2 = tracer.trace("2")
    with (
        mock.patch.object(logging.Logger, "debug") as mock_logger,
        mock.patch.object(logging.Logger, "isEnabledFor", return_value=True),
    ):
        s1.finish()
        s2.finish()

    calls = [
        mock.call("span %r closing after its parent %r, this is an error when not using async", s2, s1),
    ]
    mock_logger.assert_has_calls(calls)
    assert s1.parent_id is None
    assert s2.parent_id == s1.span_id

    traces = test_spans.pop_traces()
    assert len(traces) == 1
    assert len(traces[0]) == 2

    s1 = tracer.trace("1-1")
    s1.finish()
    assert s1.parent_id is None

    s1 = tracer.trace("1-2")
    s1.finish()
    assert s1.parent_id is None


class TestPartialFlush(TracerTestCase):
    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(DD_TRACE_PARTIAL_FLUSH_ENABLED="true", DD_TRACE_PARTIAL_FLUSH_MIN_SPANS="5")
    )
    def test_partial_flush(self):
        root = self.tracer.trace("root")
        for i in range(5):
            self.tracer.trace("child%s" % i).finish()

        traces = self.pop_traces()
        assert len(traces) == 1
        assert len(traces[0]) == 5
        assert [s.name for s in traces[0]] == ["child0", "child1", "child2", "child3", "child4"]

        root.finish()
        traces = self.pop_traces()
        assert len(traces) == 1
        assert len(traces[0]) == 1
        assert traces[0][0].name == "root"

    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(DD_TRACE_PARTIAL_FLUSH_ENABLED="true", DD_TRACE_PARTIAL_FLUSH_MIN_SPANS="1")
    )
    def test_partial_flush_too_many(self):
        root = self.tracer.trace("root")
        for i in range(5):
            self.tracer.trace("child%s" % i).finish()

        traces = self.pop_traces()
        assert len(traces) == 5
        for t in traces:
            assert len(t) == 1
        assert [t[0].name for t in traces] == ["child0", "child1", "child2", "child3", "child4"]
        for t in traces:
            assert t[0].parent_id == root.span_id

        root.finish()
        traces = self.pop_traces()
        assert len(traces) == 1
        assert traces[0][0].name == "root"

    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(DD_TRACE_PARTIAL_FLUSH_ENABLED="true", DD_TRACE_PARTIAL_FLUSH_MIN_SPANS="6")
    )
    def test_partial_flush_too_few(self):
        root = self.tracer.trace("root")
        for i in range(5):
            self.tracer.trace("child%s" % i).finish()

        traces = self.pop_traces()
        assert len(traces) == 0
        root.finish()
        traces = self.pop_traces()
        assert len(traces) == 1
        assert [s.name for s in traces[0]] == ["root", "child0", "child1", "child2", "child3", "child4"]

    @TracerTestCase.run_in_subprocess(
        env_overrides=dict(DD_TRACE_PARTIAL_FLUSH_ENABLED="true", DD_TRACE_PARTIAL_FLUSH_MIN_SPANS="2")
    )
    def test_partial_flush_shares_trace_level_state(self):
        """A partial-flushed chunk's root must share trace-level state with the
        trace's local root. Sampling is applied to the local root during processing
        and read back off the chunk root, so both must reference the same _metrics
        (which holds the sampling priority) and _meta dicts.
        """
        root = self.tracer.trace("root")
        self.tracer.trace("child0").finish()
        self.tracer.trace("child1").finish()  # >= 2 finished -> partial flush

        traces = self.pop_traces()
        assert len(traces) == 1
        chunk = traces[0]
        chunk_root = chunk[0]
        local_root = chunk_root._local_root
        assert local_root is root
        # single source of truth for trace-level state
        assert chunk_root.context._metrics is local_root.context._metrics
        assert chunk_root.context._meta is local_root.context._meta
        # the sampling decision applied to the local root is visible on the chunk root
        # (they are the same _metrics dict, asserted above, so this reads through to it)
        assert chunk_root.context.sampling_priority is not None
        root.finish()


def test_child_span_shares_trace_level_state(tracer):
    """A child span's context shares the root's _meta/_metrics/_baggage, so
    sampling/baggage/origin set anywhere in the trace is consistent, while each span
    keeps its own trace_id/span_id.
    """
    with tracer.trace("root") as root:
        with tracer.trace("child"):
            with tracer.trace("grandchild") as grandchild:
                # each span's context carries its own ids
                assert grandchild.context.trace_id == root.context.trace_id
                assert grandchild.context.span_id == grandchild.span_id

                # a mutation via a descendant is visible on the root, proving the
                # shared _metrics (sampling), _baggage (baggage) and _meta (origin)
                grandchild.context.sampling_priority = 2
                grandchild.context.set_baggage_item("bkey", "bval")
                grandchild.context.dd_origin = "synthetics"
                assert root.context.sampling_priority == 2
                assert root.context.get_baggage_item("bkey") == "bval"
                assert root.context.dd_origin == "synthetics"


def test_unicode_config_vals():
    with override_global_config(dict(version="😇", env="😇")):
        with global_tracer.trace("1"):
            pass
    global_tracer.flush()


def test_ctx(tracer, test_spans):
    with tracer.trace("test") as s1:
        assert tracer.current_span() == s1
        assert tracer.current_root_span() == s1
        assert tracer.current_trace_context().trace_id == s1.trace_id
        assert tracer.current_trace_context().span_id == s1.span_id

        with tracer.trace("test2") as s2:
            assert tracer.current_span() == s2
            assert tracer.current_root_span() == s1
            assert tracer.current_trace_context().trace_id == s1.trace_id
            assert tracer.current_trace_context().span_id == s2.span_id

            with tracer.trace("test3") as s3:
                assert tracer.current_span() == s3
                assert tracer.current_root_span() == s1
                assert tracer.current_trace_context().trace_id == s1.trace_id
                assert tracer.current_trace_context().span_id == s3.span_id

            assert tracer.current_trace_context().trace_id == s1.trace_id
            assert tracer.current_trace_context().span_id == s2.span_id

        with tracer.trace("test4") as s4:
            assert tracer.current_span() == s4
            assert tracer.current_root_span() == s1
            assert tracer.current_trace_context().trace_id == s1.trace_id
            assert tracer.current_trace_context().span_id == s4.span_id

        assert tracer.current_span() == s1
        assert tracer.current_root_span() == s1

    assert tracer.current_span() is None
    assert tracer.current_root_span() is None
    assert s1.parent_id is None
    assert s2.parent_id == s1.span_id
    assert s3.parent_id == s2.span_id
    assert s4.parent_id == s1.span_id
    assert s1.trace_id == s2.trace_id == s3.trace_id == s4.trace_id
    # Agent based sampling may set the sampling priority to either 0 or 1.
    assert s1.get_metric(_SAMPLING_PRIORITY_KEY) in (AUTO_KEEP, AUTO_REJECT)
    assert s2.get_metric(_SAMPLING_PRIORITY_KEY) is None
    assert _ORIGIN_KEY not in s1.get_tags()

    t = test_spans.pop_traces()
    assert len(t) == 1
    assert len(t[0]) == 4
    _s1, _s2, _s3, _s4 = t[0]
    assert s1 == _s1
    assert s2 == _s2
    assert s3 == _s3
    assert s4 == _s4

    with tracer.trace("s") as s:
        assert s.parent_id is None
        assert s.trace_id != s1.trace_id


def test_multithreaded(tracer, test_spans):
    def target():
        with tracer.trace("s1"):
            with tracer.trace("s2"):
                pass
            with tracer.trace("s3"):
                pass

    for _ in range(1000):
        ts = [threading.Thread(target=target) for _ in range(10)]
        for t in ts:
            t.start()

        for t in ts:
            t.join()

        traces = test_spans.pop_traces()
        assert len(traces) == 10

        for trace in traces:
            assert len(trace) == 3


def test_ctx_distributed(tracer, test_spans):
    # Test activating an invalid context.
    ctx = Context(span_id=None, trace_id=None)
    tracer.context_provider.activate(ctx)
    assert tracer.current_span() is None

    with tracer.trace("test") as s1:
        assert tracer.current_span() == s1
        assert tracer.current_root_span() == s1
        assert tracer.current_trace_context().trace_id == s1.trace_id
        assert tracer.current_trace_context().span_id == s1.span_id
        assert s1.parent_id is None

    trace = test_spans.pop_traces()
    assert len(trace) == 1

    # Test activating a valid context.
    ctx = Context(span_id=1234, trace_id=4321, sampling_priority=2, dd_origin="somewhere")
    tracer.context_provider.activate(ctx)
    assert tracer.current_span() is None
    assert (
        tracer.current_trace_context()
        == tracer.context_provider.active()
        == Context(span_id=1234, trace_id=4321, sampling_priority=2, dd_origin="somewhere")
    )

    with tracer.trace("test2") as s2:
        assert tracer.current_span() == s2
        assert tracer.current_root_span() == s2
        assert tracer.current_trace_context().trace_id == s2.trace_id == 4321
        assert tracer.current_trace_context().span_id == s2.span_id
        assert s2.parent_id == 1234

    trace = test_spans.pop_traces()
    assert len(trace) == 1
    assert s2.get_metric(_SAMPLING_PRIORITY_KEY) == 2
    assert s2.get_tag(_ORIGIN_KEY) == "somewhere"


def test_manual_keep(tracer, test_spans):
    # On a root span
    with tracer.trace("asdf") as s:
        s.set_tag(MANUAL_KEEP_KEY)  # ast-grep-ignore: span-set-tag-manual-keep
    spans = test_spans.pop()
    assert spans[0].get_metric(_SAMPLING_PRIORITY_KEY) is USER_KEEP

    # On a child span
    with tracer.trace("asdf"):
        with tracer.trace("child") as s:
            s.set_tag(MANUAL_KEEP_KEY)  # ast-grep-ignore: span-set-tag-manual-keep
    spans = test_spans.pop()
    assert spans[0].get_metric(_SAMPLING_PRIORITY_KEY) is USER_KEEP


def test_manual_keep_then_drop(tracer, test_spans):
    # Test changing the value before finish.
    with tracer.trace("asdf") as root:
        with tracer.trace("child") as child:
            child.set_tag(MANUAL_KEEP_KEY)  # ast-grep-ignore: span-set-tag-manual-keep
        root.set_tag(MANUAL_DROP_KEY)  # ast-grep-ignore: span-set-tag-manual-drop
    spans = test_spans.pop()
    assert spans[0].get_metric(_SAMPLING_PRIORITY_KEY) is USER_REJECT


def test_manual_drop(tracer, test_spans):
    # On a root span
    with tracer.trace("asdf") as s:
        s.set_tag(MANUAL_DROP_KEY)  # ast-grep-ignore: span-set-tag-manual-drop
    spans = test_spans.pop()
    assert spans[0].get_metric(_SAMPLING_PRIORITY_KEY) is USER_REJECT

    # On a child span
    with tracer.trace("asdf"):
        with tracer.trace("child") as s:
            s.set_tag(MANUAL_DROP_KEY)  # ast-grep-ignore: span-set-tag-manual-drop
    spans = test_spans.pop()
    assert spans[0].get_metric(_SAMPLING_PRIORITY_KEY) is USER_REJECT


@mock.patch("ddtrace.internal.hostname.get_hostname")
def test_get_report_hostname_enabled(get_hostname, tracer, test_spans):
    get_hostname.return_value = "test-hostname"
    with override_global_config(dict(_report_hostname=True)):
        with tracer.trace("span"):
            with tracer.trace("child"):
                pass

    spans = test_spans.pop()
    root = spans[0]
    child = spans[1]
    assert root.get_tag(_HOSTNAME_KEY) == "test-hostname"
    assert child.get_tag(_HOSTNAME_KEY) is None


@mock.patch("ddtrace.internal.hostname.get_hostname")
def test_get_report_hostname_disabled(get_hostname, tracer, test_spans):
    get_hostname.return_value = "test-hostname"
    with override_global_config(dict(_report_hostname=False)):
        with tracer.trace("span"):
            with tracer.trace("child"):
                pass

    spans = test_spans.pop()
    root = spans[0]
    child = spans[1]
    assert root.get_tag(_HOSTNAME_KEY) is None
    assert child.get_tag(_HOSTNAME_KEY) is None


@pytest.mark.subprocess(env={"DD_TRACE_REPORT_HOSTNAME": None, "DD_AGENTLESS_ENABLED": None}, err=None)
def test_get_report_hostname_default():
    from unittest import mock

    from ddtrace import config
    from ddtrace.constants import _HOSTNAME_KEY
    from ddtrace.trace import tracer

    assert config._report_hostname is False
    with mock.patch("ddtrace.internal.hostname.get_hostname", return_value="test-hostname"):
        with tracer.trace("span") as root:
            with tracer.trace("child") as child:
                pass

    assert root.get_tag(_HOSTNAME_KEY) is None
    assert child.get_tag(_HOSTNAME_KEY) is None


def test_non_active_span(tracer, test_spans):
    with tracer.start_span("test", activate=False):
        assert tracer.current_span() is None
        assert tracer.current_root_span() is None
    assert tracer.current_span() is None
    assert tracer.current_root_span() is None
    traces = test_spans.pop_traces()
    assert len(traces) == 1
    assert len(traces[0]) == 1

    with tracer.start_span("test1", activate=False):
        with tracer.start_span("test2", activate=False):
            assert tracer.current_span() is None
            assert tracer.current_root_span() is None
    assert tracer.current_span() is None
    assert tracer.current_root_span() is None
    traces = test_spans.pop_traces()
    assert len(traces) == 2

    with tracer.start_span("active", activate=True) as active:
        with tracer.start_span("non active", child_of=active, activate=False):
            assert tracer.context_provider.active() is active
            assert tracer.current_root_span() is active
        assert tracer.context_provider.active() is active
        assert tracer.current_root_span() is active
    traces = test_spans.pop_traces()
    assert len(traces) == 1
    assert len(traces[0]) == 2


@pytest.mark.parametrize(
    "user_provided,initial_source,expected_source",
    [
        # DD_SERVICE equals the inferred service: the user-provided source is kept.
        (True, "m", "m"),
        # No DD_SERVICE and no source yet: the span gets the integration name.
        (False, None, "myint"),
    ],
)
def test_service_source_for_inferred_base_service(tracer, user_provided, initial_source, expected_source):
    with override_global_config(dict(service="myapp")):
        with mock.patch.object(config, "_inferred_base_service", "myapp"):
            with mock.patch.object(config, "_is_user_provided_service", user_provided):
                with tracer.trace("op") as span:
                    span.service = "myapp"
                    span._set_attribute(COMPONENT, "myint")
                    if initial_source is not None:
                        span._set_attribute(_SERVICE_SOURCE, initial_source)

    assert span.service == "myapp"
    assert span.get_tag(_SERVICE_SOURCE) == expected_source


def test_service_mapping():
    @contextlib.contextmanager
    def override_service_mapping(service_mapping):
        with override_env(dict(DD_SERVICE_MAPPING=service_mapping)):
            assert ddtrace.config.service_mapping == {}
            ddtrace.config.service_mapping = Config().service_mapping
            yield
            ddtrace.config.service_mapping = {}

    # Test single mapping
    with override_service_mapping("foo:bar"), global_tracer.trace("renaming", service="foo") as span:
        assert span.service == "bar"

    # Test multiple mappings
    with override_service_mapping("foo:bar,sna:fu"), global_tracer.trace("renaming", service="sna") as span:
        assert span.service == "fu"

    # Test colliding mappings
    with override_service_mapping("foo:bar,foo:foobar"), global_tracer.trace("renaming", service="foo") as span:
        assert span.service == "foobar"

    # Test invalid service mapping
    with override_service_mapping("foo;bar,sna:fu"):
        with global_tracer.trace("passthru", service="foo") as _:
            assert _.service == "foo"
        with global_tracer.trace("renaming", "sna") as _:
            assert _.service == "fu"


@pytest.mark.subprocess(env={"DD_TRACE_AGENT_URL": "bad://localhost:1234"})
def test_bad_agent_url():
    import pytest

    with pytest.raises(ValueError) as e:
        from ddtrace.trace import tracer  # noqa: F401

    assert (
        str(e.value)
        == "Unsupported protocol 'bad' in intake URL 'bad://localhost:1234'. Must be one of: http, https, unix"
    )


@pytest.mark.subprocess(env={"DD_TRACE_AGENT_URL": "unix://"})
def test_bad_agent_url_invalid_path():
    import pytest

    with pytest.raises(ValueError) as e:
        from ddtrace.trace import tracer  # noqa: F401
    assert str(e.value) == "Invalid file path in intake URL 'unix://'"


@pytest.mark.subprocess(env={"DD_TRACE_AGENT_URL": "http://"})
def test_bad_agent_url_invalid_hostname():
    import pytest

    with pytest.raises(ValueError) as e:
        from ddtrace.trace import tracer  # noqa: F401
    assert str(e.value) == "Invalid hostname in intake URL 'http://'"


def test_context_priority(tracer, test_spans):
    """Assigning a sampling_priority should not affect if the trace is sent to the agent"""
    for p in [USER_REJECT, AUTO_REJECT, AUTO_KEEP, USER_KEEP, None, 999]:
        with tracer.trace("span_%s" % p) as span:
            span.context.sampling_priority = p

        # Spans should always be written regardless of sampling priority since
        # the agent needs to know the sampling decision.
        spans = test_spans.pop()
        assert len(spans) == 1, "trace should be sampled"
        if p in [USER_REJECT, AUTO_REJECT, AUTO_KEEP, USER_KEEP]:
            assert spans[0].get_metric(_SAMPLING_PRIORITY_KEY) == p


def test_spans_sampled_out(tracer, test_spans):
    with tracer.trace("root") as span:
        span.context.sampling_priority = 0
        with tracer.trace("child") as span:
            span.context.sampling_priority = 0
        with tracer.trace("child") as span:
            span.context.sampling_priority = 0

    spans = test_spans.pop()
    assert len(spans) == 3
    for span in spans:
        assert span.context.sampling_priority <= 0


def test_spans_sampled_one(tracer, test_spans):
    with tracer.trace("root") as span:
        span.context.sampling_priority = 0
        with tracer.trace("child") as span:
            span.context.sampling_priority = 0
        with tracer.trace("child") as span:
            span.context.sampling_priority = 1

    spans = test_spans.pop()
    assert len(spans) == 3


def test_spans_sampled_all(tracer, test_spans):
    with tracer.trace("root") as span:
        span.context.sampling_priority = 1
        with tracer.trace("child") as span:
            span.context.sampling_priority = 1
        with tracer.trace("child") as span:
            span.context.sampling_priority = 1

    spans = test_spans.pop()
    assert len(spans) == 3


def test_closing_other_context_spans_single_span(tracer, test_spans):
    """
    Ensure that a span created in one thread can be finished in another without
    breaking the active span management.
    """

    def _target(span):
        assert tracer.current_span() is None
        span.finish()
        assert tracer.current_span() is None

    span = tracer.trace("main thread")
    assert tracer.current_span() is span
    t1 = threading.Thread(target=_target, args=(span,))
    t1.start()
    t1.join(60)
    assert tracer.current_span() is None

    spans = test_spans.pop()
    assert len(spans) == 1


def test_closing_other_context_spans_multi_spans(tracer, test_spans):
    """
    Ensure that spans created in one thread can be finished in another without
    breaking the active span management.
    """

    def _target(span):
        assert tracer.current_span() is None
        span.finish()
        assert tracer.current_span() is None

    root = tracer.trace("root span")
    span = tracer.trace("child span")
    assert tracer.current_span() is span
    t1 = threading.Thread(target=_target, args=(span,))
    t1.start()
    t1.join(60)
    assert tracer.current_span() is root
    root.finish()

    spans = test_spans.pop()
    assert len(spans) == 2


@pytest.mark.subprocess(err=None, env={"PYTHONWARNINGS": "ignore::DeprecationWarning"})
def test_fork_manual_span_same_context():
    import ddtrace.auto  # noqa

    import os

    from ddtrace.trace import tracer

    span = tracer.trace("test")
    span.context.set_baggage_item("key", "value")
    span.context._meta["_dd.p.dm"] = "-1"
    pid = os.fork()

    if pid == 0:
        child = tracer.start_span("child", child_of=span)
        assert child.parent_id == span.span_id
        assert child._parent is None
        # Ensure the child context is the same as the parent context
        assert child.context == span.context
        # No more current span strong reference to avoid memory leaks.
        assert tracer.current_span() is None
        child.finish()
        os._exit(12)

    span.finish()
    _, status = os.waitpid(pid, 0)
    exit_code = os.WEXITSTATUS(status)
    assert exit_code == 12


@pytest.mark.subprocess(err=None, env={"PYTHONWARNINGS": "ignore::DeprecationWarning"})
def test_fork_manual_span_different_contexts():
    import ddtrace.auto  # noqa

    import os

    from ddtrace.trace import tracer

    span = tracer.start_span("test")
    pid = os.fork()

    if pid == 0:
        child = tracer.start_span("child", child_of=span)
        assert child.parent_id == span.span_id
        assert child._parent is None
        assert tracer.current_span() is None
        child.finish()
        os._exit(12)

    span.finish()
    _, status = os.waitpid(pid, 0)
    exit_code = os.WEXITSTATUS(status)
    assert exit_code == 12


@pytest.mark.subprocess(err=None, env={"PYTHONWARNINGS": "ignore::DeprecationWarning"})
def test_fork_pid():
    import ddtrace.auto  # noqa

    import os

    from ddtrace.constants import PID
    from ddtrace.trace import tracer

    root = tracer.trace("root_span")
    assert root.get_tag("runtime-id") is not None
    assert root.get_metric(PID) is not None

    pid = os.fork()

    if pid:
        child1 = tracer.trace("span1")
        assert child1.get_tag("runtime-id") is None
        assert child1.get_metric(PID) is None
        child1.finish()
    else:
        child2 = tracer.trace("span2")
        assert child2.get_tag("runtime-id") is not None
        assert child2.get_metric(PID) is not None
        child2.finish()
        os._exit(12)

    root.finish()
    _, status = os.waitpid(pid, 0)
    exit_code = os.WEXITSTATUS(status)
    assert exit_code == 12


@pytest.mark.skipif(sys.platform != "linux", reason="tracer metadata is stored in a memfd on Linux only")
@pytest.mark.subprocess(err=None, env={"PYTHONWARNINGS": "ignore::DeprecationWarning"})
def test_fork_republishes_tracer_metadata_linux():
    import os
    from unittest.mock import patch

    import msgpack

    import ddtrace.auto  # noqa
    from ddtrace.internal.runtime import get_runtime_id
    from ddtrace.trace import tracer

    with patch.object(tracer, "_store_metadata", wraps=tracer._store_metadata) as store_metadata:
        pid = os.fork()

    if pid == 0:
        store_metadata.assert_called_once_with()
        metadata = []
        for fd in os.listdir("/proc/self/fd"):
            path = "/proc/self/fd/" + fd
            try:
                if not os.readlink(path).startswith("/memfd:datadog-tracer-info-"):
                    continue
                with open(path, "rb") as file:
                    metadata.append(msgpack.unpackb(file.read(), raw=False))
            except FileNotFoundError:
                continue

        runtime_id = None
        for entry in metadata:
            if "runtime_id" in entry:
                runtime_id = entry["runtime_id"]
                break

        assert runtime_id == get_runtime_id()
        os._exit(12)

    _, status = os.waitpid(pid, 0)
    exit_code = os.WEXITSTATUS(status)
    assert exit_code == 12


@pytest.mark.subprocess
def test_tracer_api_version():
    from ddtrace.internal.encoding import MsgpackEncoderV05
    from ddtrace.trace import tracer as t

    assert isinstance(t._span_aggregator.writer._encoder, MsgpackEncoderV05)


@pytest.mark.subprocess(parametrize={"DD_TRACE_ENABLED": ["true", "false"]})
def test_tracer_memory_leak_span_processors():
    """
    Test whether the tracer or span processors will hold onto
    span references after the trace is complete.

    This is a regression test for the tracer not calling on_span_finish
    of SpanAggregator when the tracer was disabled and traces leaking.
    """
    import gc
    import weakref

    from ddtrace.trace import TraceFilter
    from ddtrace.trace import tracer as t

    spans = weakref.WeakSet()

    # Filter to ensure we don't send the traces to the writer
    class DropAllFilter(TraceFilter):
        def process_trace(self, trace):
            return None

    t.configure(trace_processors=[DropAllFilter()])

    for _ in range(5):
        with t.trace("test") as span:
            spans.add(span)

    # Be sure to dereference the last Span held by the local variable `span`
    span = None
    t.flush()

    # Force gc
    gc.collect()
    assert len(spans) == 0


def test_top_level(tracer):
    with tracer.trace("parent", service="my-svc") as parent_span:
        assert parent_span._is_top_level
        with tracer.trace("child") as child_span:
            assert not child_span._is_top_level
            with tracer.trace("subchild") as subchild_span:
                assert not subchild_span._is_top_level
            with tracer.trace("subchild2", service="svc-2") as subchild_span2:
                assert subchild_span2._is_top_level

    with tracer.trace("parent", service="my-svc") as parent_span:
        assert parent_span._is_top_level
        with tracer.trace("child", service="child-svc") as child_span:
            assert child_span._is_top_level
        with tracer.trace("child2", service="child-svc") as child_span2:
            assert child_span2._is_top_level


def test_gc_not_used_on_root_spans():
    gc.freeze()

    with ddtrace.tracer.trace("test-event"):
        pass

    # There should be no more span objects lingering around.
    assert not any(str(obj).startswith("<Span") for obj in gc.get_objects())

    # To check the exact nature of the objects and their references, use the following:

    # for i, obj in enumerate(objects):
    #     print("--------------------")
    #     print(f"object {i}:", obj)
    #     print("referrers:", [f"object {objects.index(r)}" for r in gc.get_referrers(obj)[:-2]])
    #     print("referents:", [f"object {objects.index(r)}" if r in objects else r for r in gc.get_referents(obj)])
    #     print("--------------------")


@pytest.mark.subprocess(env=dict(AWS_LAMBDA_FUNCTION_NAME="my-func"))
def test_detect_agent_config_with_lambda_extension():
    from unittest import mock

    def mock_os_path_exists(path):
        return path == "/opt/extensions/datadog-agent"

    with mock.patch("os.path.exists", side_effect=mock_os_path_exists):
        import ddtrace
        from ddtrace.internal.writer import AgentWriterInterface
        from ddtrace.trace import tracer

        assert ddtrace.internal.serverless.in_aws_lambda()

        assert ddtrace.internal.serverless.has_aws_lambda_agent_extension()

        assert isinstance(tracer._span_aggregator.writer, AgentWriterInterface)
        assert tracer._span_aggregator.writer._sync_mode


@pytest.mark.subprocess()
def test_multiple_tracer_instances():
    from unittest import mock

    import ddtrace

    assert ddtrace.trace.tracer is not None
    with mock.patch("ddtrace._trace.tracer.log") as log:
        ddtrace.trace.Tracer()
    log.error.assert_called_once_with(
        "Initializing multiple Tracer instances is not supported. Use ``ddtrace.trace.tracer`` instead.",
    )


def test_span_creation_with_context(tracer):
    """Test that a span created with a Context parent correctly sets its parent context.

    This test verifies that when a span is created with a Context object as its parent,
    the span's _parent_context attribute is properly set to that Context.
    """

    context = Context(trace_id=123, span_id=321)
    with tracer.start_span("s1", child_of=context) as span:
        assert span._parent_context == context


def test_activate_context_propagates_to_child_spans(tracer):
    """Test that activating a context properly propagates to child spans.

    This test verifies that when a context is activated using _activate_context:
    1. Child spans created within the context inherit the trace_id and parent_id
    2. Multiple child spans within the same context maintain consistent parentage
    3. Spans created outside the context have different trace_id and parent_id
    """
    with tracer._activate_context(Context(trace_id=1, span_id=1)):
        with tracer.trace("child1") as c1:
            assert c1.trace_id == 1
            assert c1.parent_id == 1

        with tracer.trace("child1") as c2:
            assert c2.trace_id == 1
            assert c2.parent_id == 1

    with tracer.trace("root") as root:
        assert root.trace_id != 1
        assert root.parent_id != 1


def test_activate_context_nesting_and_restoration(tracer):
    """Test that context activation properly handles nesting and restoration.

    This test verifies that:
    1. A context can be activated and its values are accessible
    2. A nested context can be activated and its values override the outer context
    3. When the nested context exits, the outer context is properly restored
    4. An empty nested context clears and then restores the outer context
    5. When all contexts exit, the active context is None
    """

    with tracer._activate_context(Context(trace_id=1, span_id=1)):
        active = tracer.context_provider.active()
        assert active.trace_id == 1
        assert active.span_id == 1

        with tracer._activate_context(Context(trace_id=2, span_id=2)):
            active = tracer.context_provider.active()
            assert active.trace_id == 2
            assert active.span_id == 2

        active = tracer.context_provider.active()
        assert active.trace_id == 1
        assert active.span_id == 1

        with tracer._activate_context(None):
            assert tracer.context_provider.active() is None

        assert tracer.context_provider.active() is active

    assert tracer.context_provider.active() is None


@pytest.mark.parametrize("initial_compute_stats", [True, False])
@pytest.mark.parametrize("stats_while_opted_out", [None, True, False])
@pytest.mark.parametrize("compute_stats_enabled", [None, True, False])
def test_standalone_shadows_compute_stats(tracer, initial_compute_stats, stats_while_opted_out, compute_stats_enabled):
    """Opting out must not rewrite the user's stats preference.

    Standalone mode shadows the setting in the writer and processors via their
    opt-out flags, so stats resume as soon as APM tracing is re-enabled.
    """
    with mock.patch.object(config, "_trace_compute_stats", initial_compute_stats):
        with mock.patch.object(appsec_telemetry_config, "SCA_ENABLED", False):
            try:
                tracer.configure(appsec_enabled=True, iast_enabled=False, apm_tracing_disabled=True)
                # The preference is untouched while opted out; the writer and
                # processors carry the opt-out shadow instead.
                assert config._trace_compute_stats is initial_compute_stats
                aggr = tracer._span_aggregator
                assert aggr.tags_processor.apm_opt_out is True
                inner_writer = aggr.writer._inner_writer
                assert inner_writer._compute_stats_enabled is initial_compute_stats
                assert inner_writer._stats_opt_out is True

                tracer.configure(appsec_enabled=True)
                assert config._trace_compute_stats is initial_compute_stats

                # Explicit stats updates while opted out set the preference.
                if stats_while_opted_out is not None:
                    tracer.configure(appsec_enabled=True, compute_stats_enabled=stats_while_opted_out)
                    assert config._trace_compute_stats is stats_while_opted_out

                tracer.configure(appsec_enabled=False, compute_stats_enabled=compute_stats_enabled)
                expected_stats = initial_compute_stats
                if stats_while_opted_out is not None:
                    expected_stats = stats_while_opted_out
                if compute_stats_enabled is not None:
                    expected_stats = compute_stats_enabled
                assert config._trace_compute_stats is expected_stats
                # Leaving standalone mode lifts the shadow: the writer computes
                # stats again iff the preference says so.
                aggr = tracer._span_aggregator
                assert aggr.tags_processor.apm_opt_out is False
                inner_writer = aggr.writer._inner_writer
                assert inner_writer._compute_stats_enabled is expected_stats
                assert inner_writer._stats_opt_out is False

                tracer.configure(trace_processors=[])
                assert config._trace_compute_stats is expected_stats
            finally:
                tracer.configure(appsec_enabled=False, iast_enabled=False, apm_tracing_disabled=False)


@pytest.mark.skipif(not hasattr(__import__("os"), "fork"), reason="requires fork")
@pytest.mark.subprocess(timeout=30, err=None)
def test_span_finished_under_logging_lock_after_fork_does_not_deadlock():
    """Finishing a span must not start ddtrace threads on the application's thread.

    After a fork, the thread restart timer logs while holding the fork lock, and a cold logger
    cache makes that take logging's lock. If finishing a span started the trace writer, an
    application thread holding logging's lock, e.g. inside logging.config.dictConfig, would wait
    for the fork lock while the timer waits for logging's lock.
    """
    import ddtrace.auto  # noqa:F401,I001

    import logging
    import os
    import time

    from ddtrace.internal.threads import PeriodicThread
    from ddtrace.trace import tracer

    # A running periodic thread makes the fork arm the thread restart timer.
    worker = PeriodicThread(60, lambda: None, name="test-worker")
    worker.start()

    pid = os.fork()
    if pid == 0:
        # As logging.config.dictConfig does, clear the level caches and hold logging's lock past
        # the restart timer's tick, finishing a span meanwhile.
        logging.Logger.manager._clear_cache()
        with logging._lock:
            time.sleep(0.2)
            with tracer.trace("child"):
                pass
            time.sleep(0.2)
        os._exit(0)

    _, status = os.waitpid(pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status
    worker.stop()
    worker.join()


@pytest.mark.skipif(not hasattr(__import__("os"), "fork"), reason="requires fork")
@pytest.mark.subprocess(timeout=60, err=None)
def test_writer_is_rebuilt_in_children_forked_repeatedly_from_threads():
    """Every child, whichever thread forks it, gets a running writer of its own from the fork hooks."""
    import ddtrace.auto  # noqa:F401,I001

    import os
    import threading

    from ddtrace.internal.service import ServiceStatus
    from ddtrace.trace import tracer

    parent_writer = tracer._span_aggregator.writer
    failures = []

    def fork_children():
        for _ in range(3):
            pid = os.fork()
            if pid == 0:
                writer = tracer._span_aggregator.writer
                rebuilt = (
                    writer is not parent_writer
                    and writer.status is ServiceStatus.RUNNING
                    and not tracer._post_fork_writer_pending
                )
                with tracer.trace("child"):
                    pass
                os._exit(0 if rebuilt else 1)
            _, status = os.waitpid(pid, 0)
            if not (os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0):
                failures.append(status)

    forkers = [threading.Thread(target=fork_children) for _ in range(2)]
    for forker in forkers:
        forker.start()
    for forker in forkers:
        forker.join()

    assert failures == []
    assert tracer._span_aggregator.writer is parent_writer


@pytest.mark.skipif(not hasattr(__import__("os"), "fork"), reason="requires fork")
@pytest.mark.subprocess(timeout=30, err=None)
def test_child_fork_hook_does_not_wait_for_an_aggregator_lock_held_at_fork():
    """The child rebuilds its writer in its fork hook, which must not wait for a lock another thread held."""
    import ddtrace.auto  # noqa:F401,I001

    import os
    import threading

    from ddtrace.trace import tracer

    held = threading.Event()
    release = threading.Event()

    def hold():
        with tracer._span_aggregator._lock:
            held.set()
            release.wait(timeout=10)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(timeout=5)

    pid = os.fork()
    if pid == 0:
        with tracer.trace("child"):
            pass
        os._exit(0)

    release.set()
    holder.join()
    _, status = os.waitpid(pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status


@pytest.mark.skipif(not hasattr(__import__("os"), "fork"), reason="requires fork")
@pytest.mark.subprocess(timeout=30, err=None)
def test_child_fork_hook_does_not_wait_for_a_writer_service_lock_held_at_fork():
    """The rebuild in the child fork hook stops the inherited writer, which takes its service lock."""
    import ddtrace.auto  # noqa:F401,I001

    import os
    import threading

    from ddtrace.trace import tracer

    held = threading.Event()
    release = threading.Event()

    def hold():
        with tracer._span_aggregator.writer._service_lock:
            held.set()
            release.wait(timeout=10)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(timeout=5)

    pid = os.fork()
    if pid == 0:
        os._exit(0)

    release.set()
    holder.join()
    _, status = os.waitpid(pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status
