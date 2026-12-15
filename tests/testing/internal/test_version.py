import importlib.metadata

import pytest

from ddtrace.testing.internal import version


@pytest.mark.parametrize(
    "installed,expected",
    [
        ({"ddtrace": "1.2.3", "ddtrace-testing": "2.0.0"}, "1.2.3"),
        ({"ddtrace-serverless": "1.2.3", "ddtrace-testing": "2.0.0"}, "1.2.3"),
        ({"ddtrace": None, "ddtrace-serverless": "1.2.3"}, "1.2.3"),
        ({"ddtrace-testing": "2.0.0"}, "0.0.0"),
    ],
)
def test_only_the_distribution_that_ships_the_writer_supplies_its_version(monkeypatch, installed, expected):
    monkeypatch.setattr(importlib.metadata, "version", installed.__getitem__)
    assert version._find_version() == expected
