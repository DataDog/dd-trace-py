import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ddtrace.internal import entry_points
from ddtrace.internal._entry_points_snapshot import ENTRY_POINTS


REPO_ROOT = Path(__file__).parents[2]
INTEGRATION_HOOKS = "ddtrace.integration_hooks"
PRODUCTS = "ddtrace.products"


def _metadata_entry_point(name, value, group, dist_name):
    entry_point = MagicMock()
    entry_point.name, entry_point.value, entry_point.group = name, value, group
    dist = MagicMock()
    dist.metadata = {"Name": dist_name}
    return entry_point, dist


@pytest.fixture
def no_metadata(monkeypatch):
    """A frozen or vendored app: no installed metadata declares any entry point."""
    monkeypatch.setattr(entry_points, "entry_points_with_distributions", lambda group: [])


def test_snapshot_matches_pyproject():
    # scripts/lint entry-points-snapshot-check enforces the same; this catches drift in the test suites too.
    spec = importlib.util.spec_from_file_location(
        "entry_points_snapshot", REPO_ROOT / "scripts" / "entry_points_snapshot.py"
    )
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    pyproject = (REPO_ROOT / "pyproject.toml").read_text()
    assert (REPO_ROOT / "ddtrace" / "internal" / "_entry_points_snapshot.py").read_text() == generator.generate_module(
        pyproject
    )


@pytest.mark.parametrize("group", [INTEGRATION_HOOKS, PRODUCTS])
def test_ddtrace_entry_points_are_found_without_metadata(no_metadata, group):
    found = entry_points.get_entry_points(group)
    assert [(ep.name, ep.value) for ep, _ in found] == list(ENTRY_POINTS[group])
    assert all(entry_points.is_trusted(ep, dist) for ep, dist in found)


def test_tracer_product_is_found_without_metadata(no_metadata):
    assert "tracer" in {ep.name for ep, _ in entry_points.get_entry_points(PRODUCTS)}


def test_snapshot_entry_point_loads_its_module(no_metadata):
    import ddtrace.llmobs._contrib.anthropic as anthropic_hooks

    (anthropic,) = [ep for ep, _ in entry_points.get_entry_points(INTEGRATION_HOOKS) if ep.name == "anthropic"]
    assert anthropic.load() is anthropic_hooks


def test_unreadable_metadata_falls_back_to_snapshot(monkeypatch):
    def broken(group):
        raise OSError("unreadable metadata")

    monkeypatch.setattr(entry_points, "entry_points_with_distributions", broken)
    assert [ep.name for ep, _ in entry_points.get_entry_points(PRODUCTS)] == [
        name for name, _ in ENTRY_POINTS[PRODUCTS]
    ]


@pytest.mark.parametrize("dist_name", ["ddtrace", "ddtrace-serverless"])
def test_metadata_of_distributions_built_from_pyproject_is_replaced(monkeypatch, dist_name):
    # Both wheels are built from the same pyproject.toml: their entries duplicate the snapshot, or are stale.
    stale = _metadata_entry_point("anthropic", "ddtrace.llmobs._contrib.renamed", INTEGRATION_HOOKS, dist_name)
    duplicates = [
        _metadata_entry_point(name, value, INTEGRATION_HOOKS, dist_name)
        for name, value in ENTRY_POINTS[INTEGRATION_HOOKS]
    ]
    monkeypatch.setattr(entry_points, "entry_points_with_distributions", lambda group: [stale, *duplicates])

    found = entry_points.get_entry_points(INTEGRATION_HOOKS)

    assert [(ep.name, ep.value) for ep, _ in found] == list(ENTRY_POINTS[INTEGRATION_HOOKS])
    assert all(dist is entry_points._SNAPSHOT_DISTRIBUTION for _, dist in found)


def test_other_first_party_distributions_are_kept(monkeypatch):
    other = _metadata_entry_point("anthropic", "_ddtrace_internal.hooks", INTEGRATION_HOOKS, "ddtrace-internal")
    monkeypatch.setattr(entry_points, "entry_points_with_distributions", lambda group: [other])

    found = entry_points.get_entry_points(INTEGRATION_HOOKS)

    assert found[-1] == other
    assert len(found) == len(ENTRY_POINTS[INTEGRATION_HOOKS]) + 1


def test_groups_without_snapshot_use_metadata_only(monkeypatch):
    declared = _metadata_entry_point("x", "ddtrace.x", "ddtrace.other_group", "ddtrace")
    monkeypatch.setattr(entry_points, "entry_points_with_distributions", lambda group: [declared])
    assert entry_points.get_entry_points("ddtrace.other_group") == [declared]
