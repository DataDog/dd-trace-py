import importlib.metadata

from ddtrace.testing.internal import version


def test_the_shipping_distribution_is_ddtrace_in_dd_trace_py():
    assert version._shipping_distribution() == "ddtrace"


def test_python_3_9_has_no_package_distributions_and_reports_ddtrace(monkeypatch):
    """importlib.metadata.packages_distributions was added in Python 3.10."""
    monkeypatch.delattr(importlib.metadata, "packages_distributions", raising=False)

    assert version._shipping_distribution() == "ddtrace"
