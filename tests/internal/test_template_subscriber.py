from ddtrace import config
from ddtrace._trace.subscribers.template import TemplateRenderSubscriber
from ddtrace.constants import SPAN_KIND
from ddtrace.contrib._events.template import TemplateRenderEvent
from ddtrace.internal import core
from ddtrace.internal.settings.integration import IntegrationConfig
from ddtrace.internal.span_bus import span_from_context


def test_template_render(test_spans):
    """An integration can learn the name and the path of the template during the call."""
    TemplateRenderSubscriber.register()
    event = TemplateRenderEvent(
        component="engine", operation_name="engine.render", integration_config=IntegrationConfig(config, "engine")
    )
    with core.context_with_event(event) as ctx:
        span = span_from_context(ctx)
        event.template_name = "index.html"
        event.template_path = "/templates/index.html"
    assert test_spans.pop() == [span]
    assert (span.name, span.resource, span.span_type) == ("engine.render", "index.html", "template")
    assert span.get_tag("engine.template_name") == "index.html"
    assert span.get_tag("engine.template_path") == "/templates/index.html"
    assert span.get_tag(SPAN_KIND) is None
