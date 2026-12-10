import pytest


@pytest.mark.subprocess(
    parametrize={
        "TEST_SERVICE_KEY": ["worker_service_name", "service_name"],
        "TEST_FIRST_CALL_ENABLED": ["true", "false"],
    }
)
def test_beat_service_snapshots_across_repatch() -> None:
    import os

    import celery
    from celery.beat import Scheduler

    from ddtrace import config
    from ddtrace.contrib.internal.celery.patch import patch
    from ddtrace.contrib.internal.celery.patch import unpatch
    from ddtrace.trace import tracer
    from tests.utils import DummyWriter
    from tests.utils import override_config

    writer = DummyWriter()
    tracer._span_aggregator.writer = writer
    first_call_enabled = os.environ["TEST_FIRST_CALL_ENABLED"] == "true"
    service_key = os.environ["TEST_SERVICE_KEY"]

    with override_config("celery", {"worker_service_name": "original-worker", "service": "fallback-service"}):
        with celery.Celery("beat-service", broker="memory://", set_as_current=False) as app:
            used = Scheduler(app, lazy=True)
            unused = Scheduler(app, lazy=True)
            try:
                patch()
                tracer.enabled = first_call_enabled
                used.tick()
                assert [span.service for span in writer.pop()] == (["original-worker"] if first_call_enabled else [])

                tracer.enabled = True
                config.celery[service_key] = "updated-service"
                used.tick()
                unused.tick()
                unused_service = "updated-service" if service_key == "service_name" else "original-worker"
                spans = writer.pop()
                assert [span.name for span in spans] == ["celery.beat.tick", "celery.beat.tick"]
                assert [span.service for span in spans] == ["original-worker", unused_service]

                unpatch()
                config.celery.worker_service_name = "repatched-worker"
                patch()
                used.tick()
                unused.tick()
                fresh = Scheduler(app, lazy=True)
                fresh.tick()
                assert [span.service for span in writer.pop()] == [
                    "original-worker",
                    unused_service,
                    "repatched-worker",
                ]
            finally:
                unpatch()
                tracer.enabled = True
                tracer._context_provider.activate(None)
