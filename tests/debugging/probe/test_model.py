from pathlib import Path
import sys

from ddtrace.debugging._budget import BudgetSpec
from ddtrace.debugging._budget import BudgetUnit
from ddtrace.debugging._expressions import DDExpression
from ddtrace.debugging._expressions import dd_compile
from ddtrace.debugging._probe.model import _resolve_source_file
from ddtrace.internal.rate_limiter import RateLimitExceeded
from tests.debugging.utils import create_log_line_probe


def test_resolve_source_file():
    rpath = Path(__file__).relative_to(Path.cwd())
    path = Path("some") / "prefix" / rpath

    # Test that we can handle arbitrary prefixes
    assert _resolve_source_file(str(path)) == Path(__file__).resolve()

    # Test that we fail if we have incomplete source paths
    child = rpath.relative_to(rpath.parent)
    assert _resolve_source_file(str(child)) is None


def test_resolve_source_file_windows_style_separators():
    rpath = Path(__file__).relative_to(Path.cwd())
    winpath = str(Path("some") / "prefix" / rpath).replace("/", "\\")

    # Test that Windows-style backslash separators are resolved correctly
    # even on POSIX systems.
    assert _resolve_source_file(winpath) == Path(__file__).resolve()


def test_mutability():
    before = create_log_line_probe(
        probe_id="test_mutability",
        version=1,
        condition=None,
        source_file="foo",
        line=1,
        template="",
        segments=[],
    )
    after = create_log_line_probe(
        probe_id="test_mutability",
        version=2,
        condition=DDExpression(dsl="True", callable=dd_compile(True)),
        source_file="foo",
        line=1,
        template="",
        segments=[],
    )

    assert before != after

    before._error_throttled_until = 420.0
    assert before.condition_error_limiter.limit() is not RateLimitExceeded
    assert before.condition_error_limiter.limit() is RateLimitExceeded
    before.update(after)

    assert before == after
    assert before._error_throttled_until == 0.0
    assert before.condition_error_limiter.limit() is not RateLimitExceeded


def test_update_resets_budget():
    def probe(version, limit):
        return create_log_line_probe(
            probe_id="test_update_resets_budget",
            version=version,
            condition=None,
            source_file="foo",
            line=1,
            template="",
            segments=[],
            budget_spec=BudgetSpec(limit, BudgetUnit.TOTAL),
        )

    before = probe(1, 1)
    assert before.budget.try_acquire()
    assert not before.budget.try_acquire()

    # Same version: nothing changes.
    budget = before.budget
    before.update(probe(1, 1))
    assert before.budget is budget

    # A new version starts with a full budget, with the new limit.
    before.update(probe(2, 2))
    assert before.budget is not budget
    assert before.budget.limit == 2
    assert before.budget.try_acquire()
    assert before.budget.try_acquire()
    assert not before.budget.try_acquire()


def test_probe_hash():
    probe = create_log_line_probe(
        probe_id="test_mutability",
        version=2,
        condition=DDExpression(dsl="True", callable=dd_compile(True)),
        source_file="foo",
        line=1,
        template="",
        segments=[],
    )

    assert hash(probe)


def test_resolve_source_file_same_filename_on_different_paths(tmp_path: Path):
    """
    Test that if we have sources with the same name along different Python
    paths, we resolve to the longest matching path.
    """
    # Setup the file system for the test
    (p := tmp_path / "a" / "b").mkdir(parents=True)
    (q := tmp_path / "c" / "b").mkdir(parents=True)

    (fp := p / "test_model.py").touch()
    (fq := q / "test_model.py").touch()

    # Patch the python path
    original_pythonpath = sys.path

    try:
        sys.path = [str(tmp_path / "c"), str(tmp_path)]
        assert (r := _resolve_source_file("a/b/test_model.py")) is not None and r.resolve() == fp.resolve(), r
        assert (r := _resolve_source_file("c/b/test_model.py")) is not None and r.resolve() == fq.resolve(), r
    finally:
        sys.path = original_pythonpath


def test_other_products_probes_have_no_budget():
    from ddtrace.debugging._exception.replay import SpanExceptionProbe
    from ddtrace.debugging._origin.span import EntrySpanProbe

    assert SpanExceptionProbe.build("exc-id", sys._getframe()).budget is None
    assert EntrySpanProbe.build("name", __name__, "function").budget is None
