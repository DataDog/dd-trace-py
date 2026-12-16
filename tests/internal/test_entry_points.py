import importlib.metadata as importlib_metadata
import logging
import sys

import pytest

from ddtrace.internal.utils import entry_points
from ddtrace.internal.utils.entry_points import distribution_name
from ddtrace.internal.utils.entry_points import entry_point_module_path
from ddtrace.internal.utils.entry_points import entry_points_with_distributions
from ddtrace.internal.utils.entry_points import first_party_entry_points
from ddtrace.internal.utils.entry_points import is_first_party_module
from ddtrace.internal.utils.entry_points import is_trusted_entry_point


GROUP = "ddtrace.products"


@pytest.fixture(params=[True, False], ids=["with-dist", "walk-distributions"])
def lookup_path(request, monkeypatch):
    """Exercise both lookup paths, whatever the running Python version."""
    if request.param and sys.version_info < (3, 10):
        pytest.skip("EntryPoint.dist needs Python 3.10")
    monkeypatch.setattr(entry_points, "_ENTRY_POINT_HAS_DIST", request.param)


@pytest.mark.parametrize(
    "raw, expected",
    [("ddtrace", "ddtrace"), ("DDTrace_Internal", "ddtrace-internal"), ("dd.trace--x", "dd-trace-x")],
)
def test_distribution_name_is_normalized(raw, expected):
    class _Dist:
        metadata = {"Name": raw}

    assert distribution_name(_Dist()) == expected


def test_distribution_name_without_name():
    class _Dist:
        metadata = {"Name": None}

    assert distribution_name(_Dist()) == ""


def test_distribution_name_when_metadata_has_no_name_key():
    """importlib_metadata 8 raises KeyError when indexing a missing key; a missing name is still just ""."""

    class _StrictMetadata(dict[str, str]):
        def __getitem__(self, key):
            raise KeyError(key)

    class _Dist:
        metadata = _StrictMetadata()

    assert distribution_name(_Dist()) == ""


class _FakeDist:
    def __init__(self, name):
        self.metadata = {"Name": name}


class _FakeEntryPoint:
    def __init__(self, name, value):
        self.name = name
        self.group = "ddtrace.products"
        self.value = value


@pytest.mark.parametrize("value, expected", [("mod", "mod"), ("mod:obj", "mod"), ("mod:pkg.obj", "mod")])
def test_entry_point_module_path_strips_the_object(value, expected):
    assert entry_point_module_path(_FakeEntryPoint("ep", value)) == expected


@pytest.mark.parametrize(
    "dist_name, value, expected",
    [
        # the family's distributions resolving into its module namespaces
        ("ddtrace", "ddtrace.internal.settings._supported_configurations", True),
        ("ddtrace", "ddtrace.internal.settings._supported_configurations:REGISTRY", True),
        ("DDTrace", "ddtrace._product", True),  # dist names are normalized
        ("ddtrace-internal", "_ddtrace_internal.settings._supported_configurations", True),
        ("ddtrace-coverage", "_ddtrace_coverage.provider", True),
        ("ddtrace-coverage", "_ddtrace_coveragefake.provider", False),
        ("ddtrace_internal", "_ddtrace_internal.provider", True),  # PEP 503 normalizes to ddtrace-internal
        ("ddtrace-serverless", "ddtrace._product", True),
        # untrusted: another distribution, or a family name pointing outside the namespaces
        ("evil", "ddtrace.internal.settings._supported_configurations", False),
        ("requests", "ddtrace.provider", False),
        ("ddtrace", "evil_module._supported_configurations", False),
        ("evil", "evil_module._registry", False),
        (None, "ddtrace.internal.settings._supported_configurations", False),  # malformed metadata
        # split names not registered on PyPI yet: not trusted until their package ships them (SDTEST-4101)
        ("ddtrace-native", "_ddtrace_native.provider", False),
        ("ddtrace-native-serverless", "_ddtrace_native.provider", False),
        ("ddtrace-coverage", "ddtrace.internal.coverage.provider", False),
        ("ddtrace-testing", "_ddtrace_testing.provider", False),
        ("ddtrace-internal-native", "_ddtrace_internal_native.provider", False),
        ("ddtrace-telemetry", "_ddtrace_telemetry.provider", False),
        ("ddtrace", "_ddtrace_testing.provider", False),
        ("ddtrace", "_ddtrace_telemetry.provider", False),
        # lookalike module names match no prefix: every prefix ends with the separator
        ("ddtrace", "ddtracefoo.provider", False),
        ("ddtrace", "ddtracer.provider", False),
        ("ddtrace-internal", "_ddtrace_internalfoo.provider", False),
        ("ddtrace-testing", "_ddtrace_testingevil.provider", False),
    ],
)
def test_is_trusted_entry_point(dist_name, value, expected):
    entry_point = _FakeEntryPoint("ep", value)

    assert is_trusted_entry_point(entry_point, _FakeDist(dist_name)) is expected


@pytest.mark.parametrize(
    "module_path, expected",
    [
        ("ddtrace.internal.product", True),
        ("_ddtrace_internal.provider", True),
        ("_ddtrace_testing.provider", False),  # not registered yet (SDTEST-4101)
        ("ddtrace", False),  # a prefix needs a submodule, as before the split
        ("ddtracefoo.provider", False),
        ("evil_module.ddtrace.provider", False),
    ],
)
def test_is_first_party_module(module_path, expected):
    assert is_first_party_module(module_path) is expected


def test_module_prefixes_end_with_the_separator():
    """A prefix without its trailing dot would let lookalike modules match, e.g. ddtracefoo for ddtrace."""

    assert all(prefix.endswith(".") for prefix in entry_points.FIRST_PARTY_MODULE_PREFIXES)


def test_first_party_entry_points_only_look_up_known_distributions(monkeypatch, caplog):
    requested = []
    trusted = _FakeEntryPoint("ddtrace", "ddtrace.provider")
    untrusted = _FakeEntryPoint("foreign", "foreign.provider")
    dist = _FakeDist("ddtrace")
    dist.entry_points = [untrusted, trusted]

    def distribution(name):
        requested.append(name)
        if name == "ddtrace":
            return dist
        if name == "ddtrace-internal":
            raise ValueError("invalid metadata")
        raise importlib_metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib_metadata, "distribution", distribution)
    monkeypatch.setattr(importlib_metadata, "distributions", lambda: pytest.fail("enumerated all distributions"))

    with caplog.at_level(logging.WARNING, logger="ddtrace.internal.utils.entry_points"):
        found = first_party_entry_points(GROUP)

    assert found == [(trusted, dist)]
    assert requested == list(entry_points.FIRST_PARTY_DISTRIBUTIONS)
    assert any("foreign.provider" in record.getMessage() for record in caplog.records)


def test_first_party_entry_points_put_the_products_first(monkeypatch):
    """ddtrace and ddtrace-serverless come before the split packages they install alongside.

    Telemetry takes the first provider found, so ddtrace-internal, and ddtrace-testing once registered, must not win.
    """
    dists = {}
    for name in entry_points.FIRST_PARTY_DISTRIBUTIONS:
        dists[name] = _FakeDist(name)
        dists[name].entry_points = [_FakeEntryPoint(name, "ddtrace.provider")]
    monkeypatch.setattr(importlib_metadata, "distribution", dists.__getitem__)

    found = [distribution_name(dist) for _, dist in first_party_entry_points(GROUP)]

    assert found == list(entry_points.FIRST_PARTY_DISTRIBUTIONS)
    assert found[:2] == ["ddtrace", "ddtrace-serverless"]


def test_entry_points_come_with_their_declaring_distribution(lookup_path):
    found = entry_points_with_distributions(GROUP)

    assert found, "ddtrace declares products"
    assert {ep.name for ep, _ in found} >= {"tracer"}
    assert {distribution_name(dist) for _, dist in found} == {"ddtrace"}
    assert all(ep.group == GROUP for ep, _ in found)


def test_both_paths_find_the_same_entry_points(monkeypatch):
    if sys.version_info < (3, 10):
        pytest.skip("EntryPoint.dist needs Python 3.10")
    monkeypatch.setattr(entry_points, "_ENTRY_POINT_HAS_DIST", True)
    with_dist = sorted(ep.name for ep, _ in entry_points_with_distributions(GROUP))
    monkeypatch.setattr(entry_points, "_ENTRY_POINT_HAS_DIST", False)
    walked = sorted(ep.name for ep, _ in entry_points_with_distributions(GROUP))

    assert with_dist == walked


def test_unknown_group_is_empty(lookup_path):
    assert entry_points_with_distributions("ddtrace.no_such_group") == []


def test_a_distribution_installed_twice_counts_once(monkeypatch):
    monkeypatch.setattr(entry_points, "_ENTRY_POINT_HAS_DIST", False)
    real = list(importlib_metadata.distributions())
    monkeypatch.setattr(importlib_metadata, "distributions", lambda: real + real)

    names = [ep.name for ep, _ in entry_points_with_distributions(GROUP)]

    assert len(names) == len(set(names))
