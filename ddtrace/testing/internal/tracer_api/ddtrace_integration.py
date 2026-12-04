"""dd-trace-py's implementation of the ddtrace-testing tracer integration.

Registered in the ``ddtrace_testing.tracer_integration`` entry-point group (see pyproject.toml). The library identity
does not depend on it: telemetry and test events read it from distribution metadata, preferring ddtrace. The tracer
is only imported by the methods that use it, so a run with the tracer integration disabled does not import it.
"""

import contextlib
import logging
import typing as t

from _ddtrace_testing.internal.utils import DDTESTOPT_ROOT_SPAN_RESOURCE
from _ddtrace_testing.internal.utils import DDTraceTestContext
from _ddtrace_testing.internal.utils import PlainTestContext
from _ddtrace_testing.internal.utils import TestContext


if t.TYPE_CHECKING:
    # Annotation only: the writer imports telemetry, which loads this integration, so a runtime import would be a cycle.
    from _ddtrace_testing.internal.writer import TestOptWriter

log = logging.getLogger(__name__)


class DDTraceTracerIntegration:
    def install_global_trace_filter(self, writer: "TestOptWriter") -> None:
        """Install a trace processor in the global tracer that forwards its spans to ddtrace.testing."""
        import ddtrace

        from .span_processor import TestOptSpanProcessor

        span_processor = TestOptSpanProcessor(writer)

        ddtrace.tracer.configure(trace_processors=[span_processor])

    def uninstall_global_trace_filter(self) -> None:
        import ddtrace

        ddtrace.tracer.configure(trace_processors=[])

    def enable_all_integrations(self) -> None:
        try:
            from ddtrace._monkey import _patch_all

            _patch_all()
        except Exception:
            log.exception("Error enabling ddtrace integrations")

    def enable_log_correlation(self, force: bool) -> None:
        """
        Patch the logging integration so log records carry the active test's trace_id/span_id.

        The patch is applied if ddtrace's logs injection is enabled, or if `force` is set (e.g. when logs are
        submitted to Datadog, which requires the IDs on every record).
        """
        import ddtrace

        if not (ddtrace.config._logs_injection or force):
            return None

        try:
            from ddtrace.contrib.internal.logging.patch import patch as _patch_logging

            _patch_logging()  # type: ignore[no-untyped-call]
        except ImportError:
            log.warning("Could not import ddtrace logging patch; log records will not carry trace/span IDs.")

    def enable_selenium_integration(self) -> None:
        """
        Patch Selenium so browser tests get test visibility tags (test.is_browser, test.browser.*).

        The Selenium integration looks for the root span with type=test that `trace_context()` creates.
        """
        try:
            from ddtrace.contrib.internal.selenium.patch import patch as patch_selenium

            patch_selenium()
        except Exception:
            log.debug("Could not patch Selenium for test visibility", exc_info=True)

    def get_tracer(self) -> t.Any:
        import ddtrace

        return ddtrace.tracer

    def trace_context(self, enabled: bool) -> t.ContextManager[TestContext]:
        """
        Create a trace context for a test to run.

        If ddtrace is enabled, a ddtrace context will be started; any spans created inside the test (e.g.,
        instrumented HTTP requests) will be children of this context. Otherwise it yields a dummy context with a
        freshly generated trace_id and span_id.
        """
        if enabled:
            return _ddtrace_context()
        return _plain_context()


@contextlib.contextmanager
def _ddtrace_context() -> t.Generator[DDTraceTestContext, None, None]:
    import ddtrace

    # TODO: check if this breaks async tests.
    # This seems to be necessary because buggy ddtrace integrations can leave spans
    # unfinished, and spans for subsequent tests will have the wrong parent.
    ddtrace.tracer.context_provider.activate(None)

    with ddtrace.tracer.trace(DDTESTOPT_ROOT_SPAN_RESOURCE) as root_span:
        root_span.set_tag("type", "test")  # Selenium integration checks the span type.
        root_span.set_tag("span.kind", "test")
        yield DDTraceTestContext(root_span)


@contextlib.contextmanager
def _plain_context() -> t.Generator[PlainTestContext, None, None]:
    yield PlainTestContext()
