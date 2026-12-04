"""Extracted from dd-trace-py (``ddtrace/testing/internal/coverage_py/patch.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

from typing import Any
from typing import Optional
from typing import Union

import wrapt

from _ddtrace_internal.logger import get_logger
from _ddtrace_internal.utils.wrappers import unwrap as _u
from _ddtrace_testing.internal.coverage_py.lcov import report_lcov


try:
    import coverage
    from coverage import Coverage
except ImportError:
    coverage = None  # type: ignore[misc,assignment]
    Coverage = None  # type: ignore[misc,assignment]


log = get_logger(__name__)

# Constant for backwards compatibility
PCT_COVERED_KEY = "pct_covered"

# Coverage instance and percentage cache
_coverage_instance: Optional[Any] = None
_owns_coverage_instance = False
_cached_coverage_percentage: Optional[float] = None

# External tools such as pytest-cov can own Coverage.current(). We may cache
# their instance to generate reports, but must never stop, save, or erase it.


def get_version() -> str:
    return ""


def _supported_versions() -> dict[str, str]:
    return {"coverage": "*"}


def patch() -> None:
    """Patch Coverage.py to capture coverage percentage when reports are generated."""
    if coverage is None or getattr(coverage, "_datadog_patch", False):
        return

    coverage._datadog_patch = True
    wrapt.wrap_function_wrapper(coverage, "Coverage.report", coverage_report_wrapper)


def unpatch() -> None:
    """Remove Coverage.py patching."""
    if coverage is None or not getattr(coverage, "_datadog_patch", False):
        return

    _u(coverage.Coverage, "report")
    coverage._datadog_patch = False


def _is_coverage_available():
    return coverage is not None


def coverage_report_wrapper(func: Any, instance: Any, args: tuple, kwargs: dict) -> Any:
    """Wrapper to cache percentage when report() is called."""
    global _cached_coverage_percentage

    pct_covered = func(*args, **kwargs)
    _cached_coverage_percentage = pct_covered
    return pct_covered


def generate_coverage_report(format_type: str = "text", cov: Optional[Any] = None, **kwargs: Any) -> Optional[float]:
    """
    Generate a coverage report in the specified format.

    Args:
        format_type: Type of report to generate ("text", "lcov")
        cov: Coverage instance (defaults to current instance)
        **kwargs: Additional arguments for the report method

    Returns:
        Coverage percentage, or None if unavailable
    """
    global _cached_coverage_percentage

    if coverage is None:
        return None

    if cov is None:
        cov = get_coverage_instance()

    if cov is None:
        log.debug("No coverage instance available")
        return None

    try:
        if format_type == "lcov":
            pct_covered = report_lcov(cov, **kwargs)
        else:  # Default to text report
            pct_covered = cov.report(**kwargs)

        if pct_covered is not None:
            _cached_coverage_percentage = pct_covered
        return pct_covered
    except Exception as e:
        log.warning("An exception occurred when running a coverage report: %s", e)
        return None


def run_coverage_report() -> None:
    """Run a coverage report on the current instance (backward compatibility)."""
    generate_coverage_report("text")


# ============================================================================
# Simple wrappers around Coverage.py API
# ============================================================================


def start_coverage(
    source: Any = None,
    omit: Any = None,
    include: Any = None,
    config_file: Any = True,
    auto_data: bool = False,
    data_suffix: Optional[Union[bool, str]] = None,
    **kwargs: Any,
) -> Optional[Any]:
    """
    Start coverage collection.

    Args:
        source: List of file paths or package names to measure
        omit: List of file paths to omit
        include: List of file paths to include
        config_file: Path to .coveragerc, or True for default, or False to disable
        auto_data: If True, save data automatically at exit
        data_suffix: Suffix for the data file
        **kwargs: Additional arguments for Coverage()

    Returns:
        The Coverage instance, or None if coverage.py is not available
    """
    if Coverage is None:
        log.debug("coverage.py is not available")
        return None

    # Check if coverage is already running
    try:
        existing = Coverage.current()
        if existing is not None:
            log.debug("Coverage is already running")
            if existing is not _coverage_instance:
                set_coverage_instance(existing)
            return existing
    except Exception:
        log.debug("Failed to access running coverage", exc_info=True)

    try:
        cov = Coverage(
            source=source,
            omit=omit,
            include=include,
            config_file=config_file,
            auto_data=auto_data,
            data_suffix=data_suffix,
            **kwargs,
        )
        cov.start()
        _set_coverage_instance(cov, owned=True)
        log.debug("Started coverage collection")
        return cov
    except Exception as e:
        log.warning("Failed to start coverage: %s", e, exc_info=True)
        return None


def stop_coverage(save: bool = True, erase: bool = False) -> Optional[Any]:
    """
    Stop coverage collection.

    Args:
        save: If True, save the collected data
        erase: If True, erase the data after stopping

    Returns:
        The Coverage instance, or None if not running
    """
    if coverage is None:
        return None

    cov = get_coverage_instance()
    if cov is None:
        log.debug("No coverage instance is running")
        return None

    if not _owns_coverage_instance:
        log.debug("Coverage instance is externally managed; skipping stop")
        if erase:
            # Clear our reference even though we don't own the instance.  The caller
            # asked for a clean slate; we must not touch the external session but we
            # must reflect the "not running" state in is_coverage_running().
            reset_coverage_state()
        return cov

    try:
        cov.stop()
        if save:
            cov.save()
        if erase:
            cov.erase()
            # Clear reference when data is erased
            reset_coverage_state()
        log.debug("Stopped coverage (save=%s, erase=%s)", save, erase)
        return cov
    except Exception as e:
        log.warning("Failed to stop coverage: %s", e, exc_info=True)
        return None


def get_coverage_instance() -> Optional[Any]:
    """
    Get the current Coverage instance.

    Returns:
        The Coverage instance, or None if not available
    """
    if coverage is None:
        return None

    # Return cached instance if available
    if _coverage_instance is not None:
        return _coverage_instance

    # Fall back to checking for an external running instance
    try:
        return Coverage.current()
    except Exception as e:
        log.debug("Failed to get coverage instance: %s", e)
        return None


def set_coverage_instance(cov_instance: Any) -> None:
    """
    Set the current coverage instance.

    Args:
        cov_instance: The coverage instance to set
    """
    _set_coverage_instance(cov_instance, owned=False)
    log.debug("Set coverage instance")


def _set_coverage_instance(cov_instance: Any, owned: bool) -> None:
    global _coverage_instance, _owns_coverage_instance
    _coverage_instance = cov_instance
    _owns_coverage_instance = owned


def reset_coverage_state() -> None:
    """
    Reset all coverage state.
    """
    global _coverage_instance, _owns_coverage_instance, _cached_coverage_percentage
    _coverage_instance = None
    _owns_coverage_instance = False
    _cached_coverage_percentage = None
    log.debug("Reset coverage state")


def reset_all_coverage_state() -> None:
    """Reset all coverage state, including coverage.py's own ``Coverage.current()`` singleton.

    This is more aggressive than :func:`reset_coverage_state` — it also drains
    the ``Coverage._instances`` stack so that ``Coverage.current()`` returns
    ``None``.  Use this only for **test isolation**, not in production code
    paths where an external coverage session (e.g. pytest-cov) may still be
    active.
    """
    reset_coverage_state()
    _clear_coverage_current()


def _clear_coverage_current() -> None:
    """Clear the coverage.py library's own 'current' instance reference.

    This prevents ``Coverage.current()`` from returning a stale instance that
    leaked from a previous test run.  ``Coverage.current()`` (added in
    coverage.py 5.0) returns the top of an internal ``Coverage._instances``
    stack.  Instances are pushed by ``start()`` and popped by ``stop()``.
    """
    if Coverage is None:
        return

    if not hasattr(Coverage, "current"):
        return  # coverage.py < 5.0, no current() concept

    # Pop all stacked instances via the public stop() API.
    try:
        while Coverage.current() is not None:
            try:
                Coverage.current().stop()
            except Exception:
                # stop() failed — break out to avoid an infinite loop and
                # fall through to the private-attribute fallback below.
                break
    except Exception:
        log.debug("Failed to clear coverage current instances via stop()", exc_info=True)

    # If stop() didn't fully clear the stack (e.g. an instance's stop() raises),
    # clear the private storage directly as a last resort.
    if hasattr(Coverage, "_instances"):
        try:
            if Coverage.current() is not None:
                Coverage._instances.clear()
        except Exception:
            log.debug("Failed to clear Coverage._instances", exc_info=True)


def clear_coverage_instance() -> None:
    """
    Clear the coverage instance (alias for reset_coverage_state for backward compatibility).
    """
    reset_coverage_state()


def is_coverage_running() -> bool:
    return get_coverage_instance() is not None


def owns_coverage_instance() -> bool:
    """Whether the cached coverage instance was started (and is owned) by ddtrace."""
    return _owns_coverage_instance


def generate_lcov_report(cov: Optional[Any] = None, **kwargs: Any) -> Optional[float]:
    return generate_coverage_report("lcov", cov, **kwargs)


def get_coverage_percentage() -> Optional[float]:
    """Get the cached coverage percentage from the last report."""
    return _cached_coverage_percentage


def get_coverage_data() -> dict[str, Any]:
    """
    Get coverage metadata dict (for backwards compatibility).

    Returns a dict with PCT_COVERED_KEY if percentage is cached.
    """
    if _cached_coverage_percentage is not None:
        return {PCT_COVERED_KEY: _cached_coverage_percentage}
    return {}


def erase_coverage() -> None:
    """Erase all coverage data and clear the cache."""
    cov = get_coverage_instance()
    if cov and _owns_coverage_instance:
        try:
            cov.erase()
        except Exception as e:
            log.warning("Failed to erase coverage: %s", e)

    # Clear cache since data is gone
    reset_coverage_state()
