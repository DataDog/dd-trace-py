"""
Dynamic import edges must complete the import-time dependency closure.

A registry-style module imports its targets through a computed __import__
call, which the static bytecode scan cannot see. When such a target is
imported outside every coverage context (the way pytest collection warms a
library under test) and a test only reaches it through the registry's cached
lookup, the target's import-time lines must still be attributed to the
test's coverage. Without the dynamically recorded edge, import-time changes
to the target (class-body tables, registry entries, plugin definitions) are
invisible to per-test coverage and to test selection built on it.
"""

import sys

import pytest


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Test specific to Python 3.12+ monitoring API")
@pytest.mark.subprocess(parametrize={"_DD_COVERAGE_FILE_LEVEL": ["true", "false"]})
def test_dynamic_import_edge_attributes_import_time_lines():
    # DEV: Required local imports for subprocess decorator
    import os
    from pathlib import Path

    from ddtrace.internal.coverage.code import ModuleCodeCollector
    from ddtrace.internal.coverage.installer import install
    from tests.coverage.utils import _get_relpath_dict

    cwd_path = os.getcwd()
    include_path = Path(cwd_path + "/tests/coverage/included_path/")
    file_level_mode = os.getenv("_DD_COVERAGE_FILE_LEVEL") == "true"

    install(include_paths=[include_path], collect_import_time_coverage=True)

    from tests.coverage.included_path import lazy_dependent

    # Warm the registry outside every coverage context, as pytest collection
    # would: the computed __import__ executes here, not inside the test below.
    lazy_dependent.get("lazy_target")

    with ModuleCodeCollector.CollectInContext() as context:
        # Cached lookup: runs lines of lazy_dependent and lazy_registry only;
        # no line of lazy_target executes inside the context.
        lazy_dependent.get("lazy_target")
        covered = _get_relpath_dict(cwd_path, context.get_covered_lines())

    target = "tests/coverage/included_path/lazy_target.py"
    assert target in covered, covered

    if not file_level_mode:
        # The TABLE assignment (line 3) is import-time code: without the dynamic
        # edge lazy_registry -> lazy_target it is attributed to no test.
        assert 3 in covered[target], covered[target]
