import pytest


@pytest.mark.subprocess(
    env={"DD_CELERY_DISTRIBUTED_TRACING": "true"}, parametrize={"TEST_PATCH_TARGET": ["app", "subclass"]}
)
def test_global_patch_after_app_unpatch() -> None:
    import os

    from celery import Celery

    from ddtrace.contrib.celery import patch_app
    from ddtrace.contrib.celery import unpatch_app
    from ddtrace.contrib.internal.celery.patch import patch
    from ddtrace.contrib.internal.celery.patch import unpatch
    from ddtrace.trace import tracer
    from tests.utils import DummyWriter

    writer = DummyWriter()
    tracer._span_aggregator.writer = writer

    class CustomCelery(Celery):
        pass

    with CustomCelery("repatched", broker="memory://", set_as_current=False) as app:
        target = app if os.environ["TEST_PATCH_TARGET"] == "app" else CustomCelery

        @app.task(shared=False)
        def task() -> int:
            return 42

        try:
            patch_app(target)
            unpatch_app(target)
            patch()

            assert not target.__dict__["__datadog_patch"]
            assert Celery.__datadog_patch
            result = task.apply(headers={"x-datadog-trace-id": "12345", "x-datadog-parent-id": "67890"})
            assert result.get() == 42

            spans = writer.pop()
            assert len(spans) == 1
            assert spans[0].name == "celery.run"
            assert spans[0].resource == task.name
            assert spans[0].trace_id == 12345
            assert spans[0].parent_id == 67890
        finally:
            unpatch()
            tracer._context_provider.activate(None)
