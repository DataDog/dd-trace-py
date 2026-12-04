"""The seam between this package and a tracer.

This package never imports ``ddtrace``. A tracer opts in by registering an implementation of
:class:`TracerIntegration` in the ``ddtrace_testing.tracer_integration`` entry-point group; without one, the
no-op default applies and tests run without tracing.
"""

import contextlib
import logging
import typing as t

from _ddtrace_internal.logger import logger_name
from _ddtrace_internal.utils.entry_points import first_party_entry_points
from _ddtrace_testing.internal.utils import PlainTestContext
from _ddtrace_testing.internal.utils import TestContext


log = logging.getLogger(logger_name(__name__))

ENTRY_POINT_GROUP = "ddtrace_testing.tracer_integration"


class TracerIntegration(t.Protocol):
    def install_global_trace_filter(self, writer: t.Any) -> None:
        """Forward the spans the tracer generates to ``writer``."""

    def uninstall_global_trace_filter(self) -> None: ...

    def enable_all_integrations(self) -> None: ...

    def enable_log_correlation(self, force: bool) -> None: ...  # noqa: FBT001

    def enable_selenium_integration(self) -> None: ...

    def get_tracer(self) -> t.Any:
        """Return the tracer, or None when there is none."""

    def trace_context(self, enabled: bool) -> t.ContextManager[TestContext]:  # noqa: FBT001
        """Context manager for one test to run in, yielding its trace and span ids."""


class NoOpTracerIntegration:
    """The default: no tracer, so nothing to install and tests get a plain context."""

    def install_global_trace_filter(self, writer: t.Any) -> None:
        return None

    def uninstall_global_trace_filter(self) -> None:
        return None

    def enable_all_integrations(self) -> None:
        return None

    def enable_log_correlation(self, force: bool) -> None:  # noqa: FBT001
        return None

    def enable_selenium_integration(self) -> None:
        return None

    def get_tracer(self) -> t.Any:
        return None

    def trace_context(self, enabled: bool) -> t.ContextManager[TestContext]:  # noqa: FBT001
        return _plain_context()


@contextlib.contextmanager
def _plain_context() -> t.Generator[TestContext, None, None]:
    yield PlainTestContext()


_integration: t.Optional[TracerIntegration] = None


def load_tracer_integration() -> TracerIntegration:
    """Return the registered tracer integration, loading it on first use. Falls back to the no-op default."""
    global _integration  # noqa: PLW0603
    if _integration is None:
        _integration = _discover()
    return _integration


def _discover() -> TracerIntegration:
    # Loading an integration runs its module, so only the ddtrace family's distributions may provide one, in the
    # trust policy's preference order (ddtrace first).
    for entry_point, _dist in first_party_entry_points(ENTRY_POINT_GROUP):
        try:
            factory = entry_point.load()
            integration: TracerIntegration = factory()
        except Exception:
            log.warning("Could not load tracer integration %s", entry_point.name, exc_info=True)
            continue
        log.debug("Using tracer integration %s", entry_point.name)
        return integration
    return NoOpTracerIntegration()
