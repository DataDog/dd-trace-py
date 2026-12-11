from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import tempfile
import typing as t

import pytest

from ddtrace.internal.logger import logger_name
from ddtrace.internal.settings import env
from ddtrace.internal.utils.paths import relative_parts
from ddtrace.testing.internal.constants import DD_TEST_OPTIMIZATION_DISCOVERY_ENABLED
from ddtrace.testing.internal.constants import DD_TEST_OPTIMIZATION_DISCOVERY_FILE
from ddtrace.testing.internal.git import get_workspace_path
from ddtrace.testing.internal.pytest.utils import _get_test_parameters_json
from ddtrace.testing.internal.pytest.utils import _is_test_unskippable
from ddtrace.testing.internal.pytest.utils import item_to_test_ref
from ddtrace.testing.internal.utils import asbool


log = logging.getLogger(logger_name(__name__))

_DEFAULT_OUTPUT_PATH = ".testoptimization/tests-discovery/tests.json"

# Mirrors pytest's own exit status for "Interrupted: N errors during collection".
_COLLECTION_ERRORS_EXIT_CODE = 2

# Suffix of the collection summary written next to the tests file.
_COLLECTION_SUMMARY_SUFFIX = ".collection.json"

# Collection errors seen during the current session's collection phase.
# Consumed and reset by pytest_collection_finish.
_COLLECTION_ERRORS: list[tuple[str, Path, str]] = []

# Path of each collector, by node ID, to name the file of a collection error.
# Consumed and reset by pytest_collection_finish.
_COLLECTOR_PATHS: dict[str, Path] = {}

# Paths of the files pytest collected an item from, before deselection.
# Consumed and reset by pytest_collection_finish.
_COLLECTED_PATHS: set[Path] = set()


def is_discovery_mode_enabled() -> bool:
    return asbool(env.get(DD_TEST_OPTIMIZATION_DISCOVERY_ENABLED))


def _get_output_path() -> Path:
    return Path(env.get(DD_TEST_OPTIMIZATION_DISCOVERY_FILE, _DEFAULT_OUTPUT_PATH))


def _is_item_skipped(item: pytest.Item) -> bool:
    """Return True if the item will definitely be skipped at execution time.

    Handles pytest.mark.skip (unconditional) and pytest.mark.skipif with
    non-string conditions. String conditions are not evaluated (would require
    exec in the test module's namespace) so those tests are conservatively
    included.
    """
    if item.get_closest_marker("skip") is not None:
        return True
    for marker in item.iter_markers("skipif"):
        condition = marker.args[0] if marker.args else marker.kwargs.get("condition")
        if condition is None or isinstance(condition, str):
            # String conditions require eval in the test module's namespace, which
            # we can't do safely at collection time. None conditions arise when
            # @pytest.mark.skipif is used with only a reason= kwarg and no positional
            # condition — pytest 9 accepts this and skips the test at runtime, but
            # does not signal it during collection.
            # Conservatively include in both cases rather than risk hiding a test.
            continue
        if condition:
            return True
    return False


def _get_collection_summary_path(output_path: Path) -> Path:
    return output_path.with_name(output_path.name + _COLLECTION_SUMMARY_SUFFIX)


def _get_node_path(node: t.Union[pytest.Item, pytest.Collector]) -> Path:
    return Path(node.path if hasattr(node, "path") else getattr(node, "fspath", "")).absolute()


def _get_source_file(path: Path, workspace_path: t.Optional[Path]) -> str:
    if workspace_path is not None:
        relative = relative_parts(path, workspace_path)
        if relative is not None:
            return "/".join(relative) if relative else "."
    return str(path)


def _get_suite_source_file(item: pytest.Item, workspace_path: t.Optional[Path]) -> str:
    return _get_source_file(_get_node_path(item), workspace_path)


def _get_test_info(item: pytest.Item, workspace_path: t.Optional[Path]) -> dict[str, t.Any]:
    test_ref = item_to_test_ref(item)
    return {
        "name": test_ref.name,
        "suite": test_ref.suite.name,
        "module": test_ref.suite.module.name,
        "parameters": _get_test_parameters_json(item),
        "suiteSourceFile": _get_suite_source_file(item, workspace_path),
        "unskippable": _is_test_unskippable(item),
    }


@pytest.hookimpl(tryfirst=True)  # type: ignore[misc]
def pytest_make_collect_report(collector: pytest.Collector) -> None:
    """Record the collector's own path, since a node ID is relative to the
    collection argument rather than the rootdir when the two differ.

    Returns None, so pytest's own implementation still makes the report.
    """
    if is_discovery_mode_enabled():
        _COLLECTOR_PATHS[collector.nodeid] = _get_node_path(collector)


@pytest.hookimpl(tryfirst=True)  # type: ignore[misc]
def pytest_collectreport(report: pytest.CollectReport) -> None:
    """Record collection errors so discovery mode can surface them.

    Without this, discovery mode writes only the successfully collected tests
    and exits 0: files that fail collection (import errors, same-basename
    import mismatches, ...) silently drop out of the discovery output.

    pytest calls this hook with the final report, after any hook wrapper has
    replaced the one pytest made.
    """
    if not is_discovery_mode_enabled() or not report.failed:
        return

    path = _COLLECTOR_PATHS.get(report.nodeid) or Path(report.nodeid.split("::", 1)[0]).absolute()
    _COLLECTION_ERRORS.append((report.nodeid, path, str(getattr(report, "longrepr", ""))))


@pytest.hookimpl(tryfirst=True)  # type: ignore[misc]
def pytest_itemcollected(item: pytest.Item) -> None:
    """Record the file of each collected item, before deselection and whatever its markers say."""
    if not is_discovery_mode_enabled():
        return

    _COLLECTED_PATHS.add(_get_node_path(item))


@pytest.hookimpl(tryfirst=True)  # type: ignore[misc]
def pytest_collection_finish(session: pytest.Session) -> None:
    """Write the collected tests as JSON Lines, and a summary of the collection, then end the session.

    pytest calls this hook once pytest_collection_modifyitems has returned, so the markers that conftest hooks and
    hook wrappers add during collection are on the items. Each line's "unskippable" field says whether the test
    carries the ITR unskippable marker, as decided when the test runs.

    The summary, written next to the tests file with the ".collection.json" suffix, holds:
    - "errors": the files that failed to collect, each with pytest's message. A directory stands for its
      conftest.py when that fails.
    - "collectedFiles": the sorted files pytest collected an item from, including files whose items are all
      skipped or deselected.
    - "staticSkips": the tests left out of the tests file because they are skipped whatever runs, in the same
      records.
    Paths are relative to the workspace, as "suiteSourceFile" is.
    """
    if not is_discovery_mode_enabled():
        return

    workspace_path: t.Optional[Path] = None
    try:
        workspace_path = get_workspace_path()
    except Exception:
        log.debug("Could not determine workspace path for test discovery", exc_info=True)

    output_path = _get_output_path()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # A summary left from an earlier run must not pass for this run's, if this run fails to write its own.
    summary_path = _get_collection_summary_path(output_path)
    try:
        summary_path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        log.warning("Could not remove the previous test discovery collection summary %s", summary_path, exc_info=True)

    skipped_items: list[pytest.Item] = []
    with open(output_path, "w", encoding="utf-8") as f:
        for item in session.items:
            if _is_item_skipped(item):
                skipped_items.append(item)
                continue
            f.write(json.dumps(_get_test_info(item, workspace_path)) + "\n")

    collection_errors = _COLLECTION_ERRORS[:]
    _COLLECTION_ERRORS.clear()
    collected_paths = _COLLECTED_PATHS.copy()
    _COLLECTED_PATHS.clear()
    _COLLECTOR_PATHS.clear()

    summary_head = {
        "errors": [
            {"file": _get_source_file(path, workspace_path), "message": message}
            for _, path, message in collection_errors
        ],
        "collectedFiles": sorted({_get_source_file(path, workspace_path) for path in collected_paths}),
    }
    # Written to a temporary file of this run's own and moved into place, so a failed write leaves no partial
    # summary, and runs that share the output path don't write into each other's file.
    temp_path: t.Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=summary_path.parent,
            prefix=summary_path.name + ".",
            suffix=".tmp",
            delete=False,
        ) as f:
            temp_path = Path(f.name)
            # Each static skip is serialized as it is written, since its parameters can be large.
            f.write(json.dumps(summary_head)[:-1] + ', "staticSkips": [')
            for index, item in enumerate(skipped_items):
                if index:
                    f.write(", ")
                f.write(json.dumps(_get_test_info(item, workspace_path)))
            f.write("]}")
        os.replace(temp_path, summary_path)
    except OSError:
        # The summary adds to the tests file, so failing to write it must not fail a discovery that succeeded.
        log.warning("Could not write the test discovery collection summary next to %s", output_path, exc_info=True)
        if temp_path is not None:
            try:
                temp_path.unlink()
            except OSError:
                pass

    log.info("Test discovery complete: wrote tests to %s", output_path)

    if collection_errors:
        failed_nodes = [nodeid for nodeid, _, _ in collection_errors]
        detail = ", ".join(failed_nodes[:5])
        if len(failed_nodes) > 5:
            detail += f" (and {len(failed_nodes) - 5} more)"
        message = f"Test discovery found {len(collection_errors)} collection error(s): {detail}"
        if session.config.option.continue_on_collection_errors:
            log.warning("%s; continuing with partial results (--continue-on-collection-errors)", message)
            pytest.exit("Test discovery complete (with collection errors)", returncode=0)
        log.error("%s", message)
        pytest.exit(message, returncode=_COLLECTION_ERRORS_EXIT_CODE)
    pytest.exit("Test discovery complete", returncode=0)
