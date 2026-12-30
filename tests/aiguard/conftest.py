from collections.abc import Iterator

import pytest


@pytest.fixture
def aiguard_active_context() -> Iterator[None]:
    """Simulate a framework that has already claimed AI Guard evaluation."""
    from ddtrace.aiguard._context import aiguard_context

    with aiguard_context():
        yield
