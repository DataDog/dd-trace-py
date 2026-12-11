import time

import pytest

from ddtrace.internal.coverage.report import _nocover_command


@pytest.mark.parametrize(
    "line,expected",
    [
        ("if x:  # pragma: no cover", "if x:  "),
        ("x = 1  # pragma: nocover", "x = 1  "),
        ("s = '#'  # pragma: no cover", "s = '#'  "),
        ("else:  # foo  pragma : no cover bar", "else:  "),
        ("x = 1  #pragma: no cover", None),
        ("x = 1  # pragma: no  cover", None),
        ("x = 1  # no pragma here", None),
        ('if s == "# pragma: no cover":  # pragma: no cover', 'if s == "# pragma: no cover":  '),
        ('x = " pragma: no cover"', None),
    ],
)
def test_nocover_command(line, expected):
    assert _nocover_command(line) == expected


def test_nocover_command_takes_linear_time():
    start = time.perf_counter()
    _nocover_command("# " * 30_000)
    assert time.perf_counter() - start < 1
