from importlib import import_module
import logging
import sys

import pytest

from ddtrace.aiguard import AIGuardAbortError


@pytest.mark.parametrize("sdk_name,sdk_package", [("OpenAI", "openai"), ("Anthropic", "anthropic")])
def test_missing_sdk_returns_original_abort(sdk_name, sdk_package, monkeypatch, caplog):
    listener_module = f"ddtrace.aiguard.integrations._{sdk_package}"
    # Stop Python from resolving the SDK-specific error module, even if the SDK is installed.
    monkeypatch.setitem(sys.modules, f"{listener_module}_errors", None)
    provider = import_module(listener_module)
    abort = AIGuardAbortError("DENY", "test")

    with caplog.at_level(logging.WARNING, logger=listener_module):
        assert provider._wrap_abort_error(abort) is abort

    expected = (
        f"AI Guard: failed to import the {sdk_name} SDK; falling back to bare "
        f"AIGuardAbortError. Install ``{sdk_package}`` to get SDK-hierarchy "
        f"compatibility (``except {sdk_package}.UnprocessableEntityError``)."
    )
    records = [record for record in caplog.records if record.name == listener_module]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert records[0].msg == expected
    assert records[0].args == ()
