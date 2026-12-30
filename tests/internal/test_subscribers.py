import contextlib
from dataclasses import InitVar
from dataclasses import dataclass
import sys

import pytest

from ddtrace import config
from ddtrace._trace.events import ServiceMode
from ddtrace._trace.events import TracingEvent
from ddtrace._trace.subscribers._base import ContextUpdateSubscriber
from ddtrace._trace.subscribers._base import SpanExceptionSubscriber
from ddtrace._trace.subscribers._base import TracingSubscriber
from ddtrace.constants import SPAN_KIND
from ddtrace.internal import _service_state
from ddtrace.internal import core
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.core import event_hub
from ddtrace.internal.core.events import Event
from ddtrace.internal.core.events import event_field
from ddtrace.internal.core.events.exception import ContextExceptionEvent
from ddtrace.internal.core.events.update import ContextUpdateEvent
from ddtrace.internal.core.events.update import OperationError
from ddtrace.internal.core.subscriber import ContextSubscriber
from ddtrace.internal.core.subscriber import Subscriber
from ddtrace.internal.settings.integration import IntegrationConfig
from ddtrace.internal.span_bus import span_from_context
from ddtrace.trace import tracer


called: list[str] = []


@pytest.fixture(autouse=True)
def reset_event_hub():
    """Reset event hub before and after each test to prevent listener leakage between tests."""
    core._reset_context()
    event_hub.reset()
    yield
    event_hub.reset()
    called.clear()
    core._reset_context()


@dataclass
class SubscriberEvent(Event):
    event_name = "test.subscriber.event"


def test_base_subscriber():
    """Test that a direct BaseSubscriber receives dispatched events."""

    class DirectSubscriber(Subscriber):
        event_names = (SubscriberEvent.event_name,)

        @classmethod
        def on_event(cls, event_instance):
            called.append(event_instance.event_name)

    DirectSubscriber.register()
    core.dispatch_event(SubscriberEvent())

    assert called == [SubscriberEvent.event_name], "subscriber should be called once with the event name; got %r" % (
        called,
    )

    DirectSubscriber.unregister()
    core.dispatch_event(SubscriberEvent())
    assert called == [SubscriberEvent.event_name]

    called.clear()
    DirectSubscriber.register()
    DirectSubscriber.register()
    core.dispatch_event(SubscriberEvent())
    assert called == [SubscriberEvent.event_name]


def test_base_subscriber_requires_explicit_registration():
    class ExplicitSubscriber(Subscriber):
        event_names = (SubscriberEvent.event_name,)

        @classmethod
        def on_event(cls, event_instance):
            called.append(event_instance.event_name)

    core.dispatch_event(SubscriberEvent())
    assert called == []

    ExplicitSubscriber.register()
    core.dispatch_event(SubscriberEvent())
    assert called == [SubscriberEvent.event_name]


def test_base_subscriber_inheritance():
    """Test that parent and child BaseSubscriber handlers run in order."""

    class ParentSubscriber(Subscriber):
        @classmethod
        def on_event(cls, event_instance):
            called.append("parent")

    class ChildSubscriber(ParentSubscriber):
        event_names = (SubscriberEvent.event_name,)

        @classmethod
        def on_event(cls, event_instance):
            called.append("child")

    ChildSubscriber.register()
    core.dispatch_event(SubscriberEvent())

    assert called == ["parent", "child"], "parent and child subscribers should run in order; got %r" % (called,)


def test_base_subscriber_multiple_event_names():
    """Test that a Subscriber can register for and handle multiple events."""

    @dataclass
    class SubscriberEventOne(Event):
        event_name = "test.subscriber.event.one"

    @dataclass
    class SubscriberEventTwo(Event):
        event_name = "test.subscriber.event.two"

    class MultiEventSubscriber(Subscriber):
        event_names = (SubscriberEventOne.event_name, SubscriberEventTwo.event_name)

        @classmethod
        def on_event(cls, event_instance):
            called.append(event_instance.event_name)

    MultiEventSubscriber.register()
    core.dispatch_event(SubscriberEventOne())
    core.dispatch_event(SubscriberEventTwo())

    assert called == [SubscriberEventOne.event_name, SubscriberEventTwo.event_name], (
        "subscriber should listen to both events in dispatch order; got %r" % (called,)
    )


def test_base_context_subscriber():
    """Test that context start/end callbacks run for a direct BaseContextSubscriber."""

    @dataclass
    class TestContextEventWithAttributes(Event):
        event_name = "test.subscriber.context.attribute"

        in_context: str = event_field()
        not_in_context: InitVar[str] = event_field()

    class DirectSubscriber(ContextSubscriber):
        event_names = (TestContextEventWithAttributes.event_name,)

        @classmethod
        def on_started(cls, ctx):
            called.append("started")

            event: TestContextEventWithAttributes = ctx.event
            called.append(event.in_context)
            assert getattr(event, "not_in_context", None) is None, (
                "InitVar field marked out of context should not be present on context event"
            )

        @classmethod
        def on_ended(cls, ctx, exc_info):
            called.append("ended")

    with core.context_with_event(TestContextEventWithAttributes(in_context="foo", not_in_context="bar")):
        pass
    assert called == []

    DirectSubscriber.register()
    with core.context_with_event(TestContextEventWithAttributes(in_context="foo", not_in_context="bar")):
        pass

    assert called == ["started", "foo", "ended"]

    called.clear()
    DirectSubscriber.unregister()
    with core.context_with_event(TestContextEventWithAttributes(in_context="foo", not_in_context="bar")):
        pass
    assert called == []

    DirectSubscriber.register()
    DirectSubscriber.register()
    with core.context_with_event(TestContextEventWithAttributes(in_context="foo", not_in_context="bar")):
        pass
    assert called == ["started", "foo", "ended"]


@pytest.mark.parametrize("base", [Subscriber, ContextSubscriber, TracingSubscriber])
@pytest.mark.parametrize("declare_event_names", [False, True])
def test_subclass_definitions_do_not_register_listeners(base, declare_event_names):
    class ParentSubscriber(base):
        event_names = (SubscriberEvent.event_name,)

    class ChildSubscriber(ParentSubscriber):
        if declare_event_names:
            event_names = (SubscriberEvent.event_name,)

    prefixes = ("",) if base is Subscriber else ("context.started.", "context.ended.")
    for prefix in prefixes:
        assert not core.has_listeners(prefix + SubscriberEvent.event_name)

    ChildSubscriber.register()
    for prefix in prefixes:
        assert core.has_listeners(prefix + SubscriberEvent.event_name)

    ChildSubscriber.unregister()
    for prefix in prefixes:
        assert not core.has_listeners(prefix + SubscriberEvent.event_name)


def test_base_context_subscriber_inheritance():
    """Test that inherited BaseContextSubscriber callbacks run parent then child."""

    @dataclass
    class TestContextEvent(Event):
        event_name = "test.subscriber.context"

    class ParentSubscriber(ContextSubscriber):
        @classmethod
        def on_started(cls, ctx):
            called.append("parent_started")

        @classmethod
        def on_ended(cls, ctx, exc_info):
            called.append("parent_ended")

    class ChildSubscriber(ParentSubscriber):
        event_names = (TestContextEvent.event_name,)

        @classmethod
        def on_started(cls, ctx):
            called.append("child_started")

        @classmethod
        def on_ended(cls, ctx, exc_info):
            called.append("child_ended")

    ChildSubscriber.register()
    with core.context_with_event(TestContextEvent()):
        pass

    assert called == ["parent_started", "child_started", "parent_ended", "child_ended"], (
        "callbacks are not called in the right order, should be from parent to children; got %r" % (called,)
    )


def test_base_tracing_subscriber(test_spans):
    """Test that TracingSubscriber creates a span with expected core attributes."""

    @dataclass
    class TestTracingEvent(TracingEvent):
        event_name = "test.subscriber.tracing"
        span_type = "custom"
        span_kind = "internal"

        def __post_init__(self):
            self.operation_name = "test.subscriber.span"

    class TestTracingSubscriber(TracingSubscriber):
        event_names = (TestTracingEvent.event_name,)

    TestTracingSubscriber.register()

    with core.context_with_event(
        TestTracingEvent(
            component="test-component", service="my-service", resource="/api/endpoint", integration_config={}
        )
    ):
        pass

    test_spans.assert_span_count(1)
    span = test_spans.spans[0]
    assert span.service == "my-service"
    assert span.span_type == "custom"
    assert span.name == "test.subscriber.span"
    assert span._get_str_attribute(COMPONENT) == "test-component"
    assert span._get_str_attribute(SPAN_KIND) == "internal"
    assert span.resource == "/api/endpoint"


def test_span_context_event_missing_required_field(test_spans):
    """Test that missing required tracing attributes raises an AttributeError."""

    @dataclass
    class TestTracingEvent(TracingEvent):
        event_name = "test.span"
        # Missing service_type
        span_kind = "client"

        def __post_init__(self):
            self.operation_name = "test.operation"

    class TestTracingSubscriber(TracingSubscriber):
        event_names = (TestTracingEvent.event_name,)

    TestTracingSubscriber.register()

    with pytest.raises(AttributeError):
        with core.context_with_event(TestTracingEvent(component="component", integration_config={})):
            pass

    test_spans.assert_span_count(0)


def test_span_context_event_with_custom_fields(test_spans):
    """Test that custom fields can be added and accessed in handlers"""

    @dataclass
    class TestTracingEvent(TracingEvent):
        event_name = "test.span"
        span_type = "test"
        span_kind = "client"

        my_op: InitVar[str] = event_field()
        my_arg: InitVar[str] = event_field()
        status_code: int = event_field()

        def __post_init__(self, my_op, my_arg):
            self.operation_name = f"{my_op}.{my_arg}"

    class TestSpanSubscriber(TracingSubscriber):
        event_names = (TestTracingEvent.event_name,)

        @classmethod
        def on_ended(cls, ctx: core.ExecutionContext, exc_info) -> None:
            span = span_from_context(ctx)
            span._set_attribute("http.status_code", ctx.event.status_code)

    TestSpanSubscriber.register()

    with core.context_with_event(
        TestTracingEvent(my_op="op", my_arg="arg", component="comp", status_code=200, integration_config={})
    ):
        pass

    test_spans.assert_span_count(1)
    span = test_spans.spans[0]
    assert span.name == "op.arg"
    assert span._get_str_attribute("http.status_code") == "200"


def test_span_context_event_inheritance(test_spans):
    """Test that tracing events and subscribers can be inherited and extended."""

    @dataclass
    class BaseHTTPEvent(TracingEvent):
        event_name = "http.base"
        span_type = "http"
        span_kind = "client"

        url: str = event_field()

        def __post_init__(self):
            self.operation_name = "http.request"

    class BaseHTTPSubscriber(TracingSubscriber):
        event_names = (BaseHTTPEvent.event_name,)

        @classmethod
        def on_started(cls, ctx: core.ExecutionContext, call_trace: bool = True, **kwargs) -> None:
            span = span_from_context(ctx)
            span._set_attribute("http.url", ctx.event.url)

    @dataclass
    class HTTPClientEvent(BaseHTTPEvent):
        event_name = "http.client"

        method: str = event_field()

    class HTTPClientSubscriber(BaseHTTPSubscriber):
        event_names = (HTTPClientEvent.event_name,)

        @classmethod
        def on_started(cls, ctx: core.ExecutionContext, call_trace: bool = True, **kwargs) -> None:
            span = span_from_context(ctx)
            span._set_attribute("http.method", ctx.event.method)

    HTTPClientSubscriber.register()

    with core.context_with_event(
        HTTPClientEvent(url="http://example.com", component="http", method="GET", integration_config={})
    ):
        pass

    test_spans.assert_span_count(1)
    span = test_spans.spans[0]
    assert span._get_str_attribute("http.url") == "http://example.com"
    assert span._get_str_attribute("http.method") == "GET"
    assert span._get_str_attribute(COMPONENT) == "http"


def test_span_context_event_with_exception(test_spans):
    """Test that raised exceptions are recorded on the created span."""

    @dataclass
    class TestSpanEvent(TracingEvent):
        event_name = "test.span"
        span_type = "test"
        span_kind = "client"

        def __post_init__(self):
            self.operation_name = "test.operation"

    class TestSpanSubscriber(TracingSubscriber):
        event_names = (TestSpanEvent.event_name,)

    TestSpanSubscriber.register()

    with pytest.raises(ValueError):
        with core.context_with_event(TestSpanEvent(component="test_component", integration_config={})):
            raise ValueError("test error")

    test_spans.assert_span_count(1)
    span = test_spans.spans[0]
    assert span.error == 1
    assert span._get_str_attribute("error.type") == "builtins.ValueError"
    assert span._get_str_attribute("error.message") == "test error"


def test_failing_is_error_finishes_the_span_as_an_error(test_spans, monkeypatch):
    def fail(error):
        raise AttributeError("status")

    TracingSubscriber.register()
    # Outside of tests, dispatch does not raise what a listener raises.
    monkeypatch.setattr(config, "_raise", False)
    event = TracingEvent.create(
        component="test",
        integration_config=None,
        operation_name="worker.run",
        span_type="worker",
        span_kind="internal",
        is_error=fail,
    )
    with pytest.raises(ValueError):
        with core.context_with_event(event) as ctx:
            span = span_from_context(ctx)
            raise ValueError("error")
    assert test_spans.pop() == [span]
    assert (span.error, span.get_tag("error.type")) == (1, "builtins.ValueError")
    assert tracer.current_span() is None


def test_span_parent_child_default(test_spans):
    """Test use_active_context and active default values"""

    @dataclass
    class TestSpanEvent(TracingEvent):
        event_name = "test.active.parent"
        span_type = "worker"
        span_kind = "consumer"

        def __post_init__(self):
            self.operation_name = "child.operation"

    class TestSpanSubscriber(TracingSubscriber):
        event_names = (TestSpanEvent.event_name,)

    TestSpanSubscriber.register()

    with tracer.trace("local.processing"):
        with core.context_with_event(
            TestSpanEvent(
                component="test_component",
                integration_config={},
            )
        ):
            current_span = tracer.current_span()
            assert current_span is not None
            assert current_span.name == "child.operation"

    test_spans.assert_span_count(2)
    assert test_spans.spans[1].parent_id == test_spans.spans[0].span_id


def test_span_context_event_no_active_context_with_distributed_context(test_spans):
    """Test that use_active_context=False keeps active span and links parent from distributed context."""

    @dataclass
    class TestSpanEvent(TracingEvent):
        event_name = "test.distributed"
        span_type = "worker"
        span_kind = "consumer"

        def __post_init__(self):
            self.operation_name = "remote.operation"

    class TestSpanSubscriber(TracingSubscriber):
        event_names = (TestSpanEvent.event_name,)

    TestSpanSubscriber.register()

    with tracer.trace("local.processing"):
        with core.context_with_event(
            TestSpanEvent(
                component="test_component",
                integration_config={},
                use_active_context=False,
                activate=False,
                distributed_context=tracer.context_provider.active(),
            )
        ):
            # The current active span should still be "local.processing"
            current_span = tracer.current_span()
            assert current_span is not None
            assert current_span.name == "local.processing"

    test_spans.assert_span_count(2)
    assert test_spans.spans[1].parent_id == test_spans.spans[0].span_id


def test_span_context_event_end_span_false(test_spans):
    """Test that setting _end_span=False prevents automatic span finishing."""

    @dataclass
    class TestSpanEvent(TracingEvent):
        event_name = "test.span"
        span_type = "test"
        span_kind = "client"

        def __post_init__(self):
            self.operation_name = "test.operation"
            self._end_span = False

    class TestSpanSubscriber(TracingSubscriber):
        event_names = (TestSpanEvent.event_name,)

    TestSpanSubscriber.register()

    with core.context_with_event(TestSpanEvent(component="test_component", integration_config={})):
        pass

    # Span should be started but not finished
    test_spans.assert_span_count(0)


@pytest.mark.parametrize("completed", [False, True])
def test_context_exception_is_reported_synchronously(test_spans, completed):
    from ddtrace._trace._registration import SPAN_EXCEPTION_SUBSCRIBERS
    from ddtrace._trace._registration import SPAN_SUBSCRIBERS
    from ddtrace.contrib._events.exception import ContextExceptionEvent
    from ddtrace.internal.settings._config import config
    from ddtrace.internal.settings.integration import IntegrationConfig

    core.reset_listeners(ContextExceptionEvent.event_name)
    SPAN_SUBSCRIBERS.register()
    SPAN_EXCEPTION_SUBSCRIBERS.register()
    event = TracingEvent.create(
        operation_name="worker.run",
        span_type="worker",
        span_kind="internal",
        component="test",
        integration_config=IntegrationConfig(config, "test"),
    )
    with core.context_with_event(event, dispatch_end_event=False) as ctx:
        span = ctx.get_item("_inner_span")
        assert span is not None
        if completed:
            ctx.dispatch_ended_event()
            assert ctx._event is None
        try:
            raise ValueError("operation failed")
        except ValueError:
            core.dispatch_event(ContextExceptionEvent(context=ctx, exc_info=sys.exc_info()))
            assert span.error == 1
            assert span.get_tag("error.type").endswith("ValueError")
            assert "operation failed" in span.get_tag("error.stack")
        ctx.dispatch_ended_event()
    assert span.finished
    test_spans.assert_span_count(1)


def test_context_exception_does_not_create_or_borrow_span(test_spans):
    from ddtrace._trace._registration import SPAN_EXCEPTION_SUBSCRIBERS
    from ddtrace.contrib._events.exception import ContextExceptionEvent

    SPAN_EXCEPTION_SUBSCRIBERS.register()
    with tracer.trace("parent") as parent:
        with core.context_with_data("without.span") as ctx:
            assert ctx.get_item("_inner_span") is None
            try:
                raise ValueError("untraced operation failed")
            except ValueError:
                core.dispatch_event(ContextExceptionEvent(context=ctx, exc_info=sys.exc_info()))
            assert ctx.get_item("_inner_span") is None
            assert tracer.current_span() is parent
            assert parent.error == 0
    assert test_spans.pop() == [parent]


def _worker_event(**kwargs):
    return TracingEvent.create(
        operation_name="worker.run",
        span_type="worker",
        span_kind="internal",
        component="test",
        integration_config=None,
        **kwargs,
    )


@pytest.mark.parametrize("kind", ("open_context", "ended_context", "span", "trace_context"))
def test_explicit_parent(test_spans, kind):
    TracingSubscriber.register()
    parent_ctx = core.start_context(_worker_event(activate=False))
    parent_span = span_from_context(parent_ctx)
    if kind == "ended_context":
        parent_ctx.dispatch_ended_event()
    parent = {"span": parent_span, "trace_context": parent_span.context}.get(kind, parent_ctx)
    with tracer.trace("active") as active:
        with core.context_with_event(_worker_event(parent=parent)) as ctx:
            span = span_from_context(ctx)
            assert tracer.current_span() is span
        assert tracer.current_span() is not active
    parent_ctx.dispatch_ended_event()
    assert (span.parent_id, span.trace_id) == (parent_span.span_id, parent_span.trace_id)
    assert (span._local_root is span) is (kind == "trace_context")


def test_event_changes_are_reported_at_the_end(test_spans):
    TracingSubscriber.register()
    event = _worker_event(resource="start", tags={"same": "start", "changed": "start"})
    with core.context_with_event(event) as ctx:
        span = span_from_context(ctx)
        span.set_tag("same", "user")
        event.tags["changed"] = "end"
        event.tags["added"] = 1
        event.resource = "end"
        assert (span.resource, span.get_tag("changed")) == ("start", "start")
    assert span.resource == "end"
    assert (span.get_tag("same"), span.get_tag("changed"), span.get_metric("added")) == ("user", "end", 1)


def test_unchanged_event_keeps_user_resource(test_spans):
    TracingSubscriber.register()
    with core.context_with_event(_worker_event(resource="start")) as ctx:
        span = span_from_context(ctx)
        span.resource = "user"
    assert span.resource == "user"


@pytest.mark.parametrize("ignored", (False, True))
@pytest.mark.parametrize(
    "error,expected",
    (
        (OperationError("rejected", "no capacity"), ("rejected", "no capacity")),
        (OperationError(message="no capacity"), ("builtins.ValueError", "no capacity")),
        (KeyError("other"), ("builtins.ValueError", "raised")),
    ),
)
def test_event_error(test_spans, error, expected, ignored):
    """The library's own error wins over the exception that ends the context, another exception does not."""
    TracingSubscriber.register()
    event = _worker_event(ignored_exceptions=(ValueError,) if ignored else ())
    if isinstance(error, KeyError):
        try:
            raise error
        except KeyError:
            pass
    event.error = error
    with pytest.raises(ValueError):
        with core.context_with_event(event) as ctx:
            span = span_from_context(ctx)
            raise ValueError("raised")
    assert span.error == 1
    if ignored:
        expected = ("builtins.KeyError", "'other'") if isinstance(error, KeyError) else error
    assert (span.get_tag("error.type"), span.get_tag("error.message")) == tuple(expected)
    assert (span.get_tag("error.stack") is None) is (ignored and isinstance(error, OperationError))


class _NoMessage(Exception):
    def __str__(self):
        raise ValueError("no message")


@pytest.mark.parametrize("while_open", (True, False))
@pytest.mark.parametrize(
    "error,expected",
    (
        (RuntimeError("failed"), (1, "builtins.RuntimeError", "failed")),
        (_NoMessage(), (1, f"{__name__}._NoMessage", "_NoMessage")),
        (SystemExit(1), (1, "builtins.SystemExit", "1")),
        # These are not errors when they are raised either.
        (SystemExit(0), (0, None, None)),
        (KeyError("ignored"), (0, None, None)),
    ),
)
def test_error_that_was_never_raised(test_spans, while_open, error, expected):
    TracingSubscriber.register()
    ContextUpdateSubscriber.register()
    event = _worker_event(ignored_exceptions=(KeyError,))
    with core.context_with_event(event) as ctx:
        span = span_from_context(ctx)
        if while_open:
            core.dispatch_event(ContextUpdateEvent(context=ctx, error=error))
        else:
            event.error = error
    assert (span.error, span.get_tag("error.type"), span.get_tag("error.message")) == expected
    assert span.get_tag("error.stack") is None


def test_ignored_exceptions(test_spans):
    TracingSubscriber.register()
    with pytest.raises(ValueError):
        with core.context_with_event(_worker_event(ignored_exceptions=(ValueError,))) as ctx:
            span = span_from_context(ctx)
            try:
                raise ValueError("raised")
            except ValueError:
                span.set_traceback()
                raise
    assert (span.error, span.get_tag("error.type")) == (0, None)


@pytest.mark.parametrize("active_span", (False, True))
def test_context_update(test_spans, active_span):
    TracingSubscriber.register()
    ContextUpdateSubscriber.register()
    with core.context_with_event(_worker_event(resource="start")) as ctx, tracer.trace("child") as child:
        span, other = (child, span_from_context(ctx)) if active_span else (span_from_context(ctx), child)
        core.dispatch_event(
            ContextUpdateEvent(
                context=None if active_span else ctx,
                resource="updated",
                tags={"text": "a", "number": 1.5},
                error=OperationError(message="failed"),
                keep=True,
            )
        )
        assert (span.resource, span.get_tag("text"), span.get_metric("number")) == ("updated", "a", 1.5)
        assert (span.error, span.get_tag("error.message")) == (1, "failed")
        assert span.context.sampling_priority == 2
        assert (other.get_tag("text"), other.error) == (None, 0)
    assert span.resource == "updated"


def test_exception_in_a_started_hook_ends_the_span(test_spans):
    """A product can block an operation when it starts, which must not leave its span open and active."""

    class Blocked(BaseException):
        pass

    def block(ctx):
        raise Blocked("blocked")

    TracingSubscriber.register()
    core.on("span.started.span.lifecycle", block)
    with pytest.raises(Blocked, match="blocked"):
        core.start_context(_worker_event())
    (span,) = test_spans.pop()
    assert (span.error, span.get_tag("error.message")) == (1, "blocked")
    assert tracer.current_span() is None


@pytest.mark.parametrize("error", (ValueError, KeyboardInterrupt))
def test_failed_start_leaves_the_enclosing_span_alone(test_spans, monkeypatch, error):
    ended = []

    class FailingSubscriber(TracingSubscriber):
        event_names = ("span.lifecycle",)

        @classmethod
        def _prepare_span(cls, ctx):
            raise error("before the span exists")

        @classmethod
        def on_ended(cls, ctx, exc_info):
            ended.append(ctx)

    FailingSubscriber.register()
    # Outside of tests, dispatch only lets BaseException through, so the context ends as after a successful start.
    monkeypatch.setattr(config, "_raise", False)
    with tracer.trace("enclosing") as enclosing:
        with contextlib.suppress(KeyboardInterrupt):
            with core.context_with_event(_worker_event()):
                pass
        assert (enclosing.finished, enclosing.error) == (False, 0)
        assert tracer.current_span() is enclosing
    assert ended == []
    assert test_spans.pop() == [enclosing]


def test_error_without_exception(test_spans):
    TracingSubscriber.register()
    event = _worker_event()
    with core.context_with_event(event) as ctx:
        span = span_from_context(ctx)
        event.error = OperationError()
    assert span.error == 1
    assert not any(key.startswith("error.") for key in span.get_tags())


def test_span_sees_event_changes_of_products(test_spans):
    """Subscribers derive the span from the event after products changed it."""

    class QueueSubscriber(TracingSubscriber):
        event_names = ("span.lifecycle",)

        @classmethod
        def _prepare_span(cls, ctx):
            ctx.event.tags["queue"] = ctx.event.resource

    def change(ctx):
        ctx.event.resource = "changed"

    QueueSubscriber.register()
    core.on("span.starting.span.lifecycle", change)
    with core.context_with_event(_worker_event(resource="queue")) as ctx:
        span = span_from_context(ctx)
        assert (span.resource, span.get_tag("queue")) == ("changed", "changed")


def test_context_exception_that_is_not_an_error(test_spans):
    TracingSubscriber.register()
    SpanExceptionSubscriber.register()
    with core.context_with_event(_worker_event(is_error=lambda error: str(error) == "error")) as ctx:
        span = span_from_context(ctx)
        for message, expected in (("control flow", 0), ("error", 1)):
            try:
                raise ValueError(message)
            except ValueError:
                core.dispatch_event(ContextExceptionEvent(context=ctx, exc_info=sys.exc_info()))
            assert span.error == expected


def test_failing_is_error_while_the_context_is_open(test_spans, monkeypatch):
    def fail(error):
        raise AttributeError("status")

    TracingSubscriber.register()
    SpanExceptionSubscriber.register()
    # Outside of tests, dispatch does not raise what a listener raises.
    monkeypatch.setattr(config, "_raise", False)
    with pytest.raises(ValueError):
        with core.context_with_event(_worker_event(is_error=fail)) as ctx:
            span = span_from_context(ctx)
            try:
                raise ValueError("error")
            except ValueError:
                core.dispatch_event(ContextExceptionEvent(context=ctx, exc_info=sys.exc_info()))
                assert span.error == 1
                raise
    assert test_spans.pop() == [span]
    assert (span.error, span.get_tag("error.type")) == (1, "builtins.ValueError")


@pytest.mark.parametrize("service_mode", list(ServiceMode))
def test_service_without_integration_config(test_spans, service_mode):
    """The service and its source are those of a span created with an explicit service."""
    TracingSubscriber.register()
    with core.context_with_event(_worker_event(service="worker-service", service_mode=service_mode)) as ctx:
        span = span_from_context(ctx)
        assert span.service == "worker-service"
    assert span.service == "worker-service"
    assert span.get_tag("_dd.svc_src") == "m"


@pytest.fixture
def user_provided_service():
    previous = config._is_user_provided_service
    _service_state.set_is_user_provided_service(True)
    yield
    _service_state.set_is_user_provided_service(previous)


def _integration_event(**kwargs):
    integration_config = IntegrationConfig(config, "test")
    integration_config["_default_service"] = "test-default"
    event = _worker_event(**kwargs)
    event.integration_config = integration_config
    return event


def _service_and_source(span):
    return span.service, span.get_tag("_dd.svc_src")


@pytest.mark.parametrize("service_mode", (ServiceMode.RESOLVE, ServiceMode.RESOLVE_ONCE))
def test_configured_service_mapping(test_spans, monkeypatch, service_mode):
    monkeypatch.setitem(config.service_mapping, "worker-service", "mapped")
    TracingSubscriber.register()
    with core.context_with_event(_integration_event(service="worker-service", service_mode=service_mode)) as ctx:
        span = span_from_context(ctx)
        assert _service_and_source(span) == ("mapped", "opt.service_mapping")
    assert _service_and_source(span) == ("mapped", "opt.service_mapping")


def test_mapping_applies_to_a_service_learned_after_the_start(test_spans, monkeypatch):
    monkeypatch.setitem(config.service_mapping, "learned", "mapped")
    TracingSubscriber.register()
    event = _integration_event(service="worker-service")
    with core.context_with_event(event) as ctx:
        event.service = "learned"
    assert _service_and_source(span_from_context(ctx)) == ("mapped", "opt.service_mapping")


@pytest.mark.parametrize(
    "service_mode, expected", ((ServiceMode.RESOLVE, "worker-service"), (ServiceMode.RESOLVE_ONCE, "user"))
)
def test_service_changed_by_the_application(test_spans, service_mode, expected):
    TracingSubscriber.register()
    with core.context_with_event(_integration_event(service="worker-service", service_mode=service_mode)) as ctx:
        span_from_context(ctx).service = "user"
    assert span_from_context(ctx).service == expected


@pytest.mark.parametrize(
    "start, end, expected",
    (
        ("test-default", "test-default", ("test-default", "test")),
        ("worker-service", "worker-service", ("worker-service", "m")),
        ("test-default", "worker-service", ("worker-service", "m")),
        ("worker-service", "test-default", ("test-default", "test")),
        # The service of the parent, which the integration only names at the end.
        (None, "parent-service", ("parent-service", "m")),
        (None, None, ("parent-service", "test")),
    ),
)
def test_service_source_follows_the_service_at_the_end(test_spans, user_provided_service, start, end, expected):
    TracingSubscriber.register()
    event = _integration_event(service=start)
    with tracer.trace("parent", service="parent-service"):
        with core.context_with_event(event) as ctx:
            event.service = end
    assert _service_and_source(span_from_context(ctx)) == expected
