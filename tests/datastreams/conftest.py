from unittest import mock

import pytest

from tests.datastreams.utils import EDGE_MS
from tests.datastreams.utils import record_http_checkpoints


@pytest.fixture
def dsm():
    with record_http_checkpoints() as recorder:
        yield recorder


@pytest.fixture
def clock():
    class Clock:
        now = EDGE_MS / 1e3 + 2

        def time(self):
            return self.now

    clock = Clock()
    with mock.patch("time.time", clock.time):
        yield clock
