"""Consumer fixture: calls the registry but never executes target module code."""

from tests.coverage.included_path import lazy_registry


def get(name):
    return lazy_registry.load(name)
