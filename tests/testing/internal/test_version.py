import importlib.metadata

import pytest

from ddtrace.testing.internal import version


def test_the_shipping_distribution_is_ddtrace_in_dd_trace_py():
    assert version._shipping_distribution() == "ddtrace"


def test_python_3_9_has_no_package_distributions_and_reports_ddtrace(monkeypatch):
    """importlib.metadata.packages_distributions was added in Python 3.10."""
    monkeypatch.delattr(importlib.metadata, "packages_distributions", raising=False)

    assert version._shipping_distribution() == "ddtrace"


def test_direct_lookups_do_not_scan_the_installed_distributions(monkeypatch):
    """The scan is slow with many distributions installed, so ddtrace's own name is tried before it."""
    monkeypatch.setattr(version, "_shipping_distribution", lambda: pytest.fail("scanned"))
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "1.2.3" if name == "ddtrace" else 1 / 0)

    assert version._find_version() == "1.2.3"


def test_a_distribution_under_another_name_is_found_by_the_scan(monkeypatch):
    monkeypatch.setattr(version, "_shipping_distribution", lambda: "ddtrace-serverless")
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "2.0.0" if name == "ddtrace-serverless" else 1 / 0)

    assert version._find_version() == "2.0.0"


def test_an_unreadable_version_is_zero(monkeypatch):
    monkeypatch.setattr(importlib.metadata, "version", lambda name: 1 / 0)

    assert version._find_version() == "0.0.0"
