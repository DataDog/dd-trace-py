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
    from ddtrace.appsec._ddwaf import _ctypes_backend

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

    original_eval = _ctypes_backend._ddwaf_context_eval

    def failing_eval(*args, **kwargs):
        original_eval(*args, **kwargs)
        return -3

    with mock.patch.object(_ctypes_backend, "_ddwaf_context_eval", side_effect=failing_eval):
        result = waf.run(ctx, {"test.input": "hello"})

    assert result.return_code == -3
    assert result.data == []
    assert result.actions == {}


def test_backend_waf_object_ownership_and_factories():
    from ddtrace.appsec._ddwaf import WafObject

    assert WafObject.null().to_python() is None
    assert WafObject.bool(True).to_python() is True
    assert WafObject.signed(-42).to_python() == -42
    assert WafObject.unsigned(1 << 63).to_python() == 1 << 63
    assert WafObject.float(3.5).to_python() == 3.5
    assert WafObject.bytes(b"hello\x00world").to_python() == "hello\x00world"

    item_a = WafObject.signed(1)
    item_b = WafObject.bytes(b"two")
    arr = WafObject.array([item_a, item_b])
    assert arr.to_python() == [1, "two"]
    # Consumed children cannot be read or re-inserted.
    with pytest.raises(ValueError, match="consumed"):
        item_a.to_python()
    with pytest.raises(ValueError, match="consumed"):
        WafObject.array([item_a])

    # Duplicate reference in a single container is rejected cleanly.
    dup = WafObject.signed(7)
    with pytest.raises(ValueError, match="consumed"):
        WafObject.array([dup, dup])

    val = WafObject.bool(False)
    mapping = WafObject.map([(b"k", val)])
    assert mapping.to_python() == {"k": False}
    with pytest.raises(ValueError, match="consumed"):
        val.to_python()

    parsed = WafObject.from_json(b'{"a": [1, true, null, "x"]}')
    assert parsed is not None
    assert parsed.to_python() == {"a": [1, True, None, "x"]}
    assert WafObject.from_json(b"{not valid json") is None


def test_backend_builder_handle_context_lifetimes_and_subcontext():
    import gc

    from ddtrace.appsec._ddwaf import Builder
    from ddtrace.appsec._ddwaf import WafObject
    from ddtrace.appsec._ddwaf import encode_object

    ruleset = json.dumps(
        {
            "version": "2.1",
            "metadata": {"rules_version": "1.0.0"},
            "rules": [
                {
                    "id": "life-rule",
                    "name": "lifetime rule",
                    "tags": {"type": "test", "category": "test"},
                    "conditions": [
                        {
                            "operator": "match_regex",
                            "parameters": {"inputs": [{"address": "req.a"}], "regex": "boom"},
                        },
                        {
                            "operator": "match_regex",
                            "parameters": {"inputs": [{"address": "rasp.b"}], "regex": "evil"},
                        },
                    ],
                }
            ],
        }
    ).encode()

    builder = Builder()
    ok, diagnostics = builder.add_or_update_config("test/rules", ruleset)
    assert ok is True
    assert len(diagnostics["rules"]["loaded"]) == 1
    assert builder.config_paths_count() == 1
    assert builder.config_paths_count("test/") == 1
    assert builder.config_paths_count("other/") == 0

    handle = builder.build()
    assert handle is not None
    assert set(handle.known_addresses()) == {"req.a", "rasp.b"}

    ctx = handle.context()
    assert ctx is not None
    subctx = ctx.subcontext()
    assert subctx is not None

    # Drop builder and handle references; contexts must retain their parent Handle safely.
    del handle
    del builder
    gc.collect()

    # Persistent data on main context + non-persisting RASP data on subcontext.
    payload = encode_object(WafObject, {"req.a": "boom"})
    res1 = ctx.eval(payload, 5_000)
    assert res1.valid is True
    assert res1.return_code == 0
    # Input WafObject is consumed by eval().
    with pytest.raises(ValueError, match="consumed"):
        payload.to_python()

    # Subcontext inherits persistent req.a from parent context after creating a fresh subcontext.
    subctx2 = ctx.subcontext()
    assert subctx2 is not None
    with pytest.raises(RuntimeError, match="subcontext"):
        subctx2.subcontext()

    res2 = subctx2.eval(encode_object(WafObject, {"rasp.b": "evil"}), 5_000)
    assert res2.valid is True
    assert res2.return_code == 1
    assert len(res2.events) == 1

    # Evaluating the earlier subctx (even after parent ctx is dropped) must remain safe.
    del ctx
    gc.collect()
    res3 = subctx.eval(encode_object(WafObject, {"rasp.b": "safe"}), 5_000)
    assert res3.valid is True
    assert res3.return_code == 0


def test_backend_native_owners_cannot_be_copied_or_pickled():
    import copy
    import pickle

    from ddtrace.appsec._ddwaf import Builder
    from ddtrace.appsec._ddwaf import WafObject

    ruleset = json.dumps(
        {
            "version": "2.1",
            "metadata": {"rules_version": "1.0.0"},
            "rules": [
                {
                    "id": "copy-rule",
                    "name": "copy rule",
                    "tags": {"type": "test", "category": "test"},
                    "conditions": [
                        {
                            "operator": "match_regex",
                            "parameters": {"inputs": [{"address": "a"}], "regex": "x"},
                        }
                    ],
                }
            ],
        }
    ).encode()

    obj = WafObject.bytes(b"hello")
    builder = Builder()
    builder.add_or_update_config("r", ruleset)
    handle = builder.build()
    assert handle is not None
    ctx = handle.context()
    assert ctx is not None

    for owner in (obj, builder, handle, ctx):
        with pytest.raises(TypeError):
            copy.copy(owner)
        with pytest.raises(TypeError):
            copy.deepcopy(owner)
        with pytest.raises(TypeError):
            pickle.dumps(owner)

    # Originals must remain completely usable after rejected copies.
    assert obj.to_python() == "hello"
    assert builder.config_paths_count() == 1
    assert handle.known_addresses() == ["a"]
    assert ctx.eval(WafObject.map([(b"a", obj)]), 5_000).return_code == 0


def test_backend_waf_object_borrow_guard_and_timeout_validation():
    from ddtrace.appsec._ddwaf import Builder
    from ddtrace.appsec._ddwaf import WafObject

    obj = WafObject.bytes(b"borrowed")
    with obj._borrow():
        with pytest.raises(RuntimeError, match="borrowed"):
            obj._take()
    # Still usable after borrow ends.
    assert obj.to_python() == "borrowed"

    # Invalid timeout_us must fail BEFORE consuming the input WafObject.
    ruleset = json.dumps(
        {
            "version": "2.1",
            "metadata": {"rules_version": "1.0.0"},
            "rules": [
                {
                    "id": "t-rule",
                    "name": "t",
                    "tags": {"type": "test", "category": "test"},
                    "conditions": [
                        {
                            "operator": "match_regex",
                            "parameters": {"inputs": [{"address": "a"}], "regex": "x"},
                        }
                    ],
                }
            ],
        }
    ).encode()
    builder = Builder()
    builder.add_or_update_config("r", ruleset)
    handle = builder.build()
    assert handle is not None
    ctx = handle.context()
    assert ctx is not None

    payload = WafObject.map([(b"a", WafObject.bytes(b"x"))])
    with pytest.raises(TypeError):
        ctx.eval(payload, "not-an-int")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ctx.eval(payload, -1)
    # Payload was NOT consumed by rejected timeout arguments.
    assert payload.to_python() == {"a": "x"}
    assert ctx.eval(payload, 5_000).return_code == 1


def test_backend_bytes_validation_and_malformed_json_not_logged(caplog):
    import logging

    from ddtrace.appsec._ddwaf import Builder
    from ddtrace.appsec._ddwaf import WafObject
    from ddtrace.appsec._ddwaf import _ctypes_backend

    class _LyingBytes(bytes):
        def __len__(self):
            return 10_000

    lying = _LyingBytes(b"abc")
    assert WafObject.bytes(lying).to_python() == "abc"
    assert WafObject.map([(lying, WafObject.signed(1))]).to_python() == {"abc": 1}

    # Verify uint32 upper-bound enforcement without allocating 4 GiB.
    with mock.patch.object(_ctypes_backend, "_UINT32_MAX", 4):
        with pytest.raises(ValueError, match="uint32"):
            WafObject.bytes(b"12345")
        with pytest.raises(ValueError, match="uint32"):
            WafObject.map([(b"12345", WafObject.null())])

    # Malformed JSON config must not leak sensitive payloads into DEBUG logs.
    secret = "SECRET_BLOCKED_USER_ID_999"
    builder = Builder()
    with caplog.at_level(logging.DEBUG, logger="ddtrace.appsec._ddwaf"):
        with pytest.raises(ValueError, match="Invalid JSON"):
            builder.add_or_update_config("rc/bad", f"{{broken {secret}".encode())
    assert secret not in caplog.text


@pytest.mark.parametrize(
    "ret_code,expect_input_destroyed,expect_valid",
    [
        (0, False, True),
        (1, False, True),
        (-1, True, True),
        (-2, False, True),
        (-3, False, False),
    ],
)
def test_backend_context_eval_ownership_across_return_codes(ret_code, expect_input_destroyed, expect_valid):
    import ctypes

    from ddtrace.appsec._ddwaf import Builder
    from ddtrace.appsec._ddwaf import WafObject
    from ddtrace.appsec._ddwaf import _ctypes_backend

    ruleset = json.dumps(
        {
            "version": "2.1",
            "metadata": {"rules_version": "1.0.0"},
            "rules": [
                {
                    "id": "rc-rule",
                    "name": "rc",
                    "tags": {"type": "test", "category": "test"},
                    "conditions": [
                        {
                            "operator": "match_regex",
                            "parameters": {"inputs": [{"address": "a"}], "regex": "x"},
                        }
                    ],
                }
            ],
        }
    ).encode()
    builder = Builder()
    builder.add_or_update_config("r", ruleset)
    handle = builder.build()
    assert handle is not None
    ctx = handle.context()
    assert ctx is not None

    payload = WafObject.map([(b"a", WafObject.bytes(b"val"))])
    input_addr = ctypes.addressof(payload._raw)
    result_addrs = []
    destroyed_addrs = []
    real_destroy = _ctypes_backend._ddwaf_object_destroy

    def spy_destroy(obj, alloc):
        destroyed_addrs.append(ctypes.addressof(obj))
        real_destroy(obj, alloc)

    def stub_eval(_ctx, _data, _alloc, result_obj, _timeout):
        result_addrs.append(ctypes.addressof(result_obj))
        # Populate a valid result map for non-internal codes so decoding succeeds.
        if ret_code != -3:
            res_json = (
                b'{"events": [], "actions": {}, "duration": 1000, "timeout": false, "attributes": {}, "keep": false}'
            )
            _ctypes_backend._ddwaf_object_from_json(
                result_obj, res_json, len(res_json), _ctypes_backend._DEFAULT_ALLOCATOR
            )
        return ret_code

    with (
        mock.patch.object(_ctypes_backend, "_ddwaf_context_eval", side_effect=stub_eval),
        mock.patch.object(_ctypes_backend, "_ddwaf_object_destroy", side_effect=spy_destroy),
    ):
        eval_res = ctx.eval(payload, 5_000)

    assert eval_res.return_code == ret_code
    assert eval_res.valid is expect_valid
    with pytest.raises(ValueError, match="consumed"):
        payload.to_python()

    # Output object is always destroyed exactly once.
    assert len(result_addrs) == 1
    assert destroyed_addrs.count(result_addrs[0]) == 1

    # Input object is destroyed by Context.eval iff return code is DDWAF_ERR_INVALID_ARGUMENT (-1).
    if expect_input_destroyed:
        assert destroyed_addrs.count(input_addr) == 1
    else:
        assert destroyed_addrs.count(input_addr) == 0
        # Since stub_eval did not actually pass raw_input to libddwaf, free it now to avoid a test leak.
        real_destroy(payload._raw, _ctypes_backend._DEFAULT_ALLOCATOR)


def test_ddwaf_uses_injected_backend():
    from ddtrace.appsec._ddwaf import DDWaf
    from ddtrace.appsec._ddwaf import DDWafContext
    from ddtrace.appsec._ddwaf import DDWafSubContext
    from ddtrace.appsec._ddwaf import EvalResult

    events = []

    class _FakeObj:
        def __init__(self, value):
            self.value = value

        @classmethod
        def from_json(cls, data: bytes):
            return cls(json.loads(data))

        def to_python(self):
            return self.value

    class _FakeContext:
        def __init__(self, is_sub=False):
            self.is_sub = is_sub

        def subcontext(self):
            return _FakeContext(is_sub=True)

        def eval(self, data, timeout_us):
            assert isinstance(data, _FakeObj)
            events.append(("eval", self.is_sub, data.value, timeout_us))
            return EvalResult(return_code=0, duration_ns=2000, valid=True)

    class _FakeHandle:
        def known_addresses(self):
            return ["fake.addr"]

        def context(self):
            return _FakeContext(is_sub=False)

    class _FakeBuilder:
        def add_or_update_config(self, path, config):
            events.append(("add", path, isinstance(config, (_FakeObj, bytes))))
            return True, {"rules": {"loaded": ["r1"], "failed": []}, "ruleset_version": "9.9.9"}

        def remove_config(self, path):
            events.append(("remove", path))
            return True

        def config_paths_count(self, filter_str=None):
            return 1

        def build(self):
            return _FakeHandle()

    class _FakeBackend:
        WafObject = _FakeObj
        Builder = _FakeBuilder

        @staticmethod
        def load(library_path=None, load_context=None):
            events.append(("load",))
            return "2.0.0", "fake"

        @staticmethod
        def version():
            return "2.0.0"

        @staticmethod
        def encode_object(struct=None, observator=None, **kwargs):
            return _FakeObj(struct)

    waf = DDWaf(b'{"version": "2.1", "rules": []}', b"", b"", backend=_FakeBackend())
    assert waf.required_data == ["fake.addr"]
    assert waf.info.version == "9.9.9"

    ctx = waf._at_request_start()
    assert isinstance(ctx, DDWafContext)
    assert not isinstance(ctx, DDWafSubContext)
    res = waf.run(ctx, {"fake.addr": "hello"}, timeout_ms=2.0)
    assert res.return_code == 0
    assert res.runtime == 2.0

    subctx = waf.new_subcontext(ctx)
    assert isinstance(subctx, DDWafSubContext)
    waf.run(subctx, {"fake.addr": "rasp"}, timeout_ms=1.0)

    assert ("load",) in events
    assert ("add", "ASM_DD/default", True) in events
    assert ("eval", False, {"fake.addr": "hello"}, 2000) in events
    assert ("eval", True, {"fake.addr": "rasp"}, 1000) in events
