import asyncio
from dataclasses import InitVar
from dataclasses import dataclass
import sys

import pytest

from ddtrace import config
from ddtrace._trace import trace_handlers
from ddtrace._trace.events import TracingEvent
from ddtrace._trace.subscribers._base import ContextUpdateSubscriber
from ddtrace._trace.subscribers._base import SpanLifecycleSubscriber
from ddtrace._trace.subscribers._base import TracingSubscriber
from ddtrace.constants import SPAN_KIND
from ddtrace.internal import core
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.core import event_hub
from ddtrace.internal.core.events import Event
from ddtrace.internal.core.events import event_field
from ddtrace.internal.core.events.update import ContextUpdateEvent
from ddtrace.internal.core.subscriber import ContextSubscriber
from ddtrace.internal.core.subscriber import Subscriber
from ddtrace.internal.span_bus import span_from_context
from ddtrace.internal.span_bus import store_span_on_context
from ddtrace.trace import tracer


called: list[str] = []


@pytest.fixture(autouse=True)
def reset_event_hub():
    """Reset event hub before and after each test to prevent listener leakage between tests."""
    core._reset_context()
    # ddtrace registers its own subscribers at startup, which the first test of a process would otherwise have.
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


def test_span_replaced_while_the_context_is_open(test_spans):
    """The span that the context has when it ends is finished, not the one it started with."""

    class ReplacingSubscriber(TracingSubscriber):
        event_names = ("span.lifecycle",)

        @classmethod
        def on_ended(cls, ctx, exc_info):
            store_span_on_context(ctx, replacement)

    ReplacingSubscriber.register()
    replacement = tracer.start_span("replacement")
    event = TracingEvent.create(
        component="test", integration_config={}, operation_name="worker.run", span_type="worker", span_kind="internal"
    )
    with core.context_with_event(event) as ctx:
        original = span_from_context(ctx)
    assert (replacement.finished, original.finished) == (True, False)
    original.finish()


def test_start_ns_is_set_after_the_event_is_created(test_spans):
    @dataclass
    class WorkerEvent(TracingEvent):
        event_name = "worker"

    with pytest.raises(TypeError, match="start_ns"):
        WorkerEvent(component="test", integration_config={}, start_ns=1)
    TracingSubscriber.register()
    event = TracingEvent.create(
        component="test",
        integration_config={},
        operation_name="worker.run",
        span_type="worker",
        span_kind="internal",
    )
    event.start_ns = 1
    with core.context_with_event(event) as ctx:
        assert span_from_context(ctx).start_ns == 1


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


@pytest.mark.parametrize(
    "service,item,resolve_on_end,at_start,at_end",
    (
        ("worker-default", None, True, ("worker-default", None), "worker-default"),
        (None, "worker-default", False, ("worker-default", "1.2"), "application"),
        (None, None, False, ("web", "1.2"), "application"),
    ),
)
def test_service_and_version(test_spans, monkeypatch, service, item, resolve_on_end, at_start, at_end):
    """A service given through the context keeps the version that the span inherits. One on the event does not."""
    TracingSubscriber.register()
    monkeypatch.setattr(config, "service", "web")
    monkeypatch.setattr(config, "version", "1.2")
    with tracer.trace("web.request", service="web"):
        ctx = core.context_with_event(
            TracingEvent.create(
                component="worker",
                integration_config={"_default_service": "worker-default", "integration_name": "worker"},
                operation_name="worker.run",
                span_type="worker",
                span_kind="internal",
                service=service,
                resolve_service_on_end=resolve_on_end,
            )
        )
        if item is not None:
            ctx.set_item("service", item)
        with ctx:
            span = span_from_context(ctx)
            assert (span.service, span.get_tag("version")) == at_start
            assert span.get_tag("_dd.svc_src") == "worker"
            span.service = "application"
    assert span.service == at_end


def test_service_replaced_during_the_operation_is_kept(test_spans):
    @dataclass
    class WorkerEvent(TracingEvent):
        event_name = "span.lifecycle"
        span_type = "worker"
        span_kind = "internal"

        def __post_init__(self):
            self.operation_name = "worker.run"

    @dataclass
    class KeepingEvent(WorkerEvent):
        resolve_service_on_end = False

    TracingSubscriber.register()
    events = [cls(component="worker", integration_config={}, service="worker") for cls in (WorkerEvent, KeepingEvent)]
    events.append(WorkerEvent(component="worker", integration_config={}, service="worker"))
    events[2].resolve_service_on_end = False
    services = []
    for event in events:
        with core.context_with_event(event) as ctx:
            span = span_from_context(ctx)
            span.service = "application"
        services.append(span.service)
    assert services == ["worker", "application", "application"]


def _worker_event(**kwargs):
    return TracingEvent.create(
        operation_name="worker.run",
        span_type="worker",
        span_kind="internal",
        component="test",
        integration_config={},
        **kwargs,
    )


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
            )
        )
        assert (span.resource, span.get_tag("text"), span.get_metric("number")) == ("updated", "a", 1.5)
        assert other.get_tag("text") is None
    assert span.resource == "updated"


def test_context_update_after_the_span_finished_is_ignored(test_spans):
    TracingSubscriber.register()
    ContextUpdateSubscriber.register()
    with tracer.trace("parent"):
        with core.context_with_event(_worker_event(resource="start")) as ctx:
            span = span_from_context(ctx)
        core.dispatch_event(ContextUpdateEvent(context=ctx, resource="late", tags={"late": "a"}))
    assert (span.resource, span.get_tag("late")) == ("start", None)


@pytest.mark.parametrize("start_resource", (None, "start"))
def test_context_update_keeps_a_resource_set_by_a_span_start_callback(test_spans, monkeypatch, start_resource):
    monkeypatch.setattr(config, "_otel_trace_semantics_enabled", True)
    TracingSubscriber.register()
    ContextUpdateSubscriber.register()

    def rename(span):
        if span.name == "worker.run":
            span.resource = "custom"

    core.on("trace.span_start", rename)
    with core.context_with_event(_worker_event(resource=start_resource)) as ctx:
        core.dispatch_event(ContextUpdateEvent(context=ctx, resource="updated"))
        span = span_from_context(ctx)
    assert span.resource == "custom"


def test_context_update_replaces_the_start_resource_with_otel_semantics(test_spans, monkeypatch):
    monkeypatch.setattr(config, "_otel_trace_semantics_enabled", True)
    TracingSubscriber.register()
    ContextUpdateSubscriber.register()
    with core.context_with_event(_worker_event(resource="start")) as ctx:
        core.dispatch_event(ContextUpdateEvent(context=ctx, resource="updated"))
        span = span_from_context(ctx)
    assert span.resource == "updated"


def test_signal_to_stop_is_kept_when_ending_the_span_fails(test_spans):
    class FailingSubscriber(TracingSubscriber):
        event_names = ("span.lifecycle",)

        @classmethod
        def on_started(cls, ctx):
            raise KeyboardInterrupt("stop")

        @classmethod
        def on_ended(cls, ctx, exc_info):
            raise ValueError("cleanup")

    FailingSubscriber.register()
    with pytest.raises(KeyboardInterrupt):
        core.context_with_event(_worker_event()).__enter__()
    (span,) = test_spans.pop()
    assert (span.finished, span.error, span.get_tag("error.message")) == (True, 1, "stop")


def test_interrupted_context_is_not_ended_twice(test_spans):
    ended = []

    class StoppedSubscriber(TracingSubscriber):
        event_names = ("span.lifecycle",)

        @classmethod
        def on_started(cls, ctx):
            raise KeyboardInterrupt("stop")

        @classmethod
        def on_ended(cls, ctx, exc_info):
            ended.append(exc_info[0])

    StoppedSubscriber.register()
    core.on("span.exception", lambda *args: ended.append("span.exception"))
    ctx = core.context_with_event(_worker_event())
    with pytest.raises(KeyboardInterrupt):
        ctx.__enter__()
    # The error path of an integration ends its context once more, as WSGI does.
    ctx.dispatch_ended_event(KeyboardInterrupt, KeyboardInterrupt("stop"), None)
    assert ended == [KeyboardInterrupt, "span.exception"]
    assert len(test_spans.pop()) == 1


def test_interrupted_span_that_its_handlers_finish_is_finished(test_spans):
    """An event with _end_span=False is interrupted before its handlers took over the span."""

    @dataclass
    class ManualEvent(TracingEvent):
        event_name = "test.manual"
        span_type = "test"
        span_kind = "internal"
        _end_span: bool = False

        def __post_init__(self):
            self.operation_name = "test.manual"

    class ManualSubscriber(TracingSubscriber):
        event_names = (ManualEvent.event_name,)

        @classmethod
        def on_started(cls, ctx):
            raise KeyboardInterrupt("stop")

    ManualSubscriber.register()
    with pytest.raises(KeyboardInterrupt):
        core.context_with_event(ManualEvent(component="test", integration_config={})).__enter__()
    (span,) = test_spans.pop()
    assert (span.finished, span.error, span.get_tag("error.message")) == (True, 1, "stop")


@pytest.mark.parametrize("base", (TracingSubscriber, SpanLifecycleSubscriber))
def test_signal_to_stop_in_a_started_handler_ends_the_span(test_spans, base):
    """The with block is not entered, so nothing else ends the span."""

    class StoppedSubscriber(base):
        event_names = ("span.lifecycle",)

        @classmethod
        def on_started(cls, ctx):
            raise KeyboardInterrupt("stop")

    StoppedSubscriber.register()
    with tracer.trace("enclosing") as enclosing:
        with pytest.raises(KeyboardInterrupt):
            core.context_with_event(_worker_event()).__enter__()
        assert tracer.current_span() is enclosing
    span = next(span for span in test_spans.pop() if span is not enclosing)
    assert (span.error, span.get_tag("error.message")) == (1, "stop")
    assert (enclosing.error, enclosing.get_tag("error.type")) == (0, None)


@pytest.mark.parametrize("error", (KeyboardInterrupt, asyncio.CancelledError))
@pytest.mark.parametrize("interrupted", ("span.starting", "on_started", "span.started"))
def test_signal_to_stop_in_a_lifecycle_phase_ends_the_span_once(test_spans, interrupted, error):
    calls = []

    def phase(name):
        calls.append(name)
        if name == interrupted:
            raise error("stop")

    class LifecycleSubscriber(SpanLifecycleSubscriber):
        event_names = ("span.lifecycle",)

        @classmethod
        def on_started(cls, ctx):
            phase("on_started")

        @classmethod
        def on_ended(cls, ctx, exc_info):
            phase("on_ended")

    LifecycleSubscriber.register()
    for name in ("span.starting", "span.started", "span.finishing"):
        core.on(f"{name}.span.lifecycle", lambda ctx, name=name: phase(name))
    with tracer.trace("enclosing") as enclosing:
        core.on("trace.span_finish", lambda span: calls.append("finished"))
        with pytest.raises(error):
            core.context_with_event(_worker_event()).__enter__()
        core.reset_listeners("trace.span_finish")
        assert tracer.current_span() is enclosing
        assert not enclosing.finished
    spans = [span for span in test_spans.pop() if span is not enclosing]
    started = ["span.starting", "on_started", "span.started"]
    expected = started[: started.index(interrupted) + 1]
    if interrupted == "span.starting":
        # There is no span yet, so nothing ends.
        assert spans == []
    else:
        expected += ["span.finishing", "on_ended", "finished"]
        assert [(span.error, span.get_tag("error.message")) for span in spans] == [(1, "stop")]
    assert calls == expected
    assert (enclosing.error, enclosing.get_tag("error.type")) == (0, None)


def test_error_in_a_started_handler_does_not_end_the_span(test_spans, monkeypatch):
    """dispatch does not raise it to the application, so the operation still runs under its span."""

    class FailingSubscriber(TracingSubscriber):
        event_names = ("span.lifecycle",)

        @classmethod
        def on_started(cls, ctx):
            raise ValueError("handler")

    FailingSubscriber.register()
    # Outside of tests, dispatch does not raise what a listener raises.
    monkeypatch.setattr(config, "_raise", False)
    with core.context_with_event(_worker_event()) as ctx:
        span = span_from_context(ctx)
        assert tracer.current_span() is span
        assert not span.finished
    assert test_spans.pop() == [span]
    assert span.error == 0


def test_signal_to_stop_before_the_span_exists_leaves_the_enclosing_span_alone(test_spans, monkeypatch):
    """A context of trace_handlers.py that is interrupted before it has a span does not end the active one."""

    def stop(ctx):
        raise SystemExit(1)

    monkeypatch.setattr(trace_handlers, "_get_parameters_for_new_span_directly_from_context", stop)
    core.on("context.started.django.middleware.__call__", trace_handlers._start_span)
    core.on("context.ended.django.middleware.__call__", trace_handlers._finish_span)
    with tracer.trace("web.request", service="web") as request:
        with pytest.raises(SystemExit):
            with core.context_with_data(
                "django.middleware.__call__",
                span_name="django.middleware",
                service="django",
                integration_config=config.django,
            ):
                pass
        assert (request.finished, request.error, request.service) == (False, 0, "web")
        assert tracer.current_span() is request
    assert test_spans.pop() == [request]
