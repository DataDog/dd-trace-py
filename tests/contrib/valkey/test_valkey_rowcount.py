import pytest

from ddtrace.contrib.internal import valkey_utils
from ddtrace.contrib.internal.valkey import patch


pytestmark = pytest.mark.parametrize(
    "args, result, expected",
    [
        (("INCR", "k"), 1, None),
        (("SET", "k", "v"), b"OK", None),
        (("GET", "k"), b"v", 1),
        (("GET", "k"), None, 0),
    ],
)


def test_sync_rowcount(mocker, args, result, expected):
    count_rows = mocker.spy(patch, "determine_row_count")
    dispatch = mocker.patch.object(patch.core, "dispatch")

    assert patch._run_valkey_command(None, mocker.Mock(return_value=result), args, {}) == result

    assert count_rows.call_count == (0 if expected is None else 1)
    dispatch.assert_called_once_with("valkey.command.post", (None, expected))


@pytest.mark.asyncio
async def test_async_rowcount(mocker, args, result, expected):
    count_rows = mocker.spy(valkey_utils, "determine_row_count")
    dispatch = mocker.patch.object(valkey_utils.core, "dispatch")

    assert await valkey_utils._run_valkey_command_async(None, mocker.AsyncMock(return_value=result), args, {}) == result

    assert count_rows.call_count == (0 if expected is None else 1)
    dispatch.assert_called_once_with("valkey.async_command.post", (None, expected))
