"""AppSec installs its downstream-request wrappers through the integrations' patch hooks."""

import http.client
from unittest import mock

import pytest
import wrapt

from ddtrace.internal import integration_hooks


@pytest.fixture(autouse=True)
def _reset_hooks(monkeypatch):
    monkeypatch.setattr(integration_hooks, "_entry_points", None)
    monkeypatch.setattr(integration_hooks, "_loaded", {})


def _wrapper_of(cls, attr):
    # Read the class dict: attribute access on the class returns a bound wrapper instead.
    function = vars(cls)[attr]
    return function._self_wrapper if isinstance(function, wrapt.FunctionWrapper) else None


@pytest.mark.parametrize("load_modules", [True, False])
def test_requests_patch_wraps_session_request_for_appsec(load_modules):
    import requests

    from ddtrace.appsec._common_module_patches import wrapped_request_D8CB81E472AF98A2
    from ddtrace.contrib.internal.requests.patch import patch
    from ddtrace.contrib.internal.requests.patch import unpatch
    from ddtrace.internal.settings.asm import config as asm_config

    unpatch()
    try:
        with mock.patch.object(asm_config, "_load_modules", load_modules):
            patch()
        wrapper = _wrapper_of(requests.Session, "request")
        assert (wrapper is wrapped_request_D8CB81E472AF98A2) is load_modules
    finally:
        unpatch()
    assert _wrapper_of(requests.Session, "request") is None


@pytest.mark.parametrize("load_modules", [True, False])
def test_httplib_patch_wraps_request_outside_the_integration(load_modules):
    from ddtrace.contrib.internal.httplib.patch import _wrap_request as httplib_wrap_request
    from ddtrace.contrib.internal.httplib.patch import patch
    from ddtrace.contrib.internal.httplib.patch import unpatch
    from ddtrace.internal.appsec.integration_hooks.httplib import _wrap_request as appsec_wrap_request
    from ddtrace.internal.settings.asm import config as asm_config

    unpatch()
    original = vars(http.client.HTTPConnection)["request"]
    try:
        with mock.patch.object(asm_config, "_load_modules", load_modules):
            patch()
        if load_modules:
            assert _wrapper_of(http.client.HTTPConnection, "request") is appsec_wrap_request
            assert vars(http.client.HTTPConnection)["request"].__wrapped__._self_wrapper is httplib_wrap_request
        else:
            # AppSec can't be enabled in this process, so only the integration's own wrapper is added.
            assert _wrapper_of(http.client.HTTPConnection, "request") is httplib_wrap_request
    finally:
        unpatch()
    # AppSec unwraps first, so unpatching removes both layers. Compare identity: a layer left behind
    # by unwrapping a nested wrapper is a BoundFunctionWrapper, which isn't a FunctionWrapper.
    assert vars(http.client.HTTPConnection)["request"] is original


@pytest.mark.parametrize("asm_enabled", [True, False])
@pytest.mark.parametrize("ep_enabled", [True, False])
def test_httplib_appsec_wrapper_checks_config_per_call(asm_enabled, ep_enabled):
    from ddtrace.internal.appsec.integration_hooks.httplib import _wrap_request
    from ddtrace.internal.settings.asm import config as asm_config

    wrapped = mock.Mock(return_value=None)
    instance = mock.Mock()
    with (
        mock.patch.object(asm_config, "_asm_enabled", asm_enabled),
        mock.patch.object(asm_config, "_ep_enabled", ep_enabled),
        mock.patch("ddtrace.appsec._common_module_patches.wrapped_http_client_request") as analyze,
    ):
        _wrap_request(wrapped, instance, ("GET", "/"), {})

    if asm_enabled and ep_enabled:
        analyze.assert_called_once_with(wrapped, instance, ("GET", "/"), {})
        wrapped.assert_not_called()
    else:
        analyze.assert_not_called()
        wrapped.assert_called_once_with("GET", "/")


@pytest.mark.parametrize("traced", [True, False])
def test_httplib_integration_wrapper_does_no_appsec_analysis(traced, test_spans):
    """The integration's own wrapper leaves AppSec to the hook, even with AppSec enabled.

    AppSec analysis runs only in the hook's wrapper; if the integration's _wrap_request also ran
    it, every request would be analyzed twice without any error.
    """
    import types

    from ddtrace.contrib.internal.httplib.patch import _wrap_request
    from ddtrace.internal.settings.asm import config as asm_config

    # A connection the integration traces, or one it skips; a Mock would answer the no-trace check.
    instance = types.SimpleNamespace(host="example.invalid", port=80, _datadog_trace_eligible=traced)
    wrapped = mock.Mock(return_value="response")
    with (
        mock.patch.object(asm_config, "_asm_enabled", True),
        mock.patch.object(asm_config, "_ep_enabled", True),
        mock.patch("ddtrace.appsec._common_module_patches.wrapped_http_client_request") as analyze,
    ):
        assert _wrap_request(wrapped, instance, ("GET", "/"), {}) == "response"

    # Called once; on the traced path the integration also injects propagation headers.
    wrapped.assert_called_once()
    assert wrapped.call_args.args == ("GET", "/")
    analyze.assert_not_called()
    ctx = getattr(instance, "_datadog_ctx", None)
    assert (ctx is not None) is traced
    if ctx is not None:
        ctx.dispatch_ended_event()


def test_httplib_patched_request_is_blocked_through_both_wrappers(test_spans):
    """A RASP block raised under the integration's wrapper reaches the caller and errors the span."""
    from ddtrace.appsec import _common_module_patches as cmp
    from ddtrace.appsec._common_module_patches import patch_common_modules
    from ddtrace.appsec._common_module_patches import unpatch_common_modules
    from ddtrace.appsec._constants import WAF_ACTIONS
    from ddtrace.appsec._ddwaf import DDWaf_result
    from ddtrace.appsec._ddwaf import _observator
    from ddtrace.contrib.internal.httplib.patch import _wrap_request as httplib_wrap_request
    from ddtrace.contrib.internal.httplib.patch import patch
    from ddtrace.contrib.internal.httplib.patch import unpatch
    from ddtrace.internal import core
    from ddtrace.internal._exceptions import BlockingException
    from ddtrace.internal.appsec.integration_hooks.httplib import _wrap_request as appsec_wrap_request
    from ddtrace.internal.settings.asm import config as asm_config

    blocking_result = DDWaf_result(1, [], {WAF_ACTIONS.BLOCK_ACTION: {}}, 0.0, 0.0, False, _observator(), {})
    asm_context = mock.Mock(downstream_requests=0)

    unpatch_common_modules()
    unpatch()
    try:
        with (
            mock.patch.object(asm_config, "_load_modules", True),
            mock.patch.object(asm_config, "_asm_enabled", True),
            mock.patch.object(asm_config, "_ep_enabled", True),
        ):
            patch_common_modules()
            patch()
            # The block must cross both wrappers: AppSec's outside, the integration's span inside.
            assert _wrapper_of(http.client.HTTPConnection, "request") is appsec_wrap_request
            assert vars(http.client.HTTPConnection)["request"].__wrapped__._self_wrapper is httplib_wrap_request
            with (
                # A thread-local context, so ddtrace's own writer threads don't consume the decision.
                core.context_with_data("test.downstream_request"),
                mock.patch.object(cmp, "get_rasp_capability", return_value=True),
                mock.patch.object(cmp, "_get_asm_context", return_value=asm_context),
                mock.patch.object(cmp, "get_active_asm_context", return_value=asm_context),
                mock.patch.object(cmp, "call_waf_callback", return_value=blocking_result),
                mock.patch.object(cmp, "get_blocked", return_value={"status_code": 403}),
            ):
                core.set_item("full_url", "http://127.0.0.1:1/")
                conn = http.client.HTTPConnection("127.0.0.1", 1, timeout=1)
                with pytest.raises(BlockingException):
                    conn.request("GET", "/")
    finally:
        unpatch()
        unpatch_common_modules()

    spans = test_spans.pop()
    assert len(spans) == 1
    assert spans[0].error == 1
    assert spans[0].get_tag("error.type").endswith("BlockingException")
