import json
from unittest import mock

import pytest


@pytest.mark.subprocess(env={"_DD_GLOBAL_TRACER_INIT": "false"})
def test_ddwaf_import_and_execution_are_isolated():
    import contextlib
    import ctypes
    import json
    import sys
    from unittest import mock

    forbidden_modules = (
        "ddtrace._trace",
        "ddtrace.appsec._constants",
        "ddtrace.appsec._metrics",
        "ddtrace.appsec._processor",
        "ddtrace.appsec._utils",
        "ddtrace.internal.remoteconfig",
        "ddtrace.internal.settings.asm",
    )

    cdll_calls = []
    original_cdll = ctypes.CDLL

    def recording_cdll(path, *args, **kwargs):
        cdll_calls.append(path)
        return original_cdll(path, *args, **kwargs)

    context_entries = []

    @contextlib.contextmanager
    def recording_context():
        context_entries.append(1)
        yield

    with mock.patch("ctypes.CDLL", side_effect=recording_cdll):
        import ddtrace.appsec._ddwaf as ddwaf

        # Importing _ddwaf must neither import tracer/AppSec modules nor eagerly load libddwaf.
        for mod in forbidden_modules:
            assert mod not in sys.modules, f"{mod} imported by ddtrace.appsec._ddwaf"
        assert cdll_calls == []

        loaded_version, loaded_path = ddwaf.load(load_context=recording_context)
        assert loaded_version
        assert loaded_path
        assert len(context_entries) >= 1
        assert any("ddwaf" in str(p) for p in cdll_calls)

        # Subsequent calls are cached and do not reload libddwaf.
        calls_after_load = len(cdll_calls)
        assert ddwaf.version() == loaded_version
        assert len(cdll_calls) == calls_after_load

    errors = []
    ruleset = json.dumps(
        {
            "version": "2.1",
            "metadata": {"rules_version": "1.0.0"},
            "rules": [
                {
                    "id": "iso-rule",
                    "name": "isolation test rule",
                    "tags": {"type": "test", "category": "test"},
                    "conditions": [
                        {
                            "operator": "match_regex",
                            "parameters": {
                                "inputs": [{"address": "test.input"}],
                                "regex": "attack",
                            },
                        }
                    ],
                }
            ],
        }
    ).encode()

    waf = ddwaf.DDWaf(ruleset, b"", b"", on_error=lambda *args: errors.append(args))
    assert waf.initialized
    assert waf.required_data == ["test.input"]

    ctx = waf._at_request_start()
    assert ctx is not None
    result = waf.run(ctx, {"test.input": "attack"})
    assert result.return_code == 1
    assert len(result.data) == 1
    assert errors == []

    for mod in forbidden_modules:
        assert mod not in sys.modules, f"{mod} imported while running DDWaf"


@pytest.mark.subprocess(env={"_DD_GLOBAL_TRACER_INIT": "false"})
def test_ddwaf_explicit_relative_path_does_not_fallback():
    import pytest

    import ddtrace.appsec._ddwaf as ddwaf

    with pytest.raises(OSError):
        ddwaf.load(library_path="./nonexistent_dir/libddwaf.so")


@pytest.mark.subprocess(env={"_DD_GLOBAL_TRACER_INIT": "false"})
def test_ddwaf_on_error_callback_severity_and_reentrancy():
    import json
    import sys

    forbidden_modules = (
        "ddtrace._trace",
        "ddtrace.appsec._constants",
        "ddtrace.appsec._metrics",
        "ddtrace.appsec._processor",
        "ddtrace.appsec._utils",
        "ddtrace.internal.remoteconfig",
        "ddtrace.internal.settings.asm",
    )

    import ddtrace.appsec._ddwaf as ddwaf

    # Top-level ruleset error -> error_level=True.
    errors = []
    bad_ruleset = json.dumps({"version": "2.1", "rules": {"not": "a list"}}).encode()
    waf_bad = ddwaf.DDWaf(bad_ruleset, b"", b"", on_error=lambda *args: errors.append(args))
    assert waf_bad.info.loaded == 0
    assert len(errors) >= 1
    msg, _version, action, error_level = errors[0]
    assert msg.startswith("appsec.waf.error::init::rules::")
    assert action == "init"
    assert error_level is True

    # Per-rule validation error -> error_level=False.
    per_rule_errors = []
    partial_ruleset = json.dumps(
        {
            "version": "2.1",
            "metadata": {"rules_version": "1.0.0"},
            "rules": [
                {
                    "id": "good-rule",
                    "name": "good",
                    "tags": {"type": "test", "category": "test"},
                    "conditions": [
                        {
                            "operator": "match_regex",
                            "parameters": {"inputs": [{"address": "test.input"}], "regex": "x"},
                        }
                    ],
                },
                {"id": "bad-rule"},  # missing required keys
            ],
        }
    ).encode()
    waf = ddwaf.DDWaf(partial_ruleset, b"", b"", on_error=lambda *args: per_rule_errors.append(args))
    assert waf.info.loaded == 1
    assert waf.info.failed == 1
    assert len(per_rule_errors) == 1
    assert per_rule_errors[0][3] is False

    # Re-entrancy: calling config_paths_count() from inside on_error during update_rules must not deadlock.
    clean_ruleset = json.dumps(
        {
            "version": "2.1",
            "metadata": {"rules_version": "1.0.0"},
            "rules": [
                {
                    "id": "good-rule",
                    "name": "good",
                    "tags": {"type": "test", "category": "test"},
                    "conditions": [
                        {
                            "operator": "match_regex",
                            "parameters": {"inputs": [{"address": "test.input"}], "regex": "x"},
                        }
                    ],
                }
            ],
        }
    ).encode()
    observed_counts = []
    waf_clean = ddwaf.DDWaf(
        clean_ruleset,
        b"",
        b"",
        on_error=lambda *_args: observed_counts.append(waf_clean.config_paths_count("ASM_DD/default")),
    )
    ok = waf_clean.update_rules([], [("ASM_DD", "datadog/2/ASM_DD/bad/config", {"version": "2.1", "rules": "bad"})])
    assert ok is False
    assert observed_counts == [1]

    # A raising on_error callback must not corrupt the builder or drop the default ruleset.
    def raising_callback(_msg, _ver, _act, _lvl):
        raise RuntimeError("callback failure")

    waf_clean._on_error = raising_callback
    try:
        waf_clean.update_rules([], [("ASM_DD", "datadog/2/ASM_DD/bad2/config", {"version": "2.1", "rules": "bad"})])
        raise AssertionError("expected RuntimeError")
    except RuntimeError as exc:
        assert str(exc) == "callback failure"
    assert waf_clean.config_paths_count("ASM_DD/default") == 1
    assert waf_clean.config_paths_count("datadog/2/ASM_DD/bad2/config") == 0

    for mod in forbidden_modules:
        assert mod not in sys.modules, f"{mod} imported on DDWaf error diagnostics"


def test_ddwaf_default_timeout_matches_shared_constant():
    from ddtrace.appsec._ddwaf import DEFAULT_WAF_TIMEOUT
    from ddtrace.internal.security._constants import WAF_DEFAULTS

    assert DEFAULT_WAF_TIMEOUT == WAF_DEFAULTS.TIMEOUT


def test_ddwaf_run_propagates_internal_error_code():
    from ddtrace.appsec._ddwaf import DDWaf
    from ddtrace.appsec._ddwaf import ddwaf_types

    ruleset = json.dumps(
        {
            "version": "2.1",
            "metadata": {"rules_version": "1.0.0"},
            "rules": [
                {
                    "id": "err-rule",
                    "name": "err",
                    "tags": {"type": "test", "category": "test"},
                    "conditions": [
                        {
                            "operator": "match_regex",
                            "parameters": {"inputs": [{"address": "test.input"}], "regex": "x"},
                        }
                    ],
                }
            ],
        }
    ).encode()
    waf = DDWaf(ruleset, b"", b"")
    ctx = waf._at_request_start()
    assert ctx is not None

    original_eval = ddwaf_types.ddwaf_context_eval

    def failing_eval(*args, **kwargs):
        original_eval(*args, **kwargs)
        return -3

    with mock.patch.object(ddwaf_types, "ddwaf_context_eval", side_effect=failing_eval):
        result = waf.run(ctx, {"test.input": "hello"})

    assert result.return_code == -3
    assert result.data == []
    assert result.actions == {}
